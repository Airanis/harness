"""Collections of pictures kept by a tool server, shown by the apps as one more tab of the library.

An MCP server of the installation that keeps named sets of pictures with a caption each (the datasets of a trainer, the
albums of a frame…) says so in harness.toml: [mcp.<name>] collections = "Albums", the name of the tab. The apps then offer
to put any picture in one of them, and draw the server's own buttons (actions) and its work in progress (jobs): what they
are for is the server's business, nothing of it is written here nor in the apps.

Collections the server fills itself (a catalogue…) say so with collections_fixed = true: the apps
then offer to add, caption or take out nothing, open the collection the server names (open) at once with the others one
touch away, and a touch on a picture opens its page (about). Of the tools below they need list, show, file and about.

    GET  /collections                                       {items: [{group, label, fixed, mention}]} those the caller may use
    GET  /collections/{group}                               collection_list
    GET  /collections/{group}/mentions                      collection_mentions
    GET  /collections/{group}/show?name=                    collection_show
    GET  /collections/{group}/file?name=&id=[&small=1]      collection_file, as the picture itself
    GET  /collections/{group}/about?name=&id=               collection_about
    POST /collections/{group}/add        file, name, create collection_add
    POST /collections/{group}/caption    {name, id, text}   collection_caption
    POST /collections/{group}/describe   {name, id}         collection_describe: a caption proposed, not kept
    POST /collections/{group}/remove     {name, ids}        collection_remove
    POST /collections/{group}/action     {name, action, values}   collection_action
    POST /collections/{group}/stop       {name, job}        collection_stop

The server has these tools; each answers a JSON object, {"error": "…"} when it cannot (the person reads it):

    collection_list()                        {ready, message, items: [{name, count}], unlock, open}; ready false: closed, message says why
                                             unlock {path, label}, when a passphrase opens it: the apps ask for it (label) and
                                             POST {"secret"} to that path of the gateway, one of its other routes: a
                                             passphrase never comes through here. 403: wrong; 2xx: open, they look again
                                             open: the name of the one shown first (fixed ones)
    collection_show(name)                    {items: [{id, caption, section}], actions: [action], jobs: [job], message}
                                             section, of a fixed one, if any: the title it is folded under, with how many there
                                             are; titles come in the order of the items, all folded at first
                                             message: said instead of "no picture" when there is none
    collection_mentions()                    {items: [{text, text_more, title, detail, words, first}]}: what "#<mention>:" and two letters
                                             may mean while a message is typed (mentions.py: image and help too), when collections_mention names the server's word;
                                             the one chosen is written "#<mention>:<text>" (text_more, if any, when the message
                                             has one already); words: also searched, not shown; first: before the others (a favourite). No space in text
    collection_about(name, id)               {title, text (Markdown), link, link_label, items: [{id, caption, text, text_label, note, redo}],
                                              items_label, actions: [action], made}
                                             made {label, empty, args, names}: the harness puts there, as items, the caller's own
                                             creations (pictures, videos) a tool made with this thing, the newest first: those whose
                                             recipe has one of the names in one of the tool's parameters args, or, when these are
                                             empty, whose request wrote it ("#word:name", or "<arg> name"). The apps show them under
                                             label, last on the page; empty: said when there is none
                                             items: its pictures, by collection_file too, under the title items_label if any; text, if
                                             any: what goes with one (what made it…), read and copied from the picture full
                                             screen, under text_label; note: said after it, not copied; redo: what to write in a new chat to have one like it;
                                             link: https only; actions: buttons at the top of the page, whose id says on
                                             which picture they act (delete:lamp)
    collection_file(name, id, small)         {type, data (base64)}
    collection_add(name, create, files)      {name, count, message}; name: the one kept (it may be tidied up)
    collection_caption(name, id, text)       {}
    collection_describe(name, id)            {text}
    collection_remove(name, ids)             {}
    collection_action(name, action, values)  {message, name}; name, only when it changed: the collection to show now (renamed,
                                             copied), "" when it is no more, or when the picture of the page is no more
    collection_stop(name, job)               {message}

    action: {id, label, hint, button, icon, danger: shown in red, fields: [{id, label, type: text | number | bool | choice, value, hint, options: [{id, label}]}]}
            the apps ask first, with the hint, when there is a hint, a field or a danger; else a touch runs it at once
            icon, on a page only: pin, delete, copy, download, share, lock or refresh; else three dots
    job:    {id, label, state: running | done | failed | stopped, detail, progress (0 to 100, or null), stop: may be stopped};
            the apps look again every few seconds while one is running, and show the collection anew when it is over

They are not offered to the model, nor listed among the tools: only these routes call them.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel

logger = logging.getLogger("airanis.collections")
PREFIX = "collection_"
MAX_BYTES = 25 * 1024 * 1024
PICTURES = ("image/jpeg", "image/png", "image/webp", "image/gif")     # never a page the browser would open as ours


class Caption(BaseModel):
    name: str
    id: str
    text: str = ""


class Remove(BaseModel):
    name: str
    ids: list[str]


class Action(BaseModel):
    name: str
    action: str
    values: dict = {}


class Stop(BaseModel):
    name: str
    job: str


MADE_MAX = 60


def made_with(docs: list[dict], args: list[str], names: list[str]) -> list[dict]:
    """The creations of [docs] made with one of [names], the newest first (see "made" in the module's docstring)."""
    args, names = [str(a) for a in args if a], [str(n) for n in names if n]
    if not args or not names:
        return []
    name = rf"(?<![\w.-])(?:{'|'.join(map(re.escape, names))})(?:\.safetensors)?(?![\w-]|\.\w)"
    given = re.compile(name, re.IGNORECASE)
    written = re.compile(rf"(?:#\w+:|\b(?:{'|'.join(map(re.escape, args))})s?\s+){name}", re.IGNORECASE)

    def one(doc: dict) -> bool:
        recipe = doc.get("recipe")
        if not isinstance(recipe, dict) or not str(doc.get("type") or "").startswith(("image/", "video/")):
            return False
        a = recipe.get("args") if isinstance(recipe.get("args"), dict) else {}
        values = [json.dumps(a[k], ensure_ascii=False) if not isinstance(a[k], str) else a[k] for k in args if a.get(k)]
        # A picture of a series: its parameters are exact, what was said is about all of them.
        return bool(given.search(" ; ".join(values))) if values or doc.get("series") else bool(written.search(str(recipe.get("said") or "")))
    return sorted(filter(one, docs), key=lambda d: -(d.get("createdAt") or 0))[:MADE_MAX]


def router(toolbox, store=None) -> APIRouter:
    r = APIRouter(prefix="/collections")

    def mine(request: Request) -> dict:
        ctx = request.state.ctx
        if ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        return {g: s for g, s in toolbox.mcp.items() if getattr(s.cfg, "collections", "") and s.trusted and s.allowed(ctx)}

    async def call(request: Request, group: str, tool: str, **args) -> dict:
        server = mine(request).get(group)
        if server is None:
            raise HTTPException(404, f"no collections in {group!r}")
        if server.cfg.collections_fixed and tool in ("add", "caption", "describe", "remove"):
            raise HTTPException(405, "these collections are only looked at")
        from .tools import Failed                         # here: tools leaves these tools out by our PREFIX
        try:
            text = await asyncio.wait_for(server.call(PREFIX + tool, args), toolbox.timeout)
            answer = None if isinstance(text, Failed) else json.loads(text)
        except asyncio.TimeoutError:
            raise HTTPException(504, "the server took too long")
        except Exception as exc:  # noqa: BLE001  down, or not JSON
            logger.warning("%s.%s failed: %s", group, tool, type(exc).__name__)
            answer = None
        if not isinstance(answer, dict):
            raise HTTPException(502, "the server did not answer")
        if answer.get("error"):
            raise HTTPException(400, str(answer["error"])[:500])
        return answer

    @r.get("")
    async def groups(request: Request) -> dict:
        from .texts import group_text
        return {"items": [{"group": g, "label": group_text(g, "collections", s.cfg.collections), "fixed": s.cfg.collections_fixed,
                           **({"mention": s.cfg.collections_mention} if s.cfg.collections_mention else {})} for g, s in mine(request).items()]}

    @r.get("/{group}")
    async def names(group: str, request: Request) -> dict:
        return await call(request, group, "list")

    @r.get("/{group}/mentions")
    async def mentions(group: str, request: Request) -> dict:
        return await call(request, group, "mentions")

    @r.get("/{group}/show")
    async def show(group: str, name: str, request: Request) -> dict:
        return await call(request, group, "show", name=name)

    @r.get("/{group}/file")
    async def file(group: str, name: str, id: str, request: Request, small: bool = False) -> Response:
        d = await call(request, group, "file", name=name, id=id, small=small)
        kind = str(d.get("type") or "")
        if kind not in PICTURES:
            raise HTTPException(502, "not a picture")
        return Response(base64.b64decode(d.get("data") or ""), media_type=kind,
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @r.get("/{group}/about")
    async def about(group: str, name: str, id: str, request: Request) -> dict:
        page = await call(request, group, "about", name=name, id=id)
        made = page.pop("made", None)
        if isinstance(made, dict) and store is not None:
            try:
                docs = await store.list("creation", request.state.ctx.user_id)
                found = made_with(docs, made.get("args") or [], made.get("names") or [])
                page["made"] = {"label": str(made.get("label") or ""), "empty": str(made.get("empty") or ""), "items": found}
            except Exception as exc:  # noqa: BLE001  the page matters more than this part of it
                logger.warning("creations not read for %s: %s", group, type(exc).__name__)
        return page

    @r.post("/{group}/add")
    async def add(group: str, request: Request, file: UploadFile = File(...), name: str = Form(...), create: bool = Form(False)) -> dict:
        data = await file.read()
        if len(data) > MAX_BYTES:
            raise HTTPException(413, "file too large")
        sent = {"name": (file.filename or "picture")[:180], "type": file.content_type or "", "data": base64.b64encode(data).decode()}
        return await call(request, group, "add", name=name, create=create, files=[sent])

    @r.post("/{group}/caption")
    async def caption(group: str, body: Caption, request: Request) -> dict:
        return await call(request, group, "caption", name=body.name, id=body.id, text=body.text)

    @r.post("/{group}/describe")
    async def describe(group: str, body: Caption, request: Request) -> dict:
        return await call(request, group, "describe", name=body.name, id=body.id)

    @r.post("/{group}/remove")
    async def remove(group: str, body: Remove, request: Request) -> dict:
        return await call(request, group, "remove", name=body.name, ids=body.ids)

    @r.post("/{group}/action")
    async def action(group: str, body: Action, request: Request) -> dict:
        return await call(request, group, "action", name=body.name, action=body.action, values=body.values)

    @r.post("/{group}/stop")
    async def stop(group: str, body: Stop, request: Request) -> dict:
        return await call(request, group, "stop", name=body.name, job=body.job)

    return r
