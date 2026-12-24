"""Model providers. The harness talks to one Provider, local by default (Ollama).

A provider streams events, whatever its wire format:
    {"type": "content", "text": "..."}            a piece of the answer
    {"type": "thinking"}                          the model reasons (sent once; the reasoning itself is dropped)
    {"type": "tool_calls", "calls": [{"name": "group__tool", "arguments": {...}}]}
    {"type": "done", "prompt_tokens": n, "output_tokens": n}
    {"type": "anonymized", "summary": {...}, "last": "..."}  what the anonymizer hid (AnonymizedProvider only)

Adding a provider means subclassing Provider and adding it to PROVIDERS. Nothing else in the harness changes.
OpenAIProvider speaks any OpenAI-compatible API, AnthropicProvider Claude's Messages API; AnonymizedProvider wraps a remote one behind the anonymizer
(anonymize/), for the requests that ask for the third-party model ([cloud] in harness.toml).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import AsyncIterator, Optional

import httpx

logger = logging.getLogger("airanis.llm")


class ProviderError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Provider:
    name = "base"
    local = True        # False for a provider that sends conversations off this machine

    def __init__(self, url: str, model: str, options: dict | None = None, models: list[str] | None = None):
        self.url = url.rstrip("/")
        self.model = model
        self.options = dict(options or {})
        self.allowed_models = {model, *(models or [])}

    def pick(self, requested: str | None) -> str:
        return requested if requested in self.allowed_models else self.model

    async def stream(self, messages: list[dict], tools: Optional[list[dict]] = None, *, model: str | None = None,
                     think: bool = False, temperature: float | None = None,
                     max_tokens: int | None = None) -> AsyncIterator[dict]:
        raise NotImplementedError
        yield {}

    async def models(self) -> list[str]:
        return sorted(self.allowed_models)

    async def installed(self) -> list[dict]:
        """The models an administrator may choose from: [{"name", "size"?, "tools"?}]; [] when the server does not say."""
        return []

    async def openai_chat(self, payload: dict) -> httpx.Response:
        """Forward an OpenAI-style /v1/chat/completions request (non-streaming)."""
        raise NotImplementedError

    def openai_stream(self, payload: dict) -> AsyncIterator[str]:
        raise NotImplementedError


class OllamaProvider(Provider):
    name = "ollama"

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self._known: dict[str, list[str]] = {}       # what each installed model can do

    async def stream(self, messages, tools=None, *, model=None, think=False, temperature=None, max_tokens=None):
        options = {**self.options, **({"temperature": temperature} if temperature is not None else {}),
                   **({"num_predict": max_tokens} if max_tokens else {})}
        payload = {"model": self.pick(model), "messages": messages, "stream": True, "options": options}
        if think:
            payload["think"] = True
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
        try:
            async for event in self._stream(payload):
                yield event
        except ProviderError as exc:
            # Some models refuse tools or thinking: retry once without what they refuse.
            text = str(exc)
            if "does not support tools" in text and tools:
                payload.pop("tools")
            elif "does not support thinking" in text and think:
                payload.pop("think")
            else:
                raise
            logger.info("model %s: retrying without %s", payload["model"], "tools" if "tools" in text else "thinking")
            async for event in self._stream(payload):
                yield event

    async def _stream(self, payload: dict):
        async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10)) as client:
            async with client.stream("POST", f"{self.url}/api/chat", json=payload) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    try:
                        error = json.loads(body).get("error", "")
                    except ValueError:
                        error = body.decode(errors="replace")
                    raise ProviderError(resp.status_code, error or f"HTTP {resp.status_code}")
                thinking = False
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    data = json.loads(line)
                    msg = data.get("message") or {}
                    if msg.get("thinking") and not thinking:
                        thinking = True
                        yield {"type": "thinking"}
                    if msg.get("content"):
                        yield {"type": "content", "text": msg["content"]}
                    if msg.get("tool_calls"):
                        yield {"type": "tool_calls", "calls": [
                            {"name": c.get("function", {}).get("name", ""),
                             "arguments": c.get("function", {}).get("arguments") or {}} for c in msg["tool_calls"]]}
                    if data.get("done"):
                        yield {"type": "done", "prompt_tokens": data.get("prompt_eval_count") or 0,
                               "output_tokens": data.get("eval_count") or 0}
                        return

    async def models(self) -> list[str]:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(f"{self.url}/api/tags")
                r.raise_for_status()
                installed = {m["name"] for m in r.json().get("models", [])}
        except (httpx.HTTPError, ValueError, KeyError):
            return sorted(self.allowed_models)
        return sorted(self.allowed_models & installed) or sorted(self.allowed_models)

    async def installed(self) -> list[dict]:
        """Without the embedding models, nor those Ollama only relays to its own servers."""
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(f"{self.url}/api/tags")
                r.raise_for_status()
                found = [m for m in r.json().get("models", []) if not m.get("remote_host") and not m["name"].endswith("cloud")]
                abilities = await asyncio.gather(*(self._abilities(client, m) for m in found))
        except (httpx.HTTPError, ValueError, KeyError):
            return []
        return [{"name": m["name"], "size": m.get("size") or 0, "tools": "tools" in can if can else None}
                for m, can in zip(found, abilities) if ("completion" in can if can else "bert" not in str(m.get("details")))]

    async def _abilities(self, client: httpx.AsyncClient, model: dict) -> list[str]:
        """What a model can do (tools, vision…), asked once; [] when the server does not say."""
        key = f"{model['name']}@{model.get('digest', '')}"
        if key not in self._known:
            try:
                r = await client.post(f"{self.url}/api/show", json={"model": model["name"]})
                can = r.json().get("capabilities") if r.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                can = None
            if not can:
                return []
            self._known[key] = can
        return self._known[key]

    async def pull(self, name: str) -> AsyncIterator[dict]:
        """Downloads a model: Ollama's own progress lines."""
        async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10)) as client:
            async with client.stream("POST", f"{self.url}/api/pull", json={"model": name}) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    raise ProviderError(resp.status_code, f"HTTP {resp.status_code}")
                last = {}
                async for line in resp.aiter_lines():
                    if line:
                        last = json.loads(line)
                        if last.get("error"):
                            raise ProviderError(502, str(last["error"]))
                        yield last
                if last.get("status") != "success":
                    raise ProviderError(502, "the download stopped before the end")

    async def openai_chat(self, payload: dict) -> httpx.Response:
        async with httpx.AsyncClient(timeout=600) as client:
            return await client.post(f"{self.url}/v1/chat/completions", json=payload)

    async def openai_stream(self, payload: dict):
        async with httpx.AsyncClient(timeout=600) as client:
            async with client.stream("POST", f"{self.url}/v1/chat/completions", json=payload) as resp:
                async for line in resp.aiter_lines():
                    yield line + "\n"


def to_openai(messages: list[dict]) -> list[dict]:
    """Harness messages (Ollama style) → OpenAI chat messages: tool calls get ids, tool results point back to them."""
    out, pending = [], []
    for i, m in enumerate(messages):
        role = m.get("role", "user")
        if role == "assistant" and m.get("tool_calls"):
            calls = []
            for j, c in enumerate(m["tool_calls"]):
                fn = c.get("function") or {}
                args = fn.get("arguments")
                calls.append({"id": f"call_{i}_{j}", "type": "function",
                              "function": {"name": fn.get("name", ""),
                                           "arguments": args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)}})
            pending = [c["id"] for c in calls]
            out.append({"role": "assistant", "content": m.get("content") or None, "tool_calls": calls})
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": pending.pop(0) if pending else f"call_{i}",
                        "content": str(m.get("content") or "")})
        elif m.get("images"):
            parts = [{"type": "text", "text": str(m.get("content") or "")}]
            parts += [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img}"}} for img in m["images"]]
            out.append({"role": role, "content": parts})
        else:
            out.append({"role": role, "content": str(m.get("content") or "")})
    return out


class OpenAIProvider(Provider):
    """Any OpenAI-compatible chat API (url ends with /v1). Not local: conversations leave this machine.

    The key comes from the environment variable named by options["key_env"] (default AIRANIS_LLM_KEY), never from
    harness.toml. Other options (reasoning_effort…) are added to each request as they are.
    """
    name = "openai"
    local = False

    def __init__(self, url, model, options=None, models=None, key: str | None = None):
        options = dict(options or {})
        key_env = options.pop("key_env", "AIRANIS_LLM_KEY")
        super().__init__(url, model, options, models)
        self.key = key if key is not None else os.environ.get(key_env, "")

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.key}"} if self.key else {}

    async def installed(self) -> list[dict]:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(f"{self.url}/models", headers=self._headers())
                r.raise_for_status()
                return sorted(({"name": str(m["id"])} for m in r.json()["data"]), key=lambda m: m["name"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return []

    async def stream(self, messages, tools=None, *, model=None, think=False, temperature=None, max_tokens=None):
        payload = {**{k: v for k, v in self.options.items() if k != "num_ctx"}, "model": self.pick(model),
                   "messages": to_openai(messages), "stream": True, "stream_options": {"include_usage": True}}
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens:
            payload["max_tokens"] = max_tokens
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
        calls: dict[int, dict] = {}
        usage = {}
        thinking = False
        async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=15)) as client:
            async with client.stream("POST", f"{self.url}/chat/completions", json=payload, headers=self._headers()) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode(errors="replace")
                    try:
                        error = json.loads(body).get("error") or body
                        error = error.get("message", str(error)) if isinstance(error, dict) else str(error)
                    except ValueError:
                        error = body
                    raise ProviderError(resp.status_code, error[:500] or f"HTTP {resp.status_code}")
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        if (delta.get("reasoning_content") or delta.get("reasoning")) and not thinking:
                            thinking = True
                            yield {"type": "thinking"}
                        if delta.get("content"):
                            yield {"type": "content", "text": delta["content"]}
                        for tc in delta.get("tool_calls") or []:
                            c = calls.setdefault(int(tc.get("index", len(calls))), {"name": "", "arguments": ""})
                            fn = tc.get("function") or {}
                            c["name"] += fn.get("name") or ""
                            c["arguments"] += fn.get("arguments") or ""
        if calls:
            out = []
            for _, c in sorted(calls.items()):
                try:
                    args = json.loads(c["arguments"] or "{}")
                except ValueError:
                    args = {}
                out.append({"name": c["name"], "arguments": args})
            yield {"type": "tool_calls", "calls": out}
        yield {"type": "done", "prompt_tokens": usage.get("prompt_tokens") or 0,
               "output_tokens": usage.get("completion_tokens") or 0}

    async def openai_chat(self, payload: dict) -> httpx.Response:
        raise ProviderError(403, "the passthrough is for the local model only")

    def openai_stream(self, payload: dict):
        raise ProviderError(403, "the passthrough is for the local model only")


def to_anthropic(messages: list[dict]) -> tuple[str, list[dict]]:
    """Harness messages → (system, Messages API messages): system messages joined into the system prompt, tool
    calls as tool_use blocks with ids, tool results as tool_result blocks in the next user message."""
    system, out, pending = [], [], []

    def add(role: str, blocks: list[dict]):
        if out and out[-1]["role"] == role:
            out[-1]["content"] += blocks
        else:
            out.append({"role": role, "content": blocks})

    for i, m in enumerate(messages):
        role, text = m.get("role", "user"), str(m.get("content") or "")
        if role == "system":
            if text.strip():
                system.append(text)
        elif role == "assistant":
            blocks = [{"type": "text", "text": text}] if text.strip() else []
            pending = []
            for j, c in enumerate(m.get("tool_calls") or []):
                fn = c.get("function") or {}
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args or "{}")
                    except ValueError:
                        args = {}
                pending.append(f"toolu_{i}_{j}")
                blocks.append({"type": "tool_use", "id": pending[-1], "name": fn.get("name", ""),
                               "input": args if isinstance(args, dict) else {}})
            if blocks:
                add("assistant", blocks)
        elif role == "tool":
            add("user", [{"type": "tool_result", "tool_use_id": pending.pop(0) if pending else f"toolu_{i}",
                          "content": text or "(empty)"}])
        else:
            blocks = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img}}
                      for img in m.get("images") or []]
            if text.strip():
                blocks.append({"type": "text", "text": text})
            if blocks:
                add("user", blocks)
    if out and out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "…"}]})
    return "\n\n".join(system), out


class AnthropicProvider(Provider):
    """Claude, through the Messages API and the official SDK (anthropic). Not local: conversations leave this machine.

    The key comes from the environment variable named by options["key_env"] (default ANTHROPIC_API_KEY), or is given
    (a request's own endpoint). options: "effort" (low…max; default medium, high with think), "max_tokens".
    Thinking blocks are not kept between calls: the anonymizer renumbers its tokens at each call anyway.
    """
    name = "anthropic"
    local = False
    DEFAULT_URL = "https://api.anthropic.com"
    DEFAULT_MODEL = "claude-opus-5-5"
    # Models that accept the server-side fallback on a refusal (fallbacks: "default").
    FALLBACKS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2"}

    def __init__(self, url, model, options=None, models=None, key: str | None = None):
        options = dict(options or {})
        key_env = options.pop("key_env", "ANTHROPIC_API_KEY")
        super().__init__(url or self.DEFAULT_URL, model or self.DEFAULT_MODEL, options, models)
        self.key = key if key is not None else os.environ.get(key_env, "")

    def request(self, messages, tools=None, *, model=None, think=False, max_tokens=None) -> dict:
        system, msgs = to_anthropic(messages)
        model = self.pick(model)
        kw: dict = {"model": model, "messages": msgs,
                    "max_tokens": int(max_tokens or self.options.get("max_tokens") or 64000)}
        if system:
            kw["system"] = system
        if tools:
            kw["tools"] = [{"name": t.get("name", ""), "description": t.get("description", ""),
                            "input_schema": t.get("parameters") or {"type": "object", "properties": {}}} for t in tools]
        if "haiku-4" not in model:
            kw["output_config"] = {"effort": self.options.get("effort") or ("high" if think else "medium")}
        if model in self.FALLBACKS:
            kw["betas"] = ["server-side-fallback-2026-07-01"]
            kw["fallbacks"] = "default"
        return kw

    async def stream(self, messages, tools=None, *, model=None, think=False, temperature=None, max_tokens=None):
        import anthropic
        from .texts import T
        kw = self.request(messages, tools, model=model, think=think, max_tokens=max_tokens)
        client = anthropic.AsyncAnthropic(api_key=self.key or None, base_url=self.url)
        thinking = False
        try:
            async with client.beta.messages.stream(**kw) as s:
                async for ev in s:
                    if ev.type == "content_block_start" and ev.content_block.type == "thinking" and not thinking:
                        thinking = True
                        yield {"type": "thinking"}
                    elif ev.type == "content_block_delta" and ev.delta.type == "text_delta" and ev.delta.text:
                        yield {"type": "content", "text": ev.delta.text}
                final = await s.get_final_message()
        except anthropic.APIStatusError as exc:
            raise ProviderError(exc.status_code, str(exc.message)[:500]) from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError(502, f"Claude API unreachable: {exc}") from exc
        finally:
            await client.close()
        if final.stop_reason == "refusal":
            yield {"type": "content", "text": T("anonymize.refused")}
        elif final.stop_reason != "max_tokens":    # a cut tool call is never run
            calls = [{"name": b.name, "arguments": b.input if isinstance(b.input, dict) else {}}
                     for b in final.content if b.type == "tool_use"]
            if calls:
                yield {"type": "tool_calls", "calls": calls}
        u = final.usage
        yield {"type": "done", "prompt_tokens": (u.input_tokens or 0) + (u.cache_read_input_tokens or 0)
               + (u.cache_creation_input_tokens or 0), "output_tokens": u.output_tokens or 0}

    async def openai_chat(self, payload: dict) -> httpx.Response:
        raise ProviderError(403, "the passthrough is for the local model only")

    def openai_stream(self, payload: dict):
        raise ProviderError(403, "the passthrough is for the local model only")


def remote(url: str, model: str, key: str) -> Provider:
    """A third-party model from an address pasted in an app: Claude's API (api.anthropic.com) through the Messages
    API, anything else as an OpenAI-compatible API. Only https; the key is used for this request and never kept."""
    from urllib.parse import urlsplit
    url = (url or "").strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ProviderError(400, "the third-party API address must start with https://")
    host = parts.hostname.lower()
    if host == "anthropic.com" or host.endswith(".anthropic.com"):
        base = f"https://{parts.netloc}"
        return AnthropicProvider(base, (model or "").strip() or AnthropicProvider.DEFAULT_MODEL, key=key)
    for suffix in ("/chat/completions", "/completions"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    if not (model or "").strip():
        raise ProviderError(400, "the third-party model's name is missing")
    return OpenAIProvider(url, model.strip(), key=key)


class AnonymizedProvider(Provider):
    """A third-party provider seen through the anonymizer: what leaves carries tokens, what comes back is restored.

    Each call builds its own table (token ↔ original) from the whole conversation, on this machine; the remote
    model reasons and calls tools with tokens, the harness runs the tools with the real values. The first event,
    {"type": "anonymized", "summary": {kind: count}, "last": <the last message as sent>}, says what was hidden.
    """
    name = "anonymized"
    local = False

    def __init__(self, remote: Provider, anonymizer, images: str = "drop"):
        super().__init__(remote.url, remote.model, remote.options, list(remote.allowed_models))
        self.remote = remote
        self.anonymizer = anonymizer
        self.images = images

    def pick(self, requested):
        return self.remote.pick(requested)

    async def models(self):
        return await self.remote.models()

    async def stream(self, messages, tools=None, **kw):
        from .anonymize import Blocked, StreamRestorer
        from .texts import T
        table = self.anonymizer.table()
        try:
            masked = await self.anonymizer.messages(messages, table, self.images)
        except Blocked as exc:
            raise ProviderError(403, T("anonymize.blocked", reason=str(exc))) from exc
        last = next((m.get("content") or "" for m in reversed(masked) if m.get("role") == "user"), "")
        yield {"type": "anonymized", "summary": table.summary(), "last": str(last)[:2000]}
        restorer = StreamRestorer(table)
        async for event in self.remote.stream(masked, tools, **kw):
            kind = event["type"]
            if kind == "content":
                text = restorer.feed(event["text"])
                if text:
                    yield {"type": "content", "text": text}
                continue
            rest = restorer.flush()
            if rest:
                yield {"type": "content", "text": rest}
            if kind == "tool_calls":
                yield {"type": "tool_calls", "calls": [{**c, "name": c.get("name", ""),
                                                        "arguments": table.restore_value(c.get("arguments"))}
                                                       for c in event["calls"]]}
            else:
                yield event
        rest = restorer.flush()
        if rest:
            yield {"type": "content", "text": rest}

    async def openai_chat(self, payload: dict) -> httpx.Response:
        raise ProviderError(403, "the passthrough is for the local model only")

    def openai_stream(self, payload: dict):
        raise ProviderError(403, "the passthrough is for the local model only")


PROVIDERS: dict[str, type[Provider]] = {"ollama": OllamaProvider, "openai": OpenAIProvider, "anthropic": AnthropicProvider}


def make(name: str, url: str, model: str, options: dict | None = None, models: list[str] | None = None) -> Provider:
    if name not in PROVIDERS:
        raise ValueError(f"unknown LLM provider {name!r} (known: {', '.join(PROVIDERS)})")
    return PROVIDERS[name](url, model, options, models)
