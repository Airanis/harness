"""HTTP API of the harness.

    GET  /health                 liveness
    GET  /models                 models clients may ask for
    GET  /tools                  tool groups the caller may use, with their tools
    POST /tool_call              run one tool directly, without the model
    POST /ask                    one question whose answer is a widget (a block of a mini-app, ask.py)
    POST /chat                   chat with tools and memory (NDJSON stream, see loop.py)
    POST /v1/chat/completions    OpenAI-compatible passthrough to the model, for other apps
    GET  /v1/models              OpenAI-compatible model list

Identity: a caller presenting `Authorization: Bearer <token>` may say who it acts for with the headers
X-Airanis-User and X-Airanis-Profile (a gateway in front of the harness usually sets them after logging the person
in). Without a valid token the caller is anonymous and only reaches groups marked anonymous. A token is
required: without one, the harness refuses to start.

Nothing is logged about the content of conversations.
"""
from __future__ import annotations

import dataclasses
import hmac
import json
import time
import logging
import os
from urllib.parse import unquote
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from .turns import Turns
from .priority import Priority
from . import config as config_mod
from . import llm as llm_mod
from .anonymize import Anonymizer, Blocked, load_names
from .extensions import Context, Host, Registry
from .loop import ChatLoop, ChatRequest, Places
from .memory import MemoryClient, MemoryTools
from .entities import HttpEntities
from .jobs import Jobs
from . import help as help_mod
from . import compress as compress_mod
from . import research as research_mod
from . import routing as routing_mod
from . import personas as personas_mod
from . import commands as commands_mod
from . import collections as collections_mod, creations as creations_mod, mentions as mentions_mod
from . import widgets
from . import ask as ask_mod
from . import interpret as interpret_mod
from . import voice as voice_mod
from . import usage as usage_mod
from . import extract as extract_mod
from . import mcp_data as mcp_data_mod
from . import connections as connections_mod
from . import settings as settings_mod
from .tools import McpGroup, ToolBox
from .texts import T

logger = logging.getLogger("airanis.harness")
TOKEN_ONLY = ("/tool_call", "/v1/")


class ToolCall(BaseModel):
    group: str
    tool: str
    arguments: dict = {}
    # Files chosen on the device for this call (a mini-app's action): {name, type, data (base64)}; the tools get them in
    # their hidden "files" parameter (pictures also in "images_base64"), like files sent in a chat.
    files: list[dict] = []
    source: str = ""        # the mini-app that calls ("miniapp:<id>"), for the usage log


def last_said(messages: list[dict]) -> str:
    """Text of the person's last message (its text parts when it has several)."""
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(str(p.get("text") or "") for p in c if isinstance(p, dict) and p.get("type") == "text")
            return str(c or "")[:4000]
    return ""


def make_anonymizer(cfg: config_mod.Config, local: llm_mod.Provider) -> Anonymizer:
    """[anonymize]: rules, names and the local model that reads the text in clear before anything leaves."""
    a = cfg.anonymize
    if not local.local:
        raise ValueError("the anonymizer needs a local main model: it reads the text in clear")
    return Anonymizer(local if a.get("model", True) is not False else None, a.get("model") or "",
                      load_names(a.get("names", "")), passes=int(a.get("passes", 2)),
                      fail_closed=bool(a.get("fail_closed", True)))


def make_cloud(cfg: config_mod.Config, local: llm_mod.Provider):
    """[cloud] + [anonymize]: the third-party provider behind the anonymizer, which uses the local model."""
    c = cfg.cloud
    remote = llm_mod.make(c.get("provider", "openai"), c["url"], c["model"],
                          {**dict(c.get("options", {})), "key_env": c.get("key_env", "AIRANIS_CLOUD_KEY")},
                          list(c.get("models", [])))
    anonymizer = make_anonymizer(cfg, local)
    return llm_mod.AnonymizedProvider(remote, anonymizer, cfg.anonymize.get("images", "drop")), anonymizer


def create_app(cfg: config_mod.Config | None = None, llm: llm_mod.Provider | None = None,
               registry: Registry | None = None) -> FastAPI:
    cfg = cfg or config_mod.load()
    if not cfg.token.strip():
        raise config_mod.MissingToken("no token: set AIRANIS_TOKEN (or the variable named by [server] token_env) to a long "
                                      "random value, shared with the gateway, e.g. openssl rand -hex 32")
    T.configure(cfg.lang, cfg.texts_dirs)
    llm = llm or llm_mod.make(cfg.llm_provider, cfg.llm_url, cfg.llm_model, cfg.llm_options, cfg.llm_models)
    memory = MemoryClient(cfg.memory_url, cfg.memory_results, cfg.memory_token) if cfg.memory_url else None
    if memory and not cfg.memory_token:
        logger.warning("[memory] has no token: set AIRANIS_MEMORY_TOKEN (or the variable named by token_env), which the "
                       "memory service requires")
    store = HttpEntities(cfg.store_url, cfg.store_token, cfg.store_user_header) if cfg.store_url else None
    registry = registry or Registry()
    if memory and "memory" not in registry:
        registry.register(MemoryTools(memory))
    registry.load(cfg.extensions, cfg.extensions_path)
    mcp = {name: McpGroup(g, os.environ.get(g.token_env, "") if g.token_env else "") for name, g in cfg.mcp.items()}
    jobs = Jobs(cfg.jobs.get("file", "data/jobs.json"), float(cfg.jobs.get("keep_hours", 24)),
                float(cfg.jobs.get("follow_seconds", 15)), float(cfg.jobs.get("follow_hours", 8)),
                int(cfg.jobs.get("per_user", 100)), cfg.jobs.get("results_pattern") or None)
    toolbox = ToolBox(mcp, registry, cfg.tool_timeout, jobs)
    connections = connections_mod.Connections(cfg.connections, toolbox.mcp) if cfg.connections.get("enabled") else None

    async def job_files(job: dict, result: str) -> str:
        """A long job's files: the person's creations (linked to the conversation that started it)."""
        ctx = Context(user_id=job.get("user", ""), anonymous=not job.get("user"), conversation=job.get("conversation", ""))
        text, made = await creations_mod.extract(result, store, ctx, job.get("group", ""), (job.get("meta") or {}).get("recipe"))
        if made:
            job["creations"] = [{"id": d.get("id"), "title": d.get("title"), "type": d.get("type")} for d in made]
        return text
    jobs.on_result = job_files
    data_servers = {name for name, g in cfg.mcp.items() if g.data}
    if data_servers:
        toolbox.grants = mcp_data_mod.Grants(cfg.mcp_data.get("key_file", "data/mcp-grant.key"),
                                             cfg.mcp_data.get("url", f"http://127.0.0.1:{cfg.port}"))
    personas = personas_mod.Personas(cfg.assistant.get("file", "data/assistant.json"))
    loop = ChatLoop(llm, toolbox, memory, cfg.system_prompt, cfg.max_rounds, personas=personas)
    loop.store = store
    if cfg.location.get("reverse_url"):
        loop.places = Places(cfg.location["reverse_url"], float(cfg.location.get("timeout", 2.0)),
                             str(cfg.location.get("language", "")))
    anonymizer = None
    if cfg.cloud.get("enabled"):
        loop.cloud, anonymizer = make_cloud(cfg, llm)
    # The apps may give their own third-party API (an address and a key pasted in their settings), unless
    # [cloud] from_apps = false; the anonymizer stays here, on the local model.
    if cfg.cloud.get("from_apps", True) and llm.local:
        anonymizer = anonymizer or make_anonymizer(cfg, llm)
        loop.anonymizer = anonymizer
        loop.anonymize_images = cfg.anonymize.get("images", "drop")
    loop.cloud_profiles = set(cfg.cloud.get("profiles", ["admin", "user"])) - {"child"}
    if "capture_tools" in cfg.assistant:         # [assistant] capture_tools: tool groups of the quick capture
        loop.capture_tools = [str(g) for g in cfg.assistant["capture_tools"]]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not llm.local:
            logger.warning("model provider %s is not local: conversations leave this machine", llm.name)
        if loop.cloud is not None:
            logger.warning("third-party model %s at %s: requests that ask for it leave this machine, anonymized",
                           loop.cloud.model, loop.cloud.url)
        await registry.start(lambda ext: Host(config=cfg.extension_settings.get(ext.group, {}), memory=memory,
                                              llm=llm, app=app, store=store, jobs=jobs, loop=loop, registry=registry), app)
        jobs.resume()
        yield
        jobs.save()
        if connections is not None:
            connections.close()
        if settings is not None:
            settings.stop()
        await registry.stop()

    app = FastAPI(title="Airanis Harness", lifespan=lifespan)
    app.state.jobs = jobs
    app.include_router(voice_mod.router(cfg.voice))
    app.include_router(interpret_mod.router(llm, (cfg.voice or {}).get("interpret_model", "")))
    helper = help_mod.Help(toolbox, llm, cfg.help.get("file", "data/help.json"), cfg.help.get("model", ""))
    app.include_router(help_mod.router(helper))
    budget = cfg.compress_at if cfg.compress_at >= 0 else int(0.6 * int((cfg.llm_options or {}).get("num_ctx", 16384)))
    loop.compressor = compress_mod.Compressor(llm, budget, cfg.keep_recent) if budget > 0 else None
    turns = Turns()
    loop.consider = cfg.memory_consider
    loop.priority = Priority(cfg.calm_seconds, tuple(cfg.background))
    loop.research = research_mod.Research(llm, toolbox, cfg.research)
    loop.commands = commands_mod.Commands(toolbox, cfg.commands)
    if cfg.usage.get("enabled", True):
        loop.usage = usage_mod.Usage(cfg.usage.get("file", "data/usage.db"), int(cfg.usage.get("keep_days", 400)),
                                     prices={**dict(cfg.usage.get("prices", {})), "limits": dict(cfg.usage.get("limits", {}))})
        toolbox.usage = loop.usage
    loop.router = routing_mod.Router(toolbox, helper, cfg.routing, cfg.llm_url) if cfg.routing.get("enabled") else None
    app.include_router(personas_mod.router(personas, store))
    app.include_router(creations_mod.router(store, toolbox))
    app.include_router(collections_mod.router(toolbox, store))
    app.include_router(mentions_mod.router(toolbox))
    app.include_router(ask_mod.router(loop))
    app.include_router(extract_mod.router())
    if toolbox.grants is not None:
        app.include_router(mcp_data_mod.router(toolbox.grants, store, cfg.memory_url, data_servers, cfg.memory_token))
    if connections is not None:
        app.include_router(connections_mod.router(connections))
    settings = None
    if cfg.settings.get("enabled", True):
        def on_context(tokens: int) -> None:
            if cfg.compress_at < 0 and loop.compressor is not None:
                loop.compressor.limit = int(0.6 * tokens)
        settings = settings_mod.Settings(cfg.settings, llm, toolbox, on_context)
        app.include_router(settings_mod.router(settings))
    app.state.connections, app.state.settings = connections, settings
    app.state.cfg, app.state.llm, app.state.toolbox, app.state.loop = cfg, llm, toolbox, loop

    @app.middleware("http")
    async def identity(request: Request, call_next):
        auth = request.headers.get("authorization", "")
        valid = hmac.compare_digest(auth.encode(), f"Bearer {cfg.token}".encode())
        if not valid and request.url.path.startswith(TOKEN_ONLY):
            return JSONResponse({"detail": "token required"}, status_code=401)
        user = request.headers.get("x-airanis-user", "") if valid else ""
        request.state.ctx = Context(
            user_id=user, anonymous=not valid,
            name=" ".join(unquote(request.headers.get("x-airanis-user-name", "") if valid else "").split())[:120],
            profile=(request.headers.get("x-airanis-profile", "") if valid else "") or "user",
            provenance=request.headers.get("x-airanis-provenance", ""),
            groups=tuple(g for g in (unquote(x.strip()) for x in (request.headers.get("x-airanis-groups", "")
                                                                    if valid else "").split(",")) if g)[:50])
        if request.state.ctx.profile == "child" and not llm.local and request.url.path != "/health":
            # Every answer, tool or mini-app may call the model: with a third-party one, nothing is open to a child.
            return JSONResponse({"detail": T("anonymize.child")}, status_code=403)
        if request.state.ctx.groups:
            personas.note_groups(request.state.ctx.groups)
        return await call_next(request)

    @app.get("/health")
    async def health():
        return {"ok": True, "version": os.environ.get("AIRANIS_VERSION", ""), "model": llm.model, "provider": llm.name, "local": llm.local,
                "cloud": {"model": loop.cloud.model, "anonymized": True} if loop.cloud is not None else None,
                "cloud_from_apps": loop.anonymizer is not None,
                "tool_groups": len(toolbox.mcp) + len(toolbox.extensions.items)}

    @app.post("/anonymize/preview")
    async def anonymize_preview(body: dict, request: Request):
        """What a text would look like once anonymized (never the originals: the caller has them)."""
        if anonymizer is None:
            raise HTTPException(404, T("anonymize.unavailable"))
        if request.state.ctx.anonymous:
            raise HTTPException(401, "token required")
        try:
            masked, table = await anonymizer.text(str(body.get("text") or "")[:20000])
        except Blocked as exc:
            raise HTTPException(503, T("anonymize.blocked", reason=str(exc)))
        return {"text": masked, "found": table.summary()}

    @app.get("/models")
    async def models():
        return {"default": llm.model, "models": await llm.models()}

    @app.get("/tools")
    async def tools(request: Request):
        out = {}
        for group in toolbox.groups(request.state.ctx):
            label, description = toolbox.describe(group)
            try:
                listed = [{"name": t["name"], "description": t["description"]} for t in await toolbox.tools(group)]
            except Exception as exc:
                listed = {"error": type(exc).__name__}
            out[group] = {"label": label, "description": description, "category": toolbox.category(group), "tools": listed}
        return out

    @app.get("/commands")
    async def list_commands(request: Request):
        """The tools the caller may run with "/" (commands.py)."""
        return {"items": await loop.commands.list(request.state.ctx)}

    @app.post("/tool_call")
    async def tool_call(body: ToolCall, request: Request):
        ctx = request.state.ctx
        if body.source.startswith("miniapp"):
            ctx = dataclasses.replace(ctx, provenance=body.source[:80])
        if body.files:
            sent = [{"name": str(f.get("name") or "file")[:180], "type": str(f.get("type") or ""), "data": str(f.get("data") or "")}
                    for f in body.files[:5] if isinstance(f, dict) and f.get("data")]
            ctx = dataclasses.replace(ctx, files=sent, images=[f["data"] for f in sent if f["type"].startswith("image/")])
        allowed = set(toolbox.groups(ctx))
        if body.group not in allowed:
            raise HTTPException(403 if body.group in toolbox.mcp or body.group in toolbox.extensions else 404,
                                f"tool group {body.group!r} not available")
        text, shown = await ask_mod.call_tool(toolbox, store, ctx, body.group, body.tool, body.arguments)
        return {"text": text, "widgets": shown}

    def signed_in(request: Request) -> str:
        ctx = request.state.ctx
        if ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        return ctx.user_id

    @app.get("/jobs")
    async def list_jobs(request: Request):
        """Work in progress of the caller: tool calls and long jobs, running first."""
        return {"items": jobs.of(signed_in(request))}

    @app.delete("/jobs")
    async def clear_jobs(request: Request, id: str = ""):
        """Forgets a finished job (?id=…), or all of them."""
        return {"cleared": jobs.clear(signed_in(request), id)}

    @app.post("/chat")
    async def chat(req: ChatRequest, request: Request):
        base = request.state.ctx
        ctx = Context(user_id=base.user_id, profile=base.profile, anonymous=base.anonymous, groups=base.groups,
                      provenance=req.provenance or base.provenance, memories=[] if base.anonymous else req.memories,
                      shared=[] if base.anonymous else req.shared[:10],
                      conversation=req.conversation[:80], project=req.project[:80], images=[] if req.live else list(req.images),
                      files=[f for f in req.files if isinstance(f, dict) and f.get("data")], said=last_said(req.messages),
                      zone="" if req.live or not req.images else str(req.zone.get("mask") or ""))

        async def stream():
            try:
                async for event in loop.run(req, ctx):
                    yield json.dumps(event, ensure_ascii=False) + "\n"
            except Exception:
                logger.exception("chat failed")
                yield json.dumps({"done": True, "error": "internal error, see the harness logs"}) + "\n"

        async def kept():
            # A turn id: the answer runs on its own and is kept (turns.py); the stream only follows it.
            queue = turns.start(req.turn[:80], ctx.user_id, loop.run(req, ctx))
            while (event := await queue.get()) is not None:
                yield json.dumps(event, ensure_ascii=False) + "\n"
        use_turn = bool(req.turn.strip()) and not ctx.anonymous and bool(ctx.user_id)
        return StreamingResponse(kept() if use_turn else stream(), media_type="application/x-ndjson")

    @app.get("/usage")
    async def usage(request: Request, days: int = 30, everyone: bool = False):
        """The caller's usage (answers, tokens, time, tools, mini-apps); everyone=true: all users, for admins only."""
        user = signed_in(request)
        if loop.usage is None:
            raise HTTPException(404, "usage log disabled")
        if everyone and request.state.ctx.profile != "admin":
            raise HTTPException(403, "admins only")
        groups = toolbox.groups(request.state.ctx) if not everyone else [g for g in toolbox.mcp if toolbox.trusted(g)] + list(toolbox.extensions.items)
        return loop.usage.summary(None if everyone else user, days, groups)

    @app.get("/activity")
    async def activity():
        """Whether conversations are being answered: servers with background work of their own (a reading server
        preparing notes) wait for quiet moments, as the scheduler does."""
        return {"active": loop.priority.active,
                "idle_seconds": round(time.monotonic() - loop.priority.last) if loop.priority.last else None}

    @app.get("/chat/turns/{turn}")
    async def chat_turn(turn: str, request: Request):
        """An answer started with a turn id, as far as it went (done: finished)."""
        found = turns.get(turn, signed_in(request))
        if found is None:
            raise HTTPException(404, "unknown turn")
        return found

    @app.post("/v1/chat/completions")
    async def openai_chat(request: Request):
        payload = await request.json()
        payload["model"] = llm.pick(payload.get("model"))
        if payload.get("stream"):
            return StreamingResponse(llm.openai_stream(payload), media_type="text/event-stream")
        resp = await llm.openai_chat(payload)
        return Response(content=resp.content, status_code=resp.status_code, media_type="application/json")

    @app.get("/v1/models")
    async def openai_models():
        return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "airanis"}
                                           for m in await llm.models()]}

    return app
