"""Things a message may name exactly: "#" and a word, then the first letters, and the apps list what they may mean.

An MCP server of the installation says which words are its own in harness.toml: [mcp.<name>] mentions = ["lamp"], and has the tool

    mention_items(word)   {items: [{text, text_more, title, detail, words, first, image}], help}; {"error": "…"} when it cannot
                          text: what is written after "#lamp:", without any space (text_more, if any, when the message has one
                          already); title, detail: what the person reads; words: also searched, not shown; first: before the
                          others (a favourite); image: a path of the gateway (/api/…), the thumbnail; help: one line said above
                          the list, when the word has more to it than a name

An extension does the same with mention_words() and mention_items(word, ctx). Several may share a word (the voices of two
servers): their things come together. A server that keeps collections keeps its own way (collections_mention, collections.py).

    GET /mentions           {items: [{word}]}: the words the caller may use
    GET /mentions/{word}    {items: [...], help}

A message that names one gets the tools of its server, and the model is told what the name is. mention_items is not offered to the
model, nor listed among the tools.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata

from fastapi import APIRouter, HTTPException, Request

from .extensions import Context

logger = logging.getLogger("airanis.mentions")
TOOL = "mention_items"
MAX_ITEMS = 5000
TIMEOUT = 25.0
FIELDS = ("text", "text_more", "title", "detail", "words", "image")
NAMED = re.compile(r"(?:^|[\s\[(,;+«\"'’])#([^\W_][\w-]*):([^\s,;\[\]()«»\"]+)")


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", str(text)) if not unicodedata.combining(c)).casefold().strip()


def slug(name: str) -> str:
    """A name as it is written after "#word:": no space, nothing that would end it."""
    return re.sub(r"[\s,;:\[\]()«»\"]+", "_", str(name)).strip("_")


def words_of(cfg) -> list[str]:
    given = getattr(cfg, "mentions", None) or []
    return [w for w in ([given] if isinstance(given, str) else given) if w]


def sources(toolbox, ctx: Context) -> dict[str, list[tuple[str, str]]]:
    """{word folded: [(group, the word as its server says it)]}, those of a collection included."""
    out: dict[str, list[tuple[str, str]]] = {}
    for g, s in toolbox.mcp.items():
        if not s.trusted or not s.allowed(ctx):
            continue
        kept = [s.cfg.collections_mention] if s.cfg.collections and s.cfg.collections_mention else []
        for w in dict.fromkeys([*words_of(s.cfg), *kept]):
            out.setdefault(fold(w), []).append((g, w))
    for e in getattr(toolbox, "extensions", None) or []:
        if e.allowed(ctx):
            for w in e.mention_words():
                out.setdefault(fold(w), []).append((e.group, w))
    return out


def named(toolbox, text: str, ctx: Context) -> tuple[list[str], list[str]]:
    """What [text] names: the groups whose word it is, and the names as written (without those of a collection: its own
    texts say what to do with them)."""
    found = NAMED.findall(text or "")
    if not found:
        return [], []
    known, groups, names = sources(toolbox, ctx), [], []
    for word, name in found:
        for g, _ in known.get(fold(word), []):
            cfg = toolbox.mcp[g].cfg if g in toolbox.mcp else None
            if cfg is not None and fold(word) not in {fold(w) for w in words_of(cfg)}:
                continue
            groups.append(g)
            names.append(f"#{word}:{name.rstrip('.!?…')}")
    return list(dict.fromkeys(groups)), list(dict.fromkeys(names))


def bare(value, names: list[str]):
    """The arguments of a tool with the names alone: a model sometimes leaves "#lamp:" before one. Only where a name is the
    whole value, or one of a list: a sentence is left as it is."""
    if isinstance(value, dict):
        return {k: bare(v, names) for k, v in value.items()}
    if isinstance(value, list):
        return [bare(v, names) for v in value]
    if isinstance(value, str) and "#" in value and names:
        parts = [p.strip() for p in value.split(",")]
        if all(p in names or "#" not in p for p in parts) and all(p in names or not re.search(r"\s", p) for p in parts):
            return ", ".join(p.split(":", 1)[1] if p in names else p for p in parts)
    return value


def _clean(items) -> list[dict]:
    out = []
    for x in items if isinstance(items, list) else []:
        text = str(x.get("text") or "") if isinstance(x, dict) else ""
        if not text or re.search(r"\s", text):
            continue
        d = {k: str(x[k]) for k in FIELDS if x.get(k)}
        if not d.get("image", "/api/").startswith("/api/"):           # nothing is fetched outside the gateway
            d.pop("image")
        out.append({**d, **({"first": True} if x.get("first") else {})})
    return out[:MAX_ITEMS]


def router(toolbox) -> APIRouter:
    r = APIRouter(prefix="/mentions")

    def caller(request: Request) -> Context:
        ctx = request.state.ctx
        if ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        return ctx

    async def ask(group: str, word: str, ctx: Context) -> dict | None:
        """None: this one did not answer."""
        from .tools import Failed
        try:
            if group in toolbox.mcp:
                s = toolbox.mcp[group]
                own = fold(word) in {fold(w) for w in words_of(s.cfg)}
                call = s.call(TOOL, {"word": word}) if own else s.call("collection_mentions", {})
                text = await asyncio.wait_for(call, TIMEOUT)
                answer = None if isinstance(text, Failed) else json.loads(text)
            else:
                answer = await asyncio.wait_for(toolbox.extensions[group].mention_items(word, ctx), TIMEOUT)
        except Exception as exc:  # noqa: BLE001  down, too slow, or not JSON: the others still answer
            logger.warning("%s: no mentions (%s)", group, type(exc).__name__)
            return None
        return answer if isinstance(answer, dict) and not answer.get("error") else None

    @r.get("")
    async def words(request: Request) -> dict:
        return {"items": [{"word": w} for w in sources(toolbox, caller(request))]}

    @r.get("/{word}")
    async def things(word: str, request: Request) -> dict:
        ctx = caller(request)
        asked = sources(toolbox, ctx).get(fold(word))
        if not asked:
            raise HTTPException(404, f"nothing is named #{word}")
        got = [a for a in await asyncio.gather(*(ask(g, w, ctx) for g, w in asked)) if a is not None]
        if not got:
            raise HTTPException(502, "the server did not answer")
        items = [x for a in got for x in _clean(a.get("items"))]
        return {"items": items[:MAX_ITEMS], "help": next((str(a["help"])[:300] for a in got if a.get("help")), "")}

    return r
