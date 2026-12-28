"""The chat loop: the model answers, calls tools, reads their results, and answers again, up to max_rounds.

Events sent to the client, one JSON object per line (NDJSON):
    {"status": "thinking"}                                   the model reasons
    {"status": "tool", "text": "weather.forecast"}           a tool runs
    {"message": {"content": "..."}, "done": false}           a piece of the answer
    {"tool_call": {"group", "label", "tool", "arguments", "ok", "result"}}   one per tool call (texts shortened)
    {"widget": {"id", "type", "title", "data"}}                             a result to draw (widgets.py)
    {"done": true, "tools_used": [...], "usage": {...}}      end of the answer
    {"done": true, "error": "..."}                           the answer failed
    {"anonymized": {"summary": {kind: n}, "last": "..."}}    a third-party model answers: what was hidden, what left
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from typing import AsyncIterator, Optional

from pydantic import BaseModel

from .priority import Priority
from .extensions import Context, mcp_requested
from .llm import AnonymizedProvider, Provider, ProviderError, remote as llm_remote
from .memory import MemoryClient, context_message
from . import commands, creations, mentions, widgets
from . import voice as voice_mod
from .texts import T
from .tools import FILES, IMAGES, SEPARATOR, ToolBox, device_action, device_request, takes_files, takes_zone, Failed

logger = logging.getLogger("airanis.loop")

LIVE_MAX = 6           # pictures of a camera or a screen a question may come with (ChatRequest.live)
CLAIM_MAX = 1500       # characters: a longer answer is not read as the announcement of some work (claims_work)


class ChatRequest(BaseModel):
    messages: list[dict]
    model: str = ""
    tools: list[str] = []          # tool groups the client enables for this request
    memories: list[str] = []       # memories the request may read (and the memory group write)
    shared: list[str] = []         # memories a group shares (the gateway checks membership): read, and written on request
    images: list[str] = []         # base64 images attached to the last user message
    # "camera" or "screen": images are the last moments of what the person is showing while they talk, oldest first. Seen
    # by this server's own model for this answer only: never by a third-party one, given to a tool nor kept.
    live: str = ""
    # Files of the conversation a tool may need whole (an Office document to edit): {name, type, data (base64)}.
    # Never shown to the model; given to MCP tools with a "files" parameter.
    files: list[dict] = []
    # The part of the last picture of images the person highlighted: {"mask": PNG in base64, white on black, given to the
    # tools with a "zone_base64" parameter; "view": that picture with the part in colour, for the model to know what is there}.
    zone: dict = {}
    think: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    provenance: str = ""
    conversation: str = ""         # client's conversation id (links the jobs it starts)
    project: str = ""              # client's project id of the conversation (its work document, builtin/workdoc.py)
    assistant: str = ""            # voice assistant mode: the assistant's name (adds the [voice] hint)
    capture: bool = False          # quick capture: one request to act on, not a conversation (adds [capture] hint)
    routing: bool = True           # let the harness add tool groups by the meaning of the message (routing.py)
    only_tools: bool = False       # the groups in tools and no others (a mini-app's chat): no routing, no group added by
                                   # the words of the message or by the files sent
    research: bool = False         # deep research on the last question (research.py) instead of a normal answer
    command: str = ""              # "group.tool": the person calls this tool with "/", without the model (commands.py)
    creations: list[str] = []      # with command: ids of the person's creations it works on
    implied: bool = False          # with command: its pictures are the latest of the conversation, not sent with it
    turn: str = ""                 # client's id of this answer: it then survives a lost connection (turns.py)
    memory: str = ""               # "explicit": nothing read from or kept in memory unless the person asks (a mini-app)
    cloud: bool = False            # answer with the third-party model, through the anonymizer ([cloud], llm.AnonymizedProvider)
    # The third-party API the app chose (its settings): {"url", "model", "key"}; with cloud=true it replaces [cloud].
    # The key serves this request only: never logged nor kept.
    cloud_api: dict = {}
    confirm_cost: bool = False        # the caller has shown the estimate for an external API request
    # Where the person is, as the app knows it: {"lat", "lon", "accuracy" (m), "label" (a place's name or address),
    # "source": "phone" (its position now) | "default" (the place set in the app's settings)}. Told to the model.
    location: dict = {}


class Places:
    """Names of the places the phones send as coordinates, from a Nominatim-compatible /reverse ([location]
    reverse_url): "Rue X, Quartier, Ville, Pays". Remembered by ~100 m; nothing (coordinates only) when it is slow or
    down, so a sleeping server never holds an answer up."""

    def __init__(self, url: str, timeout: float = 2.0, language: str = ""):
        self.url, self.timeout, self.language = url.rstrip("/"), timeout, language
        self.cache: dict[tuple, str] = {}

    async def name(self, lat: float, lon: float) -> str:
        key = (round(lat, 3), round(lon, 3))
        if key in self.cache:
            return self.cache[key]
        import httpx
        params = {"format": "jsonv2", "lat": lat, "lon": lon, "zoom": 17, "addressdetails": 1}
        if self.language:
            params["accept-language"] = self.language
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=self.timeout) as c:
                r = await c.get(self.url if self.url.endswith("/reverse") else self.url + "/reverse", params=params)
                d = r.json() if r.status_code == 200 else {}
        except Exception:      # slow, down, not JSON: the coordinates alone
            return ""
        a = d.get("address") or {}
        pick = lambda *keys: next((a[k] for k in keys if a.get(k)), "")
        parts = [pick("road", "pedestrian", "path"), pick("neighbourhood", "suburb", "quarter"),
                 pick("city", "town", "village", "municipality"), pick("country")]
        label = ", ".join(dict.fromkeys(p for p in parts if p)) or str(d.get("display_name") or "")[:160]
        if len(self.cache) > 500:
            self.cache.clear()
        self.cache[key] = label
        return label


def location_text(loc: dict) -> str:
    """The person's location as a line for the model, or "" (nothing usable)."""
    if not isinstance(loc, dict):
        return ""
    label = " ".join(str(loc.get("label") or "").split())[:200]
    try:
        lat, lon = float(loc["lat"]), float(loc["lon"])
        coords = f"{lat:.5f}, {lon:.5f}" if -90 <= lat <= 90 and -180 <= lon <= 180 else ""
    except (KeyError, TypeError, ValueError):
        coords = ""
    if not label and not coords:
        return ""
    where = f"{label} ({coords})" if label and coords else label or coords
    try:
        acc = int(float(loc.get("accuracy") or 0))
    except (TypeError, ValueError):
        acc = 0
    if loc.get("source") == "default":
        return T("user.location_default", where=where)
    return T("user.location", where=where) + (T("user.location_accuracy", meters=acc) if acc > 0 else "")


def _plain(text) -> str:
    return " ".join(str(text or "").split())


DOCUMENT = re.compile(r'<document name="([^"\n]{1,180})">\n(.*?)\n</document>', re.DOTALL)
DATA_FILE = re.compile(r"\.(csv|tsv|json|jsonl|txt|md|xml|ya?ml|log)$", re.IGNORECASE)

ATTACHED = re.compile(r"<(document|attachment)\b[^\n]*?>.*?</\1>", re.DOTALL)      # what the apps add under the message


def text_files(messages: list[dict]) -> list[dict]:
    """The text files people attached: the apps send them as <document> blocks, for the model to read; a tool that
    works on files (a calculation on a CSV) needs them as files. The last three."""
    out: dict[str, dict] = {}
    for m in messages or []:
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            for name, text in DOCUMENT.findall(m["content"]):
                if DATA_FILE.search(name):
                    out.pop(name, None)
                    out[name] = {"name": name, "type": "text/plain", "data": base64.b64encode(text.encode()).decode()}
    return list(out.values())[-3:]


def claims_work(text: str) -> bool:
    """Whether an answer says some work was started ("I have started the training"), by the patterns of the texts file
    (loop.claims). Code, quotes and long texts (a story, an explanation) are left out."""
    pattern = T.get("loop.claims")
    text = re.sub(r"```.*?(```|$)|`[^`\n]*`|^\s*>.*$|«[^»]*»|\"[^\"\n]*\"|“[^”]*”", " ", text or "", flags=re.S | re.M)
    if not pattern or len(text) > CLAIM_MAX:
        return False
    try:
        return any(re.search(pattern, s, re.IGNORECASE) for s in re.findall(r"[^.!?\n]+[.!?\n]?", text.replace("’", "'").replace("*", ""))
                   if not s.endswith("?"))
    except re.error:
        logger.warning("loop.claims is not a valid pattern")
        return False


def last_user_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            return str(m.get("content") or "")
    return ""


class ChatLoop:
    def __init__(self, llm: Provider, toolbox: ToolBox, memory: MemoryClient | None = None,
                 system_prompt: str = "", max_rounds: int = 8, personas=None):
        self.llm = llm
        self.toolbox = toolbox
        self.memory = memory
        self.system_prompt = system_prompt
        self.max_rounds = max_rounds
        self.personas = personas        # the assistant's name and instructions for this person (personas.py)
        self.store = None               # Entities: where the files tools make are kept (creations.py)
        self.capture_tools: list[str] = ["tasks", "calendar", "messages", "schedule"]   # [capture] tools
        self.router = None              # routing.Router: groups added by meaning
        self.compressor = None          # compress.Compressor: summary of the oldest messages of a long conversation
        self.research = None            # research.Research: deep research pipeline
        self.usage = None               # usage.Usage: one line per answer (metadata only)
        self.priority = Priority()      # conversations first, background work (scheduler, agent) when calm
        self.consider = False           # [memory] consider: each exchange goes to the memory's /consider
        self.cloud = None               # llm.AnonymizedProvider: the third-party model, for requests with cloud=true
        self.cloud_profiles: set[str] = {"admin", "user"}   # [cloud] profiles allowed to use it
        self.anonymizer = None          # anonymize.Anonymizer (local model): for the third-party API an app gives
        self.anonymize_images = "drop"
        self.commands = None            # commands.Commands: the tools people call with "/"
        self.places = None              # Places: names for the coordinates of req.location ([location] reverse_url)

    async def prepare(self, req: ChatRequest, ctx: Context) -> tuple[list[dict], list[str]]:
        """Messages for the model and the tool groups it may use."""
        allowed = set(self.toolbox.groups(ctx))
        last = last_user_text(req.messages)
        if req.live:
            req.images = req.images[-LIVE_MAX:]
        # Creations cited by their code (#audio-c3po-4f2a): their files come with the message, for the tools.
        images, files, cited, missing = await creations.cited(last, self.store, ctx)
        if images or files:
            req.images = list(req.images) + images
            req.files = list(req.files) + files
            ctx.images[:] = creations.arranged(last, ctx.images, images, cited)[0]
            ctx.files.extend(files)
        wanted = list(req.tools) + (list(self.capture_tools) if req.capture else [])
        groups = list(dict.fromkeys([g for g in wanted if g in allowed]
                                    + ([] if req.only_tools else
                                       [g for g in self.toolbox.extensions.autoload(last, ctx) if g in allowed]
                                       + [g for g in mcp_requested(self.toolbox.mcp, last) if g in allowed])))
        if req.files and not req.only_tools:       # documents sent whole: the groups whose tools take them are offered
            for g in [g for g in allowed if g in self.toolbox.mcp and g not in groups and self.toolbox.trusted(g)]:
                try:
                    if any(takes_files(t.get("parameters")) for t in await self.toolbox.tools(g)):
                        groups.append(g)
                except Exception:
                    pass
        owners, names = mentions.named(self.toolbox, last, ctx) if "#" in last else ([], [])
        if not req.only_tools:                     # "#lamp:desk": the group whose thing is named
            groups += [g for g in owners if g in allowed and g not in groups]
        if ctx.zone and not req.only_tools:        # a part highlighted: the groups that can change only this part
            for g in [g for g in allowed if g in self.toolbox.mcp and g not in groups and self.toolbox.trusted(g)]:
                try:
                    if any(takes_zone(t.get("parameters")) for t in await self.toolbox.tools(g)):
                        groups.append(g)
                except Exception:  # noqa: BLE001  a server that is down is not offered
                    pass
        if self.router is not None and req.routing and not req.capture and not req.only_tools:
            groups += [g for g in await self.router.route(req.messages, [g for g in allowed if g not in groups])
                       if g not in groups]
        base = self.system_prompt or T.get("system") or ""
        system = [base] if base else []
        persona = self.personas.for_ctx(ctx) if self.personas is not None else {}
        if persona.get("name"):
            system.append(T("assistant.name", name=persona["name"]))
        if persona.get("prompt"):
            system.append(persona["prompt"])
        if ctx.name and not ctx.anonymous:
            system.append(T("user.name", name=ctx.name))
        # Not to a third-party model: a position is not a name the anonymizer could hide.
        loc = dict(req.location) if isinstance(req.location, dict) else {}
        if self.places is not None and not req.cloud and not loc.get("label") and "lat" in loc and "lon" in loc:
            try:
                loc["label"] = await self.places.name(float(loc["lat"]), float(loc["lon"]))
            except (TypeError, ValueError):
                pass
        where = "" if req.cloud else location_text(loc)
        if where:
            system.append(where)
        system += [h for h in (self.toolbox.hint(g, ctx) for g in groups) if h]
        speaker = voice_mod.SPEAKERS.speaker_of(ctx.user_id, last) if voice_mod.SPEAKERS and ctx.user_id else ""
        if speaker:
            system.append(T("voice.speaker", name=speaker))
        if req.live and req.images:
            system.append(T("live.screen" if req.live == "screen" else "live.camera", n=len(req.images)))
        if req.assistant.strip():
            system.append(T("voice.hint", name=req.assistant.strip()[:40]))
        if cited:
            system.append(T("creations.cited", list="; ".join(cited)))
        if missing:
            system.append(T("creations.cited_missing", codes=", ".join(missing)))
        if names and any(g in groups for g in owners):
            system.append(T("mentions.named", list=", ".join(names[:20])))
        view = str(req.zone.get("view") or "") if ctx.zone and not req.cloud else ""
        if ctx.zone:
            system.append(T("zone.hint") + (" " + T("zone.view") if view else ""))
        if req.capture:
            system.append(T("capture.hint"))
        explicit = req.memory == "explicit"
        if explicit:
            system.append(T("memory.explicit_only"))
        messages = ([{"role": "system", "content": "\n\n".join(system)}] if system else []) + list(req.messages)
        if self.memory and (ctx.memories or ctx.shared) and last and not explicit:
            found = context_message(await self.memory.search(ctx.memories + ctx.shared, last))
            if found:
                messages.insert(1 if system else 0, found)
        if req.images:
            for i in range(len(messages) - 1, -1, -1):
                if messages[i].get("role") == "user":
                    messages[i] = {**messages[i], "images": list(req.images) + ([view] if view else [])}
                    break
        return messages, groups

    def provider(self, req: ChatRequest, ctx: Context) -> Provider:
        """The local model, or the third-party one behind the anonymizer when the request asks and may."""
        if ctx.profile == "child" and (req.cloud or not self.llm.local):
            raise ProviderError(403, T("anonymize.child"))         # whatever the configuration says
        if req.live and (req.cloud or not self.llm.local):
            raise ProviderError(403, T("live.local_only"))         # a picture cannot be anonymized
        if not req.cloud:
            return self.llm
        if ctx.anonymous or ctx.profile not in self.cloud_profiles:
            raise ProviderError(403, T("anonymize.unavailable"))
        api = req.cloud_api or {}
        if api.get("url"):
            if self.anonymizer is None:
                raise ProviderError(403, T("anonymize.unavailable"))
            remote = llm_remote(str(api.get("url", "")), str(api.get("model") or ""), str(api.get("key") or ""))
            return AnonymizedProvider(remote, self.anonymizer, self.anonymize_images)
        if self.cloud is None:
            raise ProviderError(403, T("anonymize.unavailable"))
        return self.cloud

    async def _missed(self, req: ChatRequest, ctx: Context, groups: list[str], schemas: list[dict]) -> list[dict]:
        """The tools to offer once more after an announcement without a tool: those already there and the closest group
        this person may use, added to `groups`. [] when there is none to add."""
        if self.router is None or not req.routing or req.capture or req.only_tools:
            return []
        group = await self.router.nearest(req.messages, [g for g in self.toolbox.groups(ctx) if g not in groups])
        added = await self.toolbox.schemas([group]) if group else []
        if not added:
            return []
        groups.append(group)
        return [*schemas, *added]

    async def _stream(self, background: bool, *args, llm: Provider | None = None, **kwargs) -> AsyncIterator[dict]:
        llm = llm or self.llm
        if background:
            async for event in llm.stream(*args, **kwargs):
                yield event
            return
        async with self.priority.interactive():
            async for event in llm.stream(*args, **kwargs):
                yield event

    async def run(self, req: ChatRequest, ctx: Context) -> AsyncIterator[dict]:
        """The answer's events; the last one also goes to the usage log (usage.py): never what was said."""
        started, last, first = time.monotonic(), {}, None
        try:
            async for event in self._run(req, ctx):
                if event.get("done"):
                    last = event
                elif first is None and "message" in event:
                    first = int((time.monotonic() - started) * 1000)   # the first word shown
                yield event
        finally:
            if self.usage is not None and not ctx.anonymous and not req.command:     # a command: counted as a tool call
                u = last.get("usage") or {}
                try:
                    llm = self.provider(req, ctx)
                except ProviderError:
                    llm = self.llm
                self.usage.record(ctx.user_id, ctx.provenance, llm.pick(req.model or None),
                                  list(last.get("tools_used") or []), u.get("prompt", 0), u.get("output", 0),
                                  int((time.monotonic() - started) * 1000), bool(last) and not last.get("error"),
                                  ttft_ms=first, project=ctx.project or req.project)

    def context_info(self, prompt_tokens: int, compressed: int) -> dict:
        """How full the model's context was for the last call of this answer, for the gauge of the apps."""
        size = int((self.llm.options or {}).get("num_ctx") or 0)
        limit = self.compressor.limit if self.compressor is not None else 0
        return {"tokens": prompt_tokens, "size": size, "compress_at": limit, "compressed": compressed}

    def _label(self, group: str) -> str:
        return self.toolbox.describe(group)[0] if group in self.toolbox.mcp or group in self.toolbox.extensions else group

    async def _result(self, group: str, tool: str, args: dict, text: str, ctx: Context, out: dict) -> AsyncIterator[dict]:
        """The events of a tool's answer (a request to the device, files, widgets, the call itself); out["text"]: what is
        left to read."""
        ok = not isinstance(text, Failed)
        text, ask = device_request(text)
        if ask is not None:                  # the app opens the camera or the scanner after the answer
            yield {"ask": ask}
        text, act = device_action(text)
        if act is not None:                  # the Android app acts on the phone (builtin/phone.py)
            yield {"device": act}
        # Files the tool made (an MCP server's map, chart…): the person's creations, shown with the answer.
        text, made = await creations.extract(text, self.store, ctx, group,
                                             creations.recipe(group, tool, args, ctx))
        for doc in made:
            image = doc.pop("image_base64", None)
            whole = doc.pop("file_base64", None)
            if image:                              # the next tool can work on it ("now crop it")
                ctx.images.append(image)
                ctx.zone = ""                      # it was on the picture before this one
            if whole:                              # same for a document ("now add a slide")
                ctx.files.append({"name": doc.get("filename") or doc.get("name") or "file",
                                  "type": doc.get("type", ""), "data": whole})
            yield {"creation": doc}
        # Widgets (a table, a chart, a tablature…): drawn by the app under the answer.
        text, shown = widgets.extract(text)
        for w in shown:
            yield {"widget": w}
        # What was called, with what, and what came back: the apps show it under the answer.
        yield {"tool_call": {"group": group, "label": self._label(group),
                             "tool": tool, "arguments": json.dumps(args, ensure_ascii=False)[:1500], "ok": ok,
                             "result": text[:2000]}}
        out["text"] = text

    async def _command(self, req: ChatRequest, ctx: Context) -> AsyncIterator[dict]:
        """A tool the person calls with "/": no model, its result is the answer (commands.py)."""
        said = last_user_text(req.messages)
        try:
            group, tool = await self.commands.find(req.command, ctx)
            own, files = await creations.fetch(req.creations, self.store, ctx)
            cited, more, lines, missing = await creations.cited(said, self.store, ctx)
            if missing:                              # never done without what the person named
                raise commands.Misused(T("creations.cited_missing", codes=", ".join(missing)).strip("[]"))
            ctx.images[:], words = creations.arranged(ATTACHED.sub("", said), [*ctx.images, *own], cited, lines, req.implied or bool(req.creations))
            if cited and ctx.zone and ctx.images[-1:] != req.images[-1:]:
                ctx.zone = ""                        # it was drawn on another one
            ctx.files += [*files, *more]
            sent = text_files(req.messages[-1:]) or ([] if ctx.images or ctx.files else text_files(req.messages))
            ctx.files[:0] = [f for f in sent if f["name"] not in {x.get("name") for x in ctx.files}]
            props = (tool.get("parameters") or {}).get("properties") or {}
            if FILES in props and IMAGES not in props:           # it only reads files: the pictures come as such
                ctx.files += [{"name": f"picture-{i}.{e}", "type": f"image/{e}", "data": b} for i, b in enumerate(ctx.images, 1)
                              for e in ["png" if b.startswith("iVBOR") else "webp" if b.startswith("UklGR") else "jpeg"]]
            kinds = {commands.kind(str(f.get("type") or "")) for f in ctx.files} | ({"image"} if ctx.images else set())
            # The names of the files cited are not part of the text.
            words = creations.CODE_RE.sub("", words).strip()
            if FILES not in props and " " not in words and "\n" not in words:        # "/name" with a text file: its text is the text
                words += " " + "\n\n".join(t for _, t in DOCUMENT.findall(said))
            args, text = self.commands.arguments(group, tool, words, kinds)
        except commands.Misused as exc:
            yield {"message": {"content": str(exc)}, "done": False}
            yield {"done": True, "tools_used": [], "usage": {}}
            return
        ctx.said = text
        yield {"status": "tool", "text": req.command}
        _, _, text = await self.toolbox.call(f"{group}{SEPARATOR}{tool['name']}", args, ctx, {group})
        result, seen = {}, set()
        async for event in self._result(group, tool["name"], args, text, ctx, result):
            seen |= set(event)
            yield event
        # A widget's text only says to the model what the person sees.
        text = "" if "widget" in seen else commands.readable(result["text"]) or ("" if "creation" in seen else T("command.done"))
        if text:
            yield {"message": {"content": text}, "done": False}
        yield {"done": True, "tools_used": [group], "usage": {}}

    async def _run(self, req: ChatRequest, ctx: Context) -> AsyncIterator[dict]:
        if req.command and self.commands is not None:
            async for event in self._command(req, ctx):
                yield event
            return
        compressed = 0
        if self.compressor is not None and not req.capture:
            if self.compressor.needs_work(req.messages):
                yield {"status": "compressing"}
            before = len(req.messages)
            req = req.model_copy(update={"messages": await self.compressor.apply(req.messages)})
            if len(req.messages) < before:
                compressed = before - len(req.messages) + 1     # the messages summarised into one
        if req.research and self.research is not None and self.research.available(ctx):
            async for event in self.research.run(req.messages, ctx, req.model or None):
                yield event
            yield {"done": True, "tools_used": [self.research.group], "usage": {}}
            return
        try:
            llm = self.provider(req, ctx)
        except ProviderError as exc:
            yield {"done": True, "error": str(exc)}
            return
        if self.usage is not None and not llm.local:
            # Reserve the requested maximum before the call. Actual usage is recorded at the end; this conservative
            # check is what prevents a long generation from crossing a personal daily/monthly ceiling unnoticed.
            cfg = self.usage.prices.get("limits", {}) if isinstance(self.usage.prices, dict) else {}
            model = llm.pick(req.model or None)
            try:
                cap = self.usage.budget(ctx.user_id, model, sum(len(str(m.get("content") or "")) // 4 for m in req.messages),
                                        req.max_tokens or int(cfg.get("max_output_tokens", 4096)), int(cfg.get("daily", 0)), int(cfg.get("monthly", 0)))
            except (TypeError, ValueError):
                cap = {"allowed": True, "estimated": 0}
            if not cap["allowed"]:
                yield {"done": True, "error": "external API budget reached", "budget": cap}
                return
            if cap["estimated"] >= int(cfg.get("confirm_above", 100000)) and not req.confirm_cost:
                yield {"done": True, "error": "confirm estimated external API cost", "budget": cap}
                return
        # First in the list: the files sent whole and the ones tools make come after, and count as the latest.
        ctx.files[:0] = [f for f in text_files(req.messages) if f["name"] not in {x.get("name") for x in ctx.files}]
        messages, groups = await self.prepare(req, ctx)
        schemas = await self.toolbox.schemas(groups) if groups else []
        offered = len(groups)
        named = mentions.named(self.toolbox, last_user_text(req.messages), ctx)[1]
        # What the message asks for sure (groups.<g>.request): a tool is expected, whatever the answer says
        expected = [g for g in mcp_requested(self.toolbox.mcp, last_user_text(req.messages)) if g in groups]
        used: list[str] = []
        usage = {"prompt": 0, "output": 0}
        last_prompt = 0
        # A local model sometimes copies one of its earlier answers word for word (an old refusal) instead of calling
        # the tool again: such an answer is held back while it matches, and asked again once if it ends the same.
        # Only while no tool ran for this answer: "Here is C3PO saying hello." may rightly repeat an earlier line.
        earlier = {_plain(m.get("content")) for m in req.messages if m.get("role") == "assistant"
                   and len(_plain(m.get("content"))) >= 40} if schemas else set()
        retried = False
        called = False                   # a tool was called for this answer, whatever came of it
        pushed = False                   # asked again, once, because no tool was called
        announced = False                # it said some work was started while none was: asked again, once
        worked = False                   # a tool ran for this answer, and did not fail
        try:
            background = self.priority.is_background(ctx.provenance)
            for _ in range(self.max_rounds):
                content, calls = "", []
                held, holding = "", bool(earlier) and not retried and not used   # once a tool ran, nothing held
                tags = creations.MediaTags()     # <audio src="…"> the model writes: the files show under the answer
                if background:
                    await self.priority.wait()
                async for event in self._stream(background, messages, schemas or None, llm=llm, model=req.model, think=req.think,
                                                temperature=req.temperature, max_tokens=req.max_tokens):
                    kind = event["type"]
                    if kind == "content":
                        piece = tags.feed(event["text"])
                        if piece:
                            content += piece
                            if holding:
                                held += piece
                                if any(e.startswith(_plain(held)) for e in earlier):
                                    continue
                                holding, piece, held = False, held, ""
                            yield {"message": {"content": piece}, "done": False}
                    elif kind == "thinking":
                        yield {"status": "thinking"}
                    elif kind == "anonymized":
                        yield {"anonymized": {"summary": event.get("summary") or {}, "last": event.get("last", "")}}
                    elif kind == "tool_calls":
                        calls += event["calls"]
                    elif kind == "done":
                        usage["prompt"] += event.get("prompt_tokens", 0)
                        last_prompt = event.get("prompt_tokens", 0) or last_prompt
                        usage["output"] += event.get("output_tokens", 0)
                piece = tags.flush()
                if piece:
                    content += piece
                    held += piece if holding else ""
                    if not holding:
                        yield {"message": {"content": piece}, "done": False}
                if holding:
                    if not calls and _plain(content) in earlier:     # the same answer again, no tool called
                        logger.info("answer copied from an earlier one: asked again")
                        retried = True
                        messages.append({"role": "system", "content": T("loop.copied")})
                        continue
                    if held:
                        yield {"message": {"content": held}, "done": False}
                if not calls:
                    claims = claims_work(content)
                    if schemas and not called:           # to look into it without reading what was said
                        logger.info("no tool called: %d characters, question=%s, claims=%s, expected=%s, asked again=%s", len(content),
                                    content.rstrip().endswith("?"), claims, ",".join(expected), pushed)
                    if tags.dropped and not content.strip():     # only a made-up <audio src="…">: no file was made
                        content = T("loop.no_file_made")
                        yield {"message": {"content": content}, "done": False}
                    elif not called and not pushed and (claims or expected and not content.rstrip().endswith("?")) \
                            and (missed := (await self._missed(req, ctx, groups, schemas) if claims else []) or schemas):
                        # "I have started the training" while nothing was called: asked again, once, with the closest group
                        # it was not given; or the message names a tool's work for sure and got only words (the routing may have left out the very tool the message needs)
                        schemas = missed
                        logger.info("no tool called for the work %s: asked again", "announced" if claims else "expected")
                        pushed, announced = True, claims
                        messages.append({"role": "assistant", "content": content})
                        hint = self.toolbox.hint(groups[-1], ctx) if len(groups) > offered else ""
                        messages.append({"role": "system", "content": "\n\n".join(x for x in (hint, T("loop.act" if claims else "loop.expected")) if x)})
                        yield {"message": {"content": "\n\n"}, "done": False}
                        continue
                    elif schemas and not worked and (announced or claims):
                        # Still nothing: said to the person, not remembered
                        logger.info("answer announcing work no tool started")
                        yield {"message": {"content": "\n\n" + T("loop.not_started")}, "done": False}
                        content = ""
                    break
                messages.append({"role": "assistant", "content": content, "tool_calls": [
                    {"function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]})
                called = True
                for call in calls:
                    args = call["arguments"]
                    if isinstance(args, str):
                        try:
                            args = json.loads(args or "{}")
                        except ValueError:
                            args = {}
                    args = mentions.bare(args, named) if named else args
                    group, tool, text = await self.toolbox.call(call["name"], args, ctx, set(groups))
                    yield {"status": "tool", "text": f"{group}.{tool}"}
                    result = {}
                    async for event in self._result(group, tool, args, text, ctx, result):
                        worked = worked or bool((event.get("tool_call") or {}).get("ok"))
                        yield event
                    text = result["text"]
                    if group in groups and group not in used:
                        used.append(group)
                    messages.append({"role": "tool", "tool_name": call["name"], "content": text})
            else:
                yield {"message": {"content": "\n\n" + T("loop.too_many_calls")}, "done": False}
        except ProviderError as exc:
            logger.warning("model error %s: %s", exc.status, exc)
            yield {"done": True, "error": T("loop.model_error", error=str(exc))}
            return
        self._consider(req, ctx, content)
        yield {"done": True, "tools_used": used, "usage": usage, "context": self.context_info(last_prompt, compressed)}

    def _consider(self, req: ChatRequest, ctx: Context, answer: str) -> None:
        """Lets the memory service decide whether this exchange holds something to remember (in the background)."""
        if not (self.consider and self.memory and ctx.memories and answer.strip()) or req.capture or req.memory == "explicit" \
                or self.priority.is_background(ctx.provenance):
            return
        question = last_user_text(req.messages).strip()
        if not question:
            return
        text = f"{T('compress.user')}: {question[:4000]}\n\n{T('compress.assistant')}: {answer.strip()[:4000]}"

        async def send():
            try:
                await self.memory.consider(ctx.memories[0], text, ctx.conversation)
            except Exception as exc:
                logger.warning("memory consider failed: %s", type(exc).__name__)
        asyncio.get_running_loop().create_task(send())
