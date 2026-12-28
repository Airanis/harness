"""Extensions: Python modules that add a tool group to the harness, with optional routes and background tasks.

Use an extension for tools that need the caller's identity, the harness's own services (memory, model) or that are
too small to deserve their own MCP server. For anything else, prefer an MCP server (see airanis_mcp).

Write one by subclassing Extension; each method marked with @tool becomes a tool of the group:

    class Clock(Extension):
        group = "clock"
        label = "Clock"
        description = "Current date and time."

        @tool
        async def now(self, timezone: Annotated[str, "IANA name, e.g. Europe/Paris"] = "UTC") -> str:
            '''Current date and time in a time zone.'''
            ...

    EXTENSION = Clock()

Enable it by module name: `[extensions] enabled = ["clock"]` in harness.toml, or AIRANIS_EXTENSIONS=clock. Modules
are searched next to the harness and in the directories of `[extensions] path` / AIRANIS_EXTENSIONS_PATH.
"""
from __future__ import annotations

import importlib
import inspect
import logging
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .schema import invoke, marked_tools, tool  # noqa: F401  (tool is re-exported)
from .texts import T, group_text

logger = logging.getLogger("airanis.extensions")



def request_pattern(ext: "Extension") -> Optional[re.Pattern]:
    """The regular expression that activates a group by itself: [groups.<group>] request in the texts file
    (so it follows the language), else the extension's request_re."""
    text = group_text(ext.group, "request")
    if not text:
        return ext.request_re
    if _patterns.get(ext.group, (None,))[0] != text:
        _patterns[ext.group] = (text, re.compile(text, re.IGNORECASE))
    return _patterns[ext.group][1]


_patterns: dict[str, tuple[str, re.Pattern]] = {}


def mcp_requested(servers, text: str) -> list[str]:
    """MCP groups a message asks for in so many words: [groups.<group>] request in the texts files, a regular
    expression (for a request meaning finds badly, e.g. "say it with Yoda's voice", where the name weighs most)."""
    found = []
    for group in servers or {}:
        pattern = group_text(group, "request")
        if not pattern:
            continue
        if _patterns.get(group, (None,))[0] != pattern:
            try:
                _patterns[group] = (pattern, re.compile(pattern, re.IGNORECASE))
            except re.error:
                logger.warning("unreadable request pattern of group %s", group)
                _patterns[group] = (pattern, None)
        compiled = _patterns[group][1]
        if compiled is not None and compiled.search(text or ""):
            found.append(group)
    return found


def profile_allowed(profile: str, allowed) -> bool:
    """Built-in profiles are admin, user and child; an admin may use everything a user may."""
    return profile in allowed or (profile == "admin" and "user" in allowed)

@dataclass
class Context:
    """Who is calling. Filled by the harness from the request; extensions only read it."""
    user_id: str = ""
    name: str = ""                  # the person's display name, as the gateway gives it (X-Airanis-User-Name)
    profile: str = "user"           # admin, user, child, or your own: only groups listing it are offered
    anonymous: bool = True          # caller without a valid token
    provenance: str = ""            # client that sent the request (chat, voice, agent…)
    groups: tuple = ()              # groups of the identity provider, as the gateway gives them (X-Airanis-Groups)
    memories: list[str] = field(default_factory=list)   # memories the request may read and write
    shared: list[str] = field(default_factory=list)     # memories a group shares, already checked by the gateway
    conversation: str = ""          # id of the client's conversation, when it gives one (jobs link back to it)
    project: str = ""               # id of the client's project the conversation belongs to (work document)
    # Images of the request (base64), then those the tools made during it: given to MCP tools that take an
    # images_base64 parameter (hidden from the model), so "crop it" works on the photo just sent or just made.
    images: list = field(default_factory=list)
    files: list = field(default_factory=list)       # the same for whole files ({name, type, data}), "files" parameter
    # The part of the last picture the person highlighted (base64 PNG, white on black): "zone_base64" parameter.
    zone: str = ""
    # The person's last message, word for word: given to MCP tools with an airanis_said parameter (hidden from the
    # model), for what must come from the person and never from the model (a consent they state, an exact quote).
    said: str = ""
    # Checked before each tool call (action mode): guard(group, tool, args, annotations) returns None to go on, or the
    # text the model receives instead (the call is held for the person's confirmation).
    guard: Any = None


@dataclass
class Host:
    """What the harness lends to extensions at setup."""
    config: dict = field(default_factory=dict)   # this extension's [extensions.<group>] table
    memory: Any = None                           # airanis_harness.memory.MemoryClient
    llm: Any = None                              # airanis_harness.llm.Provider
    store: Any = None                            # airanis_harness.entities.Entities: documents of each account
    jobs: Any = None                             # airanis_harness.jobs.Jobs: work in progress shown in the apps
    loop: Any = None                             # airanis_harness.loop.ChatLoop: to run a chat in the background
    app: Any = None                              # the FastAPI application
    registry: Any = None                         # all loaded extensions, for explicit, in-process event hooks


class Extension:
    group: str = ""                              # tool group id, unique
    label: str = ""                              # short name shown to people
    description: str = ""                        # one line: what the group is for
    hint: str = ""                               # added to the system prompt when the group is active
    category: str = ""                           # where the apps file it: general, info, media, organisation,
                                                 # communication, or any word of yours (shown as it is)
    profiles: frozenset = frozenset({"user"}) # profiles allowed to use the group
    anonymous: bool = False                      # usable without a valid token
    refusal: str = ""                            # answer when the caller may not use the group
    request_re: Optional[re.Pattern] = None      # a last message matching it activates the group by itself
    autoload_profiles: Optional[frozenset] = None  # profiles request_re applies to (None: every allowed profile)
    router: Any = None                           # fastapi.APIRouter, mounted by the harness

    def __init__(self, **overrides: Any):
        """Attributes can also be given here, to build an extension without subclassing:
        Extension(group="g", label="G", tools=[...schemas...], call=async_fn(tool, args, ctx))."""
        call = overrides.pop("call", None)
        tools = overrides.pop("tools", None)
        for key, value in overrides.items():
            if not hasattr(type(self), key) and key not in ("setup", "background"):
                raise TypeError(f"unknown extension attribute {key!r}")
            setattr(self, key, value)
        if isinstance(self.profiles, (set, list, tuple)):
            self.profiles = frozenset(self.profiles)
        if isinstance(self.autoload_profiles, (set, list, tuple)):
            self.autoload_profiles = frozenset(self.autoload_profiles)
        self._handlers = marked_tools(self)
        self.tools: list[dict] = tools if tools is not None else [schema for _, schema in self._handlers.values()]
        self._call = call
        if not self.group:
            raise ValueError(f"{type(self).__name__}: group is required")
        self.label = self.label or self.group

    # Hooks a subclass may override ----------------------------------------------------------------------------

    def setup(self, host: Host) -> None | Awaitable[None]:
        """Called once at startup, before any request."""

    def background(self) -> list[Callable[[], Awaitable[None]]]:
        """Coroutine functions started as tasks after setup (long-running loops)."""
        return []

    def wanted(self, ctx: Context) -> bool:
        """Offered by itself for this request, whatever was said (the work document in a project's conversation)."""
        return False

    def mention_words(self) -> list[str]:
        """Words a message may use to name things of this extension, "#word:name" (mentions.py)."""
        return []

    async def mention_items(self, word: str, ctx: Context) -> dict:
        """{items: [{text, title, detail…}], help}: what "#<word>:" may mean, for this person."""
        return {"items": []}

    def hint_for(self, ctx: Context) -> str:
        """Added to the system prompt when the group is active: [groups.<group>] hint of the texts, else hint."""
        return group_text(self.group, "hint", self.hint)

    def allowed(self, ctx: Context) -> bool:
        return (self.anonymous or not ctx.anonymous) and profile_allowed(ctx.profile, self.profiles)

    async def call(self, tool_name: str, args: dict, ctx: Context) -> str:
        if self._call is not None:
            return str(await self._call(tool_name, args, ctx))
        handler = self._handlers.get(tool_name)
        if handler is None:
            return T("tool.unknown", name=repr(f"{self.group}.{tool_name}"))
        result = await invoke(handler[0], args, ctx=ctx)
        return result if isinstance(result, str) else str(result)


class Registry:
    def __init__(self) -> None:
        self.items: dict[str, Extension] = {}
        self._tasks: list = []

    def __contains__(self, group: str) -> bool:
        return group in self.items

    def __getitem__(self, group: str) -> Extension:
        return self.items[group]

    def __iter__(self):
        return iter(self.items.values())

    def register(self, ext: Extension) -> None:
        if ext.group in self.items:
            raise ValueError(f"extension group {ext.group!r} registered twice")
        self.items[ext.group] = ext

    def load(self, names: list[str], paths: list[str] = ()) -> list[str]:
        for path in reversed([p for p in paths if p]):
            if path not in sys.path:
                sys.path.insert(0, path)
        loaded = []
        for name in filter(None, (n.strip() for n in names)):
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name):
                raise ValueError(f"invalid extension module name {name!r}")
            module = importlib.import_module(name)
            found = getattr(module, "EXTENSION", None)
            if found is None and hasattr(module, "register"):
                found = module.register()
            if found is None:
                raise ValueError(f"module {name!r} has neither EXTENSION nor register()")
            for ext in found if isinstance(found, (list, tuple)) else [found]:
                self.register(ext)
                loaded.append(ext.group)
        if loaded:
            logger.info("extensions loaded: %s", ", ".join(loaded))
        return loaded

    async def start(self, host_for: Callable[[Extension], Host], app: Any = None) -> None:
        import asyncio
        for ext in self.items.values():
            result = ext.setup(host_for(ext))
            if inspect.isawaitable(result):
                await result
            if ext.router is not None and app is not None:
                app.include_router(ext.router)
        for ext in self.items.values():
            for task in ext.background():
                self._tasks.append(asyncio.create_task(task(), name=f"extension:{ext.group}"))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()

    def autoload(self, text: str, ctx: Context) -> list[str]:
        return [e.group for e in self.items.values()
                if e.allowed(ctx) and (e.autoload_profiles is None or ctx.profile in e.autoload_profiles)
                and (e.wanted(ctx) or ((pattern := request_pattern(e)) is not None and pattern.search(text or "")))]

    async def call(self, group: str, tool_name: str, args: dict, ctx: Context) -> str:
        ext = self.items[group]
        if not ext.allowed(ctx):
            return (group_text(group, "refusal", ext.refusal)
                    or T("tool.group_not_allowed", label=group_text(group, "label", ext.label)))
        return await ext.call(tool_name, args, ctx)
