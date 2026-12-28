"""Creations: files made for a person by the assistant's tools (an image, a document, a sound…), shown in the apps'
library (Creations tab), where they can be opened, shared or put in the vault.

A tool, an MCP server or any service holding the harness token drops a file for a person:

    POST /creations   multipart: file, title?, conversation?, source?, vault?    (X-Airanis-User: the person)

With vault=true the file goes straight to the person's vault (encrypted; it works with the vault closed), under its
source: the apps show one vault tab per source, so a tool or an MCP server (a studio…) gets its own tab.

The harness keeps it in the person's attachments (Airanis Store) with a document of kind "creation":
{id, title, filename, type, size, attachment, conversationId, source, createdAt, updatedAt, recipe?}.

recipe: how a tool made it, so the apps can make it again ("Redo"): {"group", "tool", "args" (what the
model or the mini-app gave, without what the harness fills), "said" (the person's message that asked for it),
"files": true when it worked on pictures or files of the request, which are not kept}.

again: what asks for this file alone, when the tool's call made several: {"args", "said"}, given with the file and put
over those of its recipe.

series: files that differ by one setting only, made together (a picture at several strengths…): {"id": the same for all,
"name": the setting, "label": its value for this file}, given by the tool with the file. The apps show the pictures of a
series as one, with a slider under it, in the order they were made.

Discreet groups ([mcp.<name>] discreet = true): what their tools made is hidden in the apps' Creations until the person
asks to see it. GET /creations/discreet gives their names; the apps compare them with recipe.group (or source), so files
made before the setting are hidden too. It hides, it does not protect: the vault does.

References: every creation has a short code, "#<kind>-<word>-<4 first characters of its id>" (kind: img,
audio, video, doc; word: from its title), e.g. #audio-c3po-4f2a; the apps copy it (long press). A message citing codes
gets the files back (`cited`): pictures as the message's images, the others as its files, for the tools (`arranged`: which
one is to be changed, which ones only serve as a model). Only the
kind and the 4 characters count, so the word may change with the title.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
import unicodedata
import uuid
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

from .entities import StoreError
from .extensions import Context

MAX_BYTES = 200 * 1024 * 1024
CITED_MAX = 3                       # codes resolved in one message
CITED_BYTES = 40 * 1024 * 1024      # biggest file sent back to the tools
CODE_RE = re.compile(r"#(img|audio|video|doc)-(?:[a-z0-9]+-)*([0-9a-f]{4})\b", re.IGNORECASE)


def kind_of(content_type: str) -> str:
    t = (content_type or "").lower()
    return "img" if t.startswith("image/") else "audio" if t.startswith("audio/") else \
        "video" if t.startswith("video/") else "doc"


def code_of(doc: dict) -> str:
    """The short reference of a creation (see the module's docstring)."""
    title = unicodedata.normalize("NFKD", str(doc.get("title") or doc.get("filename") or "")).encode("ascii", "ignore")
    words = [w for w in re.split(r"[^a-z0-9]+", title.decode().lower()) if w]
    word = next((w for w in words if len(w) >= 3 and not w.isdigit()), words[0] if words else "file")[:12]
    return f"#{kind_of(str(doc.get('type') or ''))}-{word}-{str(doc.get('id') or '')[:4].lower()}"


async def cited(text: str, store, ctx: Context) -> tuple[list[str], list[dict], list[str], list[str]]:
    """The creations a message cites by code: (images base64, files {name, type, data}, lines "code = name",
    codes not found). Nothing for anonymous callers or without a store."""
    found = list(dict.fromkeys((m.group(1).lower(), m.group(2).lower()) for m in CODE_RE.finditer(text or "")))[:CITED_MAX]
    if not found or store is None or ctx.anonymous or not ctx.user_id or not hasattr(store, "read_attachment"):
        return [], [], [], []
    try:
        docs = await store.list("creation", ctx.user_id)
    except Exception as exc:  # noqa: BLE001  the store down must not break the chat
        logger.warning("creations: cannot list (%s)", type(exc).__name__)
        return [], [], [], []
    images, files, lines, missing = [], [], [], []
    for kind, short in found:
        doc = next((d for d in docs if str(d.get("id", "")).lower().startswith(short)
                    and kind_of(str(d.get("type") or "")) == kind and d.get("attachment")), None)
        if doc is None or int(doc.get("size") or 0) > CITED_BYTES:
            missing.append(f"#{kind}-…-{short}")
            continue
        try:
            data, media = await store.read_attachment(ctx.user_id, doc["attachment"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("creations: cannot read %s (%s)", doc.get("id"), type(exc).__name__)
            missing.append(code_of(doc))
            continue
        b64 = base64.b64encode(data).decode()
        media = doc.get("type") or media
        if kind == "img":
            images.append(b64)
        else:
            files.append({"name": doc.get("filename") or doc.get("title") or "file", "type": media, "data": b64})
        lines.append(f"{code_of(doc)} = « {doc.get('title') or doc.get('filename')} » ({media})")
    return images, files, lines, missing


# « le chapeau de #img-… », « like #img-… »: something is taken from it. « ajoute #img-… sur la table »: so is it, all of it.
_FROM = re.compile(r"(?:\b(?:de|du|des|depuis|comme|avec|selon|par|utilise[rz]?|from|of|like|with|as|by|using|use|von|vom|aus|wie|mit|nach|"
                   r"desde|del|como|con|según|por|usa|usando|da|dal|dalla|di|come|secondo)|\bd['’])"
                   r"(?:\s+(?:(?:l|d|dell|all)['’]\s*)?(?:la|le|the|in|on|sur|dans|en|celle|celui|image|photo|picture|bild|imagen|foto|immagine))*\s*[«\"(]?\s*$", re.IGNORECASE)
_INTO = re.compile(r"^\s*[»\")]?\s*(?:dans|sur|sous|à côté|derrière|devant|into|in\s+(?:the|this|my)|onto|on|under|behind|beside|auf|neben|hinter|sobre|junto|detrás|"
                   r"su|sul|sulla|nel|nella|accanto|dietro)\b", re.IGNORECASE)


def arranged(text: str, own: list[str], cited: list[str], lines: list[str], implied: bool = False) -> tuple[list[str], str]:
    """The pictures of a message that cites some, the one to change last (tools work on the latest), and its text where each
    cited one is called "image N": 1 is the one to change, 2 the one before it in the list… [own]: those that came with the
    message; [implied]: the person did not send them, they are the latest of the conversation."""
    codes = [m[2].lower() for m in map(CODE_RE.match, lines) if m and m[1].lower() == "img"]
    if not cited or len(codes) != len(cited):
        return [*own, *cited], CODE_RE.sub("", text)
    places = [m for m in CODE_RE.finditer(text) if m[1].lower() == "img" and m[2].lower() in codes]
    model = {m[2].lower() for m in places if _FROM.search(text[:m.start()]) or re.sub(r"^\s*/\S+", "", text[:m.start()]).strip() and _INTO.search(text[m.end():])}
    known = dict(zip(codes, cited))
    first = next((c for c in codes if c not in model), None)
    if first is None and not own:
        first = codes[0]
    others = [c for c in codes if c != first]
    if first is None:                               # the one of the message is changed, those cited serve as models
        ranked, at = [own[-1], *(known[c] for c in others), *own[-2::-1]], {c: n for n, c in enumerate(others, 2)}
    else:
        ranked = [known[first], *(known[c] for c in others), *([] if implied else own[::-1])]
        at = {first: 1, **{c: n for n, c in enumerate(others, 2)}}
    rest = CODE_RE.sub("", text)
    if len(ranked) == 1 or not re.sub(r"^\s*/\S+", "", rest).strip():
        return ranked[::-1], rest                   # alone: "this picture" needs no name
    return ranked[::-1], CODE_RE.sub(lambda m: f"image {at[m[2].lower()]}" if m[1].lower() == "img" and m[2].lower() in at else "", text)


async def fetch(idents: list[str], store, ctx: Context) -> tuple[list[str], list[dict]]:
    """The caller's creations with these ids: (images base64, files {name, type, data}); those not found are left out."""
    if not idents or store is None or ctx.anonymous or not ctx.user_id or not hasattr(store, "read_attachment"):
        return [], []
    images, files = [], []
    try:
        docs = {str(d.get("id")): d for d in await store.list("creation", ctx.user_id)}
        for doc in [docs[i] for i in idents[:CITED_MAX] if i in docs]:
            if not doc.get("attachment") or int(doc.get("size") or 0) > CITED_BYTES:
                continue
            data, media = await store.read_attachment(ctx.user_id, doc["attachment"])
            b64, media = base64.b64encode(data).decode(), doc.get("type") or media
            if kind_of(media) == "img":
                images.append(b64)
            else:
                files.append({"name": doc.get("filename") or doc.get("title") or "file", "type": media, "data": b64})
    except Exception as exc:  # noqa: BLE001  the store down must not break the chat
        logger.warning("creations: cannot read (%s)", type(exc).__name__)
    return images, files


FILE_MARK = "[AIRANIS_FILE]"
logger = logging.getLogger("airanis.creations")


def recipe(group: str, tool: str, args: dict | None, ctx: Context | None = None) -> dict:
    """How a creation was made (see the module's docstring), small enough to keep with it."""
    from .tools import DATA, FILLED
    hidden = set(FILLED) | {DATA}
    kept = {}
    for k, v in (args or {}).items():
        if k in hidden:
            continue
        if len(json.dumps(v, ensure_ascii=False, default=str)) > 4000:     # a pasted text, a base64…: not a setting
            continue
        kept[k] = v
    out = {"group": group, "tool": tool, "args": kept}
    said = (getattr(ctx, "said", "") or "").strip() if ctx else ""
    if said:
        out["said"] = said[:2000]
    if ctx and (ctx.images or ctx.files):
        out["files"] = True
    return out


def series_of(given) -> dict | None:
    """The series a tool says a file belongs to (see the module's docstring), None when it is not one."""
    if not isinstance(given, dict):
        return None
    out = {k: str(given.get(k) if given.get(k) is not None else "").strip()[:80] for k in ("id", "name", "label")}
    return out if out["id"] and out["label"] else None


def recipe_of(made_by: dict | None, again) -> dict | None:
    """The recipe of one file of a call that made several (see "again" in the module's docstring)."""
    if not made_by or not isinstance(again, dict):
        return made_by
    args, said = again.get("args"), again.get("said")
    out = {**made_by, "args": {**(made_by.get("args") or {}), **(args if isinstance(args, dict) else {})}}
    if isinstance(said, str) and said.strip():
        out["said"] = said.strip()[:2000]
    return out


async def keep(store, owner: str, data: bytes, name: str, kind: str, title: str = "", source: str = "",
               conversation: str = "", made_by: dict | None = None, series: dict | None = None) -> dict:
    """Keeps a file for [owner]: in their attachments, with its "creation" document (returned)."""
    ident = uuid.uuid4().hex[:16]
    name = (name or "file")[:180]
    kind = kind or "application/octet-stream"
    await store.attach(owner, f"creation-{ident}", data, name, kind)
    now = int(time.time() * 1000)
    doc = {"id": ident, "title": (title or name)[:200], "filename": name, "type": kind, "size": len(data),
           "attachment": f"creation-{ident}", "conversationId": conversation[:80], "source": source[:80],
           "createdAt": now, "updatedAt": now}
    doc["code"] = code_of(doc)
    if made_by:
        doc["recipe"] = made_by
    if series:
        doc["series"] = series
    await store.save("creation", ident, doc, owner)
    return doc


async def extract(text: str, store, ctx: Context, source: str, made_by: dict | None = None) -> tuple[str, list[dict]]:
    """Files a tool gives back ([AIRANIS_FILE]{"name", "type", "title", "data": base64, "series"?, "again"?}, see airanis_mcp): kept as the
    caller's creations; the model reads a short line instead of the bytes. Returns (text, creations)."""
    if FILE_MARK not in text:
        return text, []
    from .texts import T
    out, docs, rest = [], [], text
    decoder = json.JSONDecoder()
    while FILE_MARK in rest:
        before, _, after = rest.partition(FILE_MARK)
        out.append(before)
        try:
            info, end = decoder.raw_decode(after)
            rest = after[end:]
        except ValueError:
            rest = after
            continue
        name = str(info.get("name") or "file")
        if store is None or not hasattr(store, "attach") or ctx.anonymous or not ctx.user_id:
            out.append(T("creations.unavailable", name=name))
            continue
        try:
            data = base64.b64decode(info.get("data") or "")
            if len(data) > MAX_BYTES:
                raise ValueError("too large")
            doc = await keep(store, ctx.user_id, data, name, str(info.get("type") or ""), str(info.get("title") or ""),
                             source, ctx.conversation, recipe_of(made_by, info.get("again")), series_of(info.get("series")))
            docs.append({**doc, **({"image_base64": info.get("data")} if doc["type"].startswith("image/")
                                   else {"file_base64": info.get("data")})})
            out.append(T("creations.kept", name=name))
        except Exception as exc:
            logger.warning("file from %s not kept: %s", source, type(exc).__name__)
            out.append(T("creations.unavailable", name=name))
    out.append(rest)
    return "".join(out), docs



class MediaTags:
    """Drops the media tags the model writes itself in its answer (<audio src="yoda.mp3">, <img>, <video>,
    <source> and their closing tags): the files a tool made already show under the answer, and the apps draw no HTML,
    so such a tag only shows as text. Works on the streamed pieces: feed() each piece, flush() at the end."""

    NAMES = ("audio", "video", "img", "source", "/audio", "/video", "/source")
    HOLD = 600                     # a tag longer than this is no tag: given back as it was

    def __init__(self) -> None:
        self.held = ""
        self.dropped = 0               # tags dropped: with nothing else said, the model only pretended to give a file

    def _could_be(self, s: str) -> bool:
        """s (starting with "<") may still become one of the tags, or already is one opened."""
        low = s[1:].lower()
        for name in self.NAMES:
            if len(low) <= len(name):
                if name.startswith(low):
                    return True
            elif low.startswith(name) and (low[len(name)] in " \t\n/>"):
                return True
        return False

    def feed(self, text: str) -> str:
        out, s = [], self.held + text
        self.held = ""
        while s:
            i = s.find("<")
            if i < 0:
                out.append(s)
                break
            out.append(s[:i])
            s = s[i:]
            end = s.find(">")
            head = s if end < 0 else s[:end + 1]
            if not self._could_be(head if end < 0 else head[:-1] + " "):
                out.append("<")
                s = s[1:]
                continue
            if end < 0:                # the rest of the tag comes in a later piece
                if len(s) > self.HOLD:
                    out.append(s)
                else:
                    self.held = s
                break
            s = s[end + 1:]            # a whole tag: dropped
            self.dropped += 1
        return "".join(out)

    def flush(self) -> str:
        rest, self.held = self.held, ""
        return rest


def router(store, toolbox=None) -> APIRouter:
    r = APIRouter()

    @r.get("/creations/discreet")
    async def discreet() -> dict:
        return {"groups": sorted(name for name, server in (toolbox.mcp if toolbox else {}).items()
                                 if getattr(server.cfg, "discreet", False))}

    @r.post("/creations")
    async def create(request: Request, file: UploadFile = File(...), title: str = Form(""), conversation: str = Form(""),
                     source: str = Form(""), vault: str = Form("")) -> dict:
        ctx: Context = request.state.ctx
        if ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "a person is needed")
        if store is None or not hasattr(store, "attach"):
            raise HTTPException(503, "no store configured")
        data = await file.read()
        if len(data) > MAX_BYTES:
            raise HTTPException(413, "file too large")
        if vault in ("1", "true", "yes", "on"):
            if not hasattr(store, "put_raw"):
                raise HTTPException(503, "no store configured")
            try:
                return await store.put_raw(ctx.user_id, "/vault/items", data, file.content_type or "application/octet-stream",
                                           {"X-Airanis-Filename": quote((file.filename or "file")[:180]),
                                            "X-Airanis-Source": quote((source or ctx.provenance or "")[:120])})
            except StoreError as exc:
                raise HTTPException(exc.status, exc.detail)
        return await keep(store, ctx.user_id, data, file.filename or "file", file.content_type or "",
                          title, source or ctx.provenance, conversation)

    return r
