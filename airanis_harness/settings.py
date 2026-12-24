"""What an administrator sets from the apps, without touching harness.toml: the models, who may use each tool group, and
MCP servers for everyone.

    GET    /admin/models               the default model, those offered, those installed, a download in progress
    PUT    /admin/models               {"default", "offered": [...], "context"}
    DELETE /admin/models               back to harness.toml
    POST   /admin/models/pull          {"name"}: downloads a model (Ollama only)
    DELETE /admin/models/pull          stops the download
    GET    /admin/tools                every group of the installation, with the profiles that may use it
    PUT    /admin/tools/{group}        {"profiles": ["admin", "user", "child"]}; empty: nobody
    DELETE /admin/tools/{group}        back to harness.toml; a server added here is removed
    POST   /admin/tools                {"url", "label", "token", "profiles"}: adds an MCP server for everyone

For signed-in callers of the admin profile only. harness.toml stays the base: only what was changed is written, in `file`
([settings], default data/settings.json, mode 0600: it holds the tokens of the servers added), and it wins over
harness.toml and the environment. It applies at once, without a restart.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .config import McpGroupConfig
from .extensions import Context
from .llm import ProviderError
from .texts import T
from .tools import McpGroup

logger = logging.getLogger("airanis.settings")
PROFILES = ("admin", "user", "child")
MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}$")
PROBE_SECONDS = 6


class ModelChoice(BaseModel):
    default: str
    offered: list[str] = Field(default_factory=list, max_length=100)
    context: int | None = Field(default=None, ge=2048, le=1_048_576)


class ModelName(BaseModel):
    name: str


class GroupChoice(BaseModel):
    profiles: list[str]


class NewServer(BaseModel):
    url: str
    label: str = ""
    token: str = ""
    profiles: list[str] = ["user"]


def full(name: str) -> str:
    """Ollama's name of a model: "gemma3" is "gemma3:latest"."""
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


class Settings:
    def __init__(self, cfg: dict, llm, toolbox, on_context=None):
        """on_context(tokens): called when the context length changes (the compression of long conversations)."""
        self.file = Path(cfg.get("file", "data/settings.json"))
        self.llm, self.toolbox, self.on_context = llm, toolbox, on_context
        self.data: dict = {"models": {}, "tools": {}, "servers": {}}
        self.pulling: dict | None = None
        self.task: asyncio.Task | None = None
        self.base_models = {"default": llm.model, "offered": sorted(llm.allowed_models), "context": llm.options.get("num_ctx")}
        self.base_tools: dict[str, list[str]] = {}
        if self.file.is_file():         # unreadable: the harness does not start, rather than open what was closed
            self.data.update(json.loads(self.file.read_text()))
        self._models()
        for ident, server in list(self.data["servers"].items()):
            if ident in toolbox.mcp or ident in toolbox.extensions:
                logger.warning("the server %s added from the apps has the name of a group of harness.toml: left out", ident)
            else:
                self._serve(ident, server)
        for group, profiles in self.data["tools"].items():
            if self.known(group):
                self._allow(group, profiles)

    def save(self) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.file)

    # Models -----------------------------------------------------------------------------------------------------------

    def _models(self) -> None:
        """Puts the choices in the provider every part of the harness shares."""
        now = {**self.base_models, **self.data["models"]}
        self.llm.model = now["default"]
        self.llm.allowed_models = {now["default"], *now["offered"]}
        if now["context"] != self.llm.options.get("num_ctx"):
            if now["context"]:
                self.llm.options["num_ctx"] = now["context"]
            else:
                self.llm.options.pop("num_ctx")
            if self.on_context:
                self.on_context(now["context"] or 16384)

    async def models(self) -> dict:
        return {"provider": self.llm.name, "local": self.llm.local, "default": self.llm.model,
                "offered": sorted(self.llm.allowed_models),
                "context": self.llm.options.get("num_ctx") if self.llm.name == "ollama" else None,
                "installed": await self.llm.installed(), "changed": bool(self.data["models"]),
                "can_pull": self.llm.name == "ollama", "pull": self.pulling}

    async def set_models(self, body: ModelChoice) -> None:
        names = {body.default, *body.offered}
        for name in names:
            self.check(name)
        installed = {full(m["name"]) for m in await self.llm.installed()} if self.llm.name == "ollama" else set()
        missing = sorted(n for n in names - self.llm.allowed_models if full(n) not in installed) if installed else []
        if missing:
            raise HTTPException(400, T("settings.not_installed", name=missing[0]))
        self.data["models"] = {"default": body.default, "offered": sorted(names),
                               **({"context": body.context} if body.context and self.llm.name == "ollama" else {})}
        self._models()
        self.save()

    def reset_models(self) -> None:
        self.data["models"] = {}
        self._models()
        self.save()

    def check(self, name: str) -> None:
        if not MODEL.fullmatch(name):
            raise HTTPException(400, T("settings.bad_model"))
        if self.llm.name == "ollama" and name.endswith((":cloud", "-cloud")):     # Ollama would send it to its own servers
            raise HTTPException(400, T("settings.cloud_model"))

    def pull(self, name: str) -> None:
        self.check(name)
        if self.llm.name != "ollama":
            raise HTTPException(400, T("settings.no_pull"))
        if self.task and not self.task.done():
            raise HTTPException(409, T("settings.pulling", name=self.pulling["name"]))
        self.pulling = {"name": name, "state": "running", "done": 0, "total": 0, "error": ""}
        self.task = asyncio.create_task(self._pull(self.pulling))

    async def _pull(self, state: dict) -> None:
        layers: dict[str, tuple[int, int]] = {}
        try:
            async for step in self.llm.pull(state["name"]):
                if step.get("digest"):
                    layers[step["digest"]] = (step.get("completed") or 0, step.get("total") or 0)
                    state["done"], state["total"] = (sum(x[i] for x in layers.values()) for i in (0, 1))
            state["state"] = "done"
        except asyncio.CancelledError:
            state["state"] = "stopped"
            raise
        except (ProviderError, httpx.HTTPError, ValueError) as exc:
            logger.warning("download of %s failed: %s", state["name"], type(exc).__name__)
            state.update(state="failed", error=str(exc)[:300] if isinstance(exc, ProviderError) else T("settings.pull_failed"))

    def stop(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = self.pulling = None

    # Tools ------------------------------------------------------------------------------------------------------------

    def known(self, group: str) -> bool:
        """A group of the installation: not a server someone added for themselves (connections.py)."""
        return (group in self.toolbox.mcp and self.toolbox.trusted(group)) or group in self.toolbox.extensions

    def profiles(self, group: str) -> list[str]:
        owner = self.toolbox.mcp[group].cfg if group in self.toolbox.mcp else self.toolbox.extensions[group]
        return sorted(owner.profiles, key=lambda p: (PROFILES.index(p) if p in PROFILES else 9, p))

    def _allow(self, group: str, profiles: list[str]) -> None:
        self.base_tools.setdefault(group, self.profiles(group))
        if group in self.toolbox.mcp:
            self.toolbox.mcp[group].cfg.profiles = list(profiles)
        else:
            self.toolbox.extensions[group].profiles = frozenset(profiles)

    def _serve(self, ident: str, server: dict) -> McpGroup:
        cfg = McpGroupConfig(name=ident, url=server["url"], label=server["label"], profiles=list(server["profiles"]))
        self.toolbox.mcp[ident] = group = McpGroup(cfg, server.get("token", ""))
        return group

    async def tools(self) -> list[dict]:
        groups = [g for g in self.toolbox.mcp if self.known(g)] + [e.group for e in self.toolbox.extensions if e.tools]

        async def one(group: str) -> dict:
            label, description = self.toolbox.describe(group)
            try:
                count = len(await asyncio.wait_for(self.toolbox.tools(group), PROBE_SECONDS))
            except Exception:  # noqa: BLE001  a server that is down is shown as such
                count = None
            return {"id": group, "label": label, "description": description, "category": self.toolbox.category(group),
                    "functions": count, "profiles": self.profiles(group), "changed": group in self.data["tools"],
                    "added": group in self.data["servers"],
                    "url": self.toolbox.mcp[group].cfg.url if group in self.toolbox.mcp else ""}
        return await asyncio.gather(*(one(g) for g in groups))

    def allow(self, group: str, profiles: list[str]) -> None:
        if not self.known(group):
            raise HTTPException(404, "unknown tool group")
        base = self.base_tools.get(group) or self.profiles(group)
        if set(profiles) - {*PROFILES, *base}:
            raise HTTPException(400, "unknown profile")
        self._allow(group, profiles)
        if group in self.data["servers"]:
            self.data["servers"][group]["profiles"] = list(profiles)
        elif set(profiles) == set(self.base_tools[group]):
            self.data["tools"].pop(group, None)
        else:
            self.data["tools"][group] = list(profiles)
        self.save()

    def reset(self, group: str) -> None:
        if group in self.data["servers"]:
            del self.data["servers"][group]
            self.toolbox.mcp.pop(group, None)
            self.base_tools.pop(group, None)
        elif self.known(group):
            if group in self.data["tools"]:
                self._allow(group, self.base_tools[group])
                del self.data["tools"][group]
        else:
            raise HTTPException(404, "unknown tool group")
        self.save()

    async def add(self, body: NewServer) -> str:
        url = body.url.strip()
        try:
            parts = urlsplit(url)
            valid = parts.scheme in ("http", "https") and bool(parts.hostname) and not parts.username
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(400, T("settings.bad_url"))
        if set(body.profiles) - set(PROFILES):
            raise HTTPException(400, "unknown profile")
        label = " ".join(body.label.split())[:60] or parts.hostname
        slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:30] or "server"
        ident, n = slug, 2
        while ident in self.toolbox.mcp or ident in self.toolbox.extensions:
            ident, n = f"{slug}_{n}", n + 1
        server = {"url": url, "label": label, "profiles": body.profiles, "token": body.token.strip()}
        group = self._serve(ident, {**server, "profiles": []})     # nobody, until it has answered
        try:
            await asyncio.wait_for(group.tools(), 20)
        except Exception as exc:  # noqa: BLE001  nothing is kept of a server that does not answer
            self.toolbox.mcp.pop(ident, None)
            logger.warning("MCP server not added: %s", type(exc).__name__)
            raise HTTPException(400, T("connections.unreachable")) from exc
        group.cfg.profiles = list(body.profiles)
        self.data["servers"][ident] = server
        self.save()
        return ident


def router(settings: Settings) -> APIRouter:
    api = APIRouter(prefix="/admin")

    def admin(request: Request, change: str = "") -> None:
        ctx: Context = request.state.ctx
        if ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        if ctx.profile != "admin":
            raise HTTPException(403, "admins only")
        if change:
            logger.info("settings: %s by %s", change, ctx.user_id)

    @api.get("/models")
    async def models(request: Request) -> dict:
        admin(request)
        return await settings.models()

    @api.put("/models")
    async def set_models(body: ModelChoice, request: Request) -> dict:
        admin(request, f"models (default {body.default!r})")
        await settings.set_models(body)
        return await settings.models()

    @api.delete("/models")
    async def reset_models(request: Request) -> dict:
        admin(request, "models back to the file")
        settings.reset_models()
        return await settings.models()

    @api.post("/models/pull")
    async def pull(body: ModelName, request: Request) -> dict:
        admin(request, f"download of {body.name!r}")
        settings.pull(body.name.strip())
        return {"pull": settings.pulling}

    @api.delete("/models/pull")
    async def stop(request: Request) -> dict:
        admin(request, "download stopped")
        settings.stop()
        return {"pull": None}

    @api.get("/tools")
    async def tools(request: Request) -> dict:
        admin(request)
        return {"items": await settings.tools()}

    @api.post("/tools")
    async def add(body: NewServer, request: Request) -> dict:
        admin(request, "MCP server added")
        return {"id": await settings.add(body), "items": await settings.tools()}

    @api.put("/tools/{group}")
    async def allow(group: str, body: GroupChoice, request: Request) -> dict:
        admin(request, f"tools {group!r} for {body.profiles}")
        settings.allow(group, body.profiles)
        return {"ok": True}

    @api.delete("/tools/{group}")
    async def reset(group: str, request: Request) -> dict:
        admin(request, f"tools {group!r} back to the file, or removed")
        settings.reset(group)
        return {"ok": True}

    return api
