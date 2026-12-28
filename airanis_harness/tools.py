"""Tool groups: MCP servers and extensions, behind one interface.

The model sees each tool as "<group>__<tool>", so two groups may use the same tool names.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import asynccontextmanager

import httpx
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from .config import McpGroupConfig
from .collections import PREFIX as COLLECTION_TOOLS
from .mentions import TOOL as MENTION_TOOL
from .jobs import INTERNAL_TOOLS
from .extensions import Context, Registry, profile_allowed
from .texts import T, group_text, localize_tool

logger = logging.getLogger("airanis.tools")
SEPARATOR = "__"
TOOL_CACHE_SECONDS = 300




# MCP tool parameters the harness fills, never the model: the request's pictures (base64) and whole files
# ({name, type, data}), followed by the ones tools made during the answer.
# "zone_base64": the part of the last picture the person highlighted (a PNG, white on black, the shape of that picture; ""
# when nothing is), for tools that change pictures; its size in pixels may differ.
# "airanis_user": a stable key of the caller (not their id), for servers that keep things per person;
# "airanis_conversation": the client's conversation id; "airanis_said": the person's last message, word for word
# (what must come from the person, never from the model: a consent they state).
IMAGES, FILES, USER, CONVERSATION, SAID = "images_base64", "files", "airanis_user", "airanis_conversation", "airanis_said"
ZONE = "zone_base64"
FILLED = {IMAGES: lambda ctx: list(ctx.images[-3:]), FILES: lambda ctx: list(ctx.files[-5:]),
          USER: lambda ctx: user_key(ctx.user_id), CONVERSATION: lambda ctx: ctx.conversation,
          SAID: lambda ctx: getattr(ctx, "said", ""), ZONE: lambda ctx: getattr(ctx, "zone", "")}


# "airanis_data": a signed grant to keep the server's documents and memory for the caller (mcp_data.py), given
# only to servers with `data = true`.
DATA = "airanis_data"


# A tool may ask the person's device for something: a picture, a barcode or where it is. Its answer is then the JSON
# object {"airanis_ask": {"kind": "photo"|"barcode"|"location", "prompt": "..."}, "text": "..."}
# (airanis_mcp.McpService.ask); the app opens the camera or the scanner, or asks for the position, after the answer and
# sends what it got as the next message ("location": latitude, longitude and accuracy, in the person's words).
ASK = "airanis_ask"
ASK_KINDS = ("photo", "barcode", "location")


def device_request(text: str) -> tuple[str, dict | None]:
    """(text for the model, the device request or None)."""
    if not text.lstrip().startswith("{") or ASK not in text:
        return text, None
    try:
        obj = json.loads(text)
    except ValueError:
        return text, None
    ask = obj.get(ASK) if isinstance(obj, dict) else None
    if not isinstance(ask, dict) or ask.get("kind") not in ASK_KINDS:
        return text, None
    request = {"kind": ask["kind"], "prompt": str(ask.get("prompt") or "")[:200]}
    return (str(obj.get("text") or "") + "\n\n" + T(f"ask.{request['kind']}")).strip(), request


# A tool may ask the app to act on the phone (builtin/phone.py): {"airanis_device": {"type": ..., ...}, "text": ...}.
# The harness sends the action to the app as a "device" event; only the Android app runs it.
DEVICE = "airanis_device"
DEVICE_TYPES = ("app", "timer", "flashlight", "volume", "call", "sms", "directions", "settings", "camera", "miniapp", "widget")


def device_action(text: str) -> tuple[str, dict | None]:
    """(text for the model, the action for the phone or None)."""
    if not isinstance(text, str) or not text.lstrip().startswith("{") or DEVICE not in text:
        return text, None
    try:
        obj = json.loads(text)
    except ValueError:
        return text, None
    action = obj.get(DEVICE) if isinstance(obj, dict) else None
    if not isinstance(action, dict) or action.get("type") not in DEVICE_TYPES:
        return text, None
    return str(obj.get("text") or ""), action


def user_key(user_id: str) -> str:
    return hashlib.sha256(f"airanis-user:{user_id}".encode()).hexdigest()[:32] if user_id else ""


def takes_files(params: dict | None) -> bool:
    return FILES in ((params or {}).get("properties") or {})


def takes_zone(params: dict | None) -> bool:
    return ZONE in ((params or {}).get("properties") or {})


def _model_params(params: dict | None) -> dict:
    """A tool's parameters as the model sees them: without the ones the harness fills."""
    params = params or {"type": "object", "properties": {}}
    hidden = (set(FILLED) | {DATA}) & set(params.get("properties") or {})
    if not hidden:
        return params
    return {**params, "properties": {k: v for k, v in params["properties"].items() if k not in hidden},
            **({"required": [r for r in params["required"] if r not in hidden]} if "required" in params else {})}



class Failed(str):
    """The text of a tool call that did not work (still a plain string for the model): the apps show it as failed."""

class McpGroup:
    trusted = True      # the installation's own server; False: one a person added (connections.py)

    def __init__(self, cfg: McpGroupConfig, token: str = ""):
        self.cfg = cfg
        self.headers = {**cfg.headers, **({"Authorization": f"Bearer {token}"} if token else {})}
        self.transport = cfg.transport or ("sse" if cfg.url.rstrip("/").endswith("/sse") else "http")
        self._tools: list[dict] | None = None
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def session(self):
        if self.transport == "sse":
            async with sse_client(self.cfg.url, headers=self.headers or None) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session
        else:
            async with httpx.AsyncClient(headers=self.headers, timeout=httpx.Timeout(30, read=300)) as http:
                async with streamable_http_client(self.cfg.url, http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        yield session

    async def tools(self) -> list[dict]:
        async with self._lock:
            if self._tools is None or time.monotonic() - self._loaded_at > TOOL_CACHE_SECONDS:
                async with self.session() as session:
                    result = await session.list_tools()
                self._tools = [{"name": t.name, "description": t.description or "",
                                "parameters": t.inputSchema or {"type": "object", "properties": {}},
                                **({"annotations": t.annotations.model_dump(exclude_none=True)}
                                   if getattr(t, "annotations", None) else {}),
                                **({"input": t.meta["airanis/input"]} if (getattr(t, "meta", None) or {}).get("airanis/input") else {})}
                               for t in result.tools if t.name not in INTERNAL_TOOLS
                               and not (self.cfg.collections and t.name.startswith(COLLECTION_TOOLS))
                               and not (self.cfg.mentions and t.name == MENTION_TOOL)]
                self._loaded_at = time.monotonic()
        return self._tools

    async def call(self, tool: str, args: dict, progress=None) -> str:
        """progress(fraction or None, message): called with the server's progress notifications, if any."""
        async def on_progress(done: float, total: float | None, message: str | None = None) -> None:
            if progress is not None:
                progress(done / total if total else None, message or "")
        async with self.session() as session:
            result = await session.call_tool(tool, args, progress_callback=on_progress if progress else None)
        text = "\n".join(item.text for item in result.content if hasattr(item, "text"))
        if getattr(result, "isError", False):
            return Failed(T("tool.error", details=text or T("tool.no_details")))
        return text or T("tool.no_result")

    def allowed(self, ctx: Context) -> bool:
        return (self.cfg.anonymous or not ctx.anonymous) and profile_allowed(ctx.profile, self.cfg.profiles)


# What says best what a job is about, in this order: its first parameter found here holding a short text.
SUBJECT_KEYS = ("name", "title", "voice", "query", "question", "subject", "prompt", "text", "description", "url")


def _short(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


def _clause(text: str) -> str:
    """The first clause of a description: "Adds a voice to the library (…). Then…" → "Adds a voice to the library"."""
    text = " ".join((text or "").split())
    for stop in (". ", " (", " : ", ": ", " ; ", "; "):
        text = text.split(stop, 1)[0]
    return text.rstrip(" .")


def job_text(schema: dict, args: dict | None) -> tuple[str, str, list[list[str]]]:
    """For the work list: a readable title (the tool's own, else the first clause of its description, else its name
    in words), what it is about (a short argument) and the arguments as [label, value] (labels from the parameter
    descriptions). Filled and long arguments (files, base64, pasted texts) are left out."""
    name = str(schema.get("name") or "")
    title = _short(schema.get("title") or (schema.get("annotations") or {}).get("title")
                   or _clause(schema.get("description") or "") or name.replace("_", " ").capitalize(), 80)
    props = (schema.get("parameters") or schema.get("inputSchema") or {}).get("properties") or {}
    kept = {k: v for k, v in (args or {}).items()
            if k not in FILLED and k != DATA and v not in (None, "", [], {})
            and len(json.dumps(v, ensure_ascii=False, default=str)) <= 600}
    subject = next((_short(kept[k], 80) for k in SUBJECT_KEYS if isinstance(kept.get(k), str)), "")
    fields = []
    for k, v in list(kept.items())[:8]:
        desc = _clause((props.get(k) or {}).get("description") or "") if isinstance(props.get(k), dict) else ""
        label = _short(desc, 40) if desc and len(desc) <= 40 else k.replace("_", " ")
        value = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
        fields.append([label, _short(value, 200)])
    return title, subject, fields


class ToolBox:
    def __init__(self, mcp: dict[str, McpGroup], extensions: Registry, timeout: float = 120.0, jobs=None):
        overlap = set(mcp) & set(extensions.items)
        if overlap:
            raise ValueError(f"tool groups defined twice (MCP and extension): {sorted(overlap)}")
        self.mcp = mcp
        self.extensions = extensions
        self.timeout = timeout
        self.jobs = jobs                 # airanis_harness.jobs.Jobs: every call of a signed-in account is recorded
        self.grants = None               # mcp_data.Grants: data grants for the MCP servers allowed to keep data
        self.usage = None                # usage.Usage: one line per call (group, tool, time, failed), never what was sent
        if jobs is not None:
            jobs.status_caller = self._status

    def groups(self, ctx: Context) -> list[str]:
        return [g for g, m in self.mcp.items() if m.allowed(ctx)] + \
               [e.group for e in self.extensions if e.allowed(ctx) and e.tools]   # without tools: routes only

    def trusted(self, group: str) -> bool:
        """False for a server a person added from the apps (connections.py)."""
        return getattr(self.mcp.get(group), "trusted", True)

    def describe(self, group: str) -> tuple[str, str]:
        if group in self.mcp:
            cfg = self.mcp[group].cfg
            return group_text(group, "label", cfg.label or group), group_text(group, "description", cfg.description)
        ext = self.extensions[group]
        return group_text(group, "label", ext.label), group_text(group, "description", ext.description)

    def category(self, group: str) -> str:
        """Where the apps file the group: harness.toml, else the texts file, else the extension's, else "other"."""
        configured = self.mcp[group].cfg.category if group in self.mcp else ""
        coded = "" if group in self.mcp else self.extensions[group].category
        return configured or group_text(group, "category") or coded or "other"

    def hint(self, group: str, ctx: Context) -> str:
        if group in self.mcp:
            return group_text(group, "hint") or self.mcp[group].cfg.hint
        return self.extensions[group].hint_for(ctx)   # the texts file's hint by default (Extension.hint_for)

    async def tools(self, group: str) -> list[dict]:
        return await self.mcp[group].tools() if group in self.mcp else self.extensions[group].tools

    async def schemas(self, groups: list[str]) -> list[dict]:
        """Function schemas for the model, tools prefixed by their group. A server that is down is skipped."""
        out = []
        for group in groups:
            try:
                tools = await self.tools(group)
            except Exception as exc:  # an unreachable server must not break the chat
                logger.warning("tool group %s unavailable: %s", group, type(exc).__name__)
                continue
            for t in tools:
                local = localize_tool(group, t)
                params = local.get("parameters")
                out.append({**{k: v for k, v in local.items() if k not in ("annotations", "input")}, "name": f"{group}{SEPARATOR}{t['name']}",
                            "parameters": _model_params(params) if self.trusted(group) else params})
        return out

    async def call(self, qualified: str, args: dict, ctx: Context, allowed: set[str]) -> tuple[str, str, str]:
        """Run "<group>__<tool>". Returns (group, tool, text); errors come back as text for the model, of type Failed."""
        group, _, tool = qualified.partition(SEPARATOR)
        if not tool or group not in allowed:
            return group, tool, Failed(T("tool.unknown", name=repr(qualified)))
        if group in self.mcp and not self.mcp[group].allowed(ctx):
            return group, tool, Failed(group_text(group, "refusal") or T("tool.not_allowed"))
        if ctx.guard is not None:
            info = next((t.get("annotations") or {} for t in await self.tools(group) if t["name"] == tool), {})
            held = await ctx.guard(group, tool, args, info)
            if held is not None:
                return group, tool, held
        job = None
        if self.jobs is not None and ctx.user_id and not ctx.anonymous:
            from .creations import recipe
            try:
                schema = next((t for t in await self.tools(group) if t["name"] == tool), {"name": tool})
            except Exception:  # noqa: BLE001  server down: the call below says so
                schema = {"name": tool}
            short = T.get(f"tools.{group}.{tool}.title")     # a short title in the texts file, when there is one
            title, subject, fields = job_text({**localize_tool(group, schema), **({"title": short} if short else {})}, args)
            label = self.describe(group)[0]
            job = self.jobs.start(ctx.user_id, group, tool, f"{label} · {title}", ctx.conversation,
                                  {"recipe": recipe(group, tool, args, ctx)},
                                  title=title, subject=subject, fields=fields, group_label=label)
        failed, started = False, time.monotonic()
        try:
            if group in self.mcp:
                report = (lambda f, m: self.jobs.progress(job, f, m)) if job else None
                props = (next((t for t in await self.tools(group) if t["name"] == tool), {}).get("parameters") or {}) \
                    .get("properties") or {}
                if self.trusted(group):          # a server a person added gets what the model writes, nothing else
                    args = {**args, **{name: fill(ctx) for name, fill in FILLED.items() if name in props}}
                if DATA in props and self.trusted(group):
                    args[DATA] = self.grant(group, ctx)
                text = await asyncio.wait_for(self.mcp[group].call(tool, args, report), self.timeout)
            else:
                text = await asyncio.wait_for(self.extensions.call(group, tool, args, ctx), self.timeout)
        except asyncio.TimeoutError:
            text, failed = T("tool.timeout", tool=tool), True
        except Exception as exc:
            logger.warning("tool %s.%s failed: %s", group, tool, type(exc).__name__)
            text, failed = T("tool.failed", tool=tool, error=type(exc).__name__), True
        failed = failed or isinstance(text, Failed)
        if self.usage is not None and ctx.user_id and not ctx.anonymous:
            self.usage.record_tool(ctx.user_id, ctx.provenance, group, tool, int((time.monotonic() - started) * 1000), not failed)
        if job:
            text = self.jobs.after_tool(job, group, text, failed)
        return group, tool, Failed(text) if failed else text

    def grant(self, group: str, ctx: Context) -> str:
        """The data grant of an MCP server for this caller; empty when it may not keep data or nobody is signed in."""
        if self.grants is None or not self.mcp[group].cfg.data or ctx.anonymous or not ctx.user_id:
            return ""
        return self.grants.issue(group, ctx.user_id, ctx.profile, ctx.groups)

    async def _status(self, group: str, tool: str, args: dict) -> str:
        """job_status of a followed long job (MCP servers only)."""
        return await asyncio.wait_for(self.mcp[group].call(tool, args), 60)
