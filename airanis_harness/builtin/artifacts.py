"""Artifacts: a page, a small app, a game, a picture (SVG), a diagram (Mermaid) or a document (Markdown) the assistant
makes, kept with its versions and opened in the apps.

Stored in the store as the "artifact" entity: {id, title, type, conversation, versions: [{n, content, at, note}],
createdAt, updatedAt}. The apps write the same entity: they keep a block of code of an answer as an artifact, save an
edit, go back to a version. Every change is a new numbered version; the oldest go first past MAX_VERSIONS or
MAX_TOTAL characters.

A page may keep what the person did in it (boxes ticked, a score…): the apps give it window.airanis, with "state" (what
was saved last, or null) and "save(object)". They keep that apart from the versions, in the store's "artifact_state"
entity ({id: the artifact's, state: JSON text, updatedAt}), so a change of the page does not lose it. Outside the apps
(a published page) window.airanis does not exist. In a shared conversation the state may be common to everyone: the apps
then call window.airanis.onchange(state), if the page sets it, when someone else changed it (else the page is reloaded).

Publishing: with [extensions.artifacts] publish_dir and publish_url, the person publishes an artifact
from the apps (never the model): a frozen copy of one version, written as <publish_dir>/site/<address>/index.html,
which a web server serves at <publish_url>/<address>/, behind its own sign-in and with a sandboxing CSP (see
docs/publishing.md). The address is the title followed by a random part, so it cannot be guessed: whoever may open
the site sees only the pages whose link they were given, unless publish_index = true writes site/index.html, a list
of all of them. The artifact keeps {"published": {"slug", "url", "version", "at"}}; publishing again replaces the copy
(same address), unpublishing deletes it. <publish_dir>/meta/<address>.json (not served) says whose it is.

    GET    /artifacts/publishing            {"enabled": bool, "url": str}
    POST   /artifacts/{id}/publish          {"version"?: int}  -> {"slug", "url", "version", "at"}
    DELETE /artifacts/{id}/publish

The model never copies the code into its answer: create returns an "artifact" widget (a card the apps draw, which opens
the artifact) and changes are targeted replacements, not a full rewrite.
"""
from __future__ import annotations

import html as htmllib
import json
import re
import secrets
import shutil
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request

from ..entities import entities_for
from ..extensions import Context, Extension, Host, tool
from ..texts import T
from ..widgets import WIDGET_MARK
from . import checklist_page

KIND = "artifact"
TYPES = ("html", "svg", "mermaid", "markdown", "code")
MAX_CHARS = 200_000
MAX_VERSIONS = 30
MAX_TOTAL = 1_500_000


def _now() -> int:
    return int(time.time() * 1000)


def title_of(title: str, content: str) -> str:
    """The given title, else the page's <title>, its first <h1> or Markdown heading."""
    title = (title or "").strip()
    if not title:
        m = (re.search(r"<title>(.*?)</title>", content, re.I | re.S) or re.search(r"<h1[^>]*>(.*?)</h1>", content, re.I | re.S)
             or re.search(r"^#\s+(.+)$", content, re.M))
        title = re.sub(r"<[^>]+>|\s+", " ", m.group(1)).strip() if m else ""
    return title[:120] or T("artifacts.untitled")


def replace_once(code: str, find: str, repl: str) -> tuple[str, int]:
    """Replaces one exact passage; else tolerates other spaces and line breaks (models copy indentation badly).
    Returns (code, number of matches): unchanged unless there was exactly one."""
    n = code.count(find)
    if n == 1:
        return code.replace(find, repl, 1), 1
    if n > 1:
        return code, n
    words = [re.escape(x) for x in find.split()]
    if not words:
        return code, 0
    found = list(re.finditer(r"\s+".join(words), code))
    if len(found) != 1:
        return code, len(found)
    m = found[0]
    return code[:m.start()] + repl + code[m.end():], 1


def add_version(a: dict, content: str, note: str) -> None:
    versions = a.setdefault("versions", [])
    n = (versions[-1]["n"] + 1) if versions else 1
    versions.append({"n": n, "content": content, "at": _now(), "note": note[:200]})
    while len(versions) > MAX_VERSIONS or (len(versions) > 1 and sum(len(v["content"]) for v in versions) > MAX_TOTAL):
        versions.pop(0)
    a["updatedAt"] = _now()


BASE_CSS = "body{font:15px/1.55 system-ui,sans-serif;margin:16px;color:#1d1b2e;background:#fff}img,svg{max-width:100%}pre{overflow:auto}"
VIEWPORT = '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'


def page_of(kind: str, content: str, title: str) -> str:
    """A standalone page for an artifact (as the apps preview it), for publishing."""
    t, head = htmllib.escape(title), VIEWPORT
    if kind == "svg":
        return (f"<!doctype html><html><head>{head}<title>{t}</title><style>{BASE_CSS} body{{display:grid;place-items:center;"
                f"min-height:90vh}}</style></head><body>{content}</body></html>")
    if kind == "mermaid":
        return (f"<!doctype html><html><head>{head}<title>{t}</title><style>{BASE_CSS}</style></head><body><pre class=\"mermaid\">"
                f"{htmllib.escape(content)}</pre><script src=\"https://cdn.jsdelivr.net/npm/mermaid@10.9.1/dist/mermaid.min.js\">"
                "</script><script>mermaid.initialize({startOnLoad:true,securityLevel:'strict'});</script></body></html>")
    if kind == "markdown":
        return (f"<!doctype html><html><head>{head}<title>{t}</title><style>{BASE_CSS} body{{max-width:760px;margin:24px auto;"
                f"padding:0 16px}}</style></head><body><div id=\"d\"></div><textarea id=\"s\" hidden>{htmllib.escape(content)}"
                "</textarea><script src=\"https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js\"></script><script>"
                "document.getElementById('d').innerHTML=marked.parse(document.getElementById('s').value);</script></body></html>")
    if kind == "code":
        return (f"<!doctype html><html><head>{head}<title>{t}</title><style>{BASE_CSS}</style></head><body><pre>"
                f"{htmllib.escape(content)}</pre></body></html>")
    if re.search(r"<html[\s>]|<head[\s>]|<!doctype", content, re.I):
        return content
    return f"<!doctype html><html><head>{head}<title>{t}</title><style>{BASE_CSS}</style></head><body>{content}</body></html>"


def address_of(title: str) -> str:
    """The title in plain letters, then a random part: an address nobody guesses."""
    t = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode().lower()
    base = re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:40].strip("-") or "page"
    return f"{base}-{secrets.token_urlsafe(9).replace('_', 'x').replace('-', 'y').lower()}"


def card(a: dict, text: str) -> str:
    """The widget the apps draw for an artifact, and what the model reads instead."""
    v = a["versions"][-1]
    data = {"id": a["id"], "type": a["type"], "version": v["n"], "lines": v["content"].count("\n") + 1}
    return WIDGET_MARK + json.dumps({"type": "artifact", "title": a["title"], "data": data, "text": text}, ensure_ascii=False)


class Artifacts(Extension):
    group = "artifacts"
    category = "general"
    label = "Artifacts"
    description = "Pages, small apps, games, visualisations, SVG pictures and diagrams, kept with their versions."
    hint = ("For an interactive page, a small app, a game, a calculator, a visualisation, an SVG picture or a diagram "
            "(Mermaid), call artifacts.create instead of writing the code in your answer. HTML: one self-contained page "
            "(CSS and JS inline; libraries only from cdnjs.cloudflare.com, cdn.jsdelivr.net or unpkg.com; no network "
            "call, no localStorage), readable on a phone. To keep what the person does in the page, read "
            "window.airanis?.state when it loads (null the first time) and call window.airanis?.save(object) at each "
            "change. For things to find, see, visit or do, ticked one by one, call checklist instead of create: you "
            "give the items, the page is made for you. To change one, call edit with exact replacements rather than "
            "rewriting it. Never copy the code into your answer: say in one or two sentences what you made.")
    profiles = frozenset({"user", "child"})

    def __init__(self, **overrides):
        super().__init__(**overrides)
        self.router = APIRouter()
        self.router.add_api_route("/artifacts/publishing", self._route_publishing, methods=["GET"])
        self.router.add_api_route("/artifacts/{ident}/publish", self._route_publish, methods=["POST"])
        self.router.add_api_route("/artifacts/{ident}/publish", self._route_unpublish, methods=["DELETE"])
        self.publish_dir: Path | None = None
        self.publish_url = ""
        self.publish_index = False

    def setup(self, host: Host) -> None:
        self.store = entities_for(host)
        self._active: set[tuple[str, str]] = set()   # (person, conversation) with an artifact: changes need no keyword
        config = host.config or {}
        if config.get("publish_dir") and config.get("publish_url"):
            self.publish_dir = Path(str(config["publish_dir"]))
            self.publish_url = str(config["publish_url"]).rstrip("/")
            self.publish_index = bool(config.get("publish_index", False))

    # Publishing ------------------------------------------------------------------------------------------------

    def _caller(self, request: Request) -> Context:
        ctx = getattr(request.state, "ctx", None)
        if ctx is None or ctx.anonymous or not ctx.user_id or not self.allowed(ctx):
            raise HTTPException(401, "sign-in required")
        return ctx

    async def _mine(self, ctx: Context, ident: str) -> dict:
        if self.store is None:
            raise HTTPException(503, "no store configured")
        a = next((x for x in await self.store.list(KIND, ctx.user_id) if x.get("id") == ident), None)
        if not a or not a.get("versions"):
            raise HTTPException(404, "no such artifact")
        return a

    def _meta(self, slug: str) -> dict:
        if not re.fullmatch(r"[a-z0-9-]{1,80}", slug or ""):
            return {}
        try:
            return json.loads((self.publish_dir / "meta" / f"{slug}.json").read_text())
        except (OSError, ValueError):
            return {}

    def _index(self) -> None:
        """site/index.html lists the pages (publish_index = true); else there is none."""
        index = self.publish_dir / "site" / "index.html"
        if not self.publish_index:
            index.unlink(missing_ok=True)
            return
        pages = []
        for f in (self.publish_dir / "meta").glob("*.json"):
            try:
                pages.append(json.loads(f.read_text()))
            except (OSError, ValueError):
                continue
        pages.sort(key=lambda m: -int(m.get("at") or 0))
        items = "".join(f'<li><a href="{htmllib.escape(m["slug"])}/">{htmllib.escape(m.get("title") or m["slug"])}</a></li>'
                        for m in pages if m.get("slug"))
        title = htmllib.escape(T("artifacts.pages_title"))
        index.write_text(f"<!doctype html><html><head>{VIEWPORT}<title>{title}</title><style>{BASE_CSS} body{{max-width:760px;"
                         f"margin:24px auto}} li{{margin:6px 0}}</style></head><body><h1>{title}</h1><ul>{items}</ul></body></html>")

    async def _route_publishing(self, request: Request) -> dict:
        self._caller(request)
        return {"enabled": self.publish_dir is not None, "url": self.publish_url}

    async def _route_publish(self, ident: str, request: Request) -> dict:
        ctx = self._caller(request)
        if self.publish_dir is None:
            raise HTTPException(404, "publishing is not configured")
        try:
            body = await request.json()
        except ValueError:
            body = {}
        a = await self._mine(ctx, ident)
        versions = a["versions"]
        wanted = int((body or {}).get("version") or 0) if isinstance(body, dict) else 0
        v = next((x for x in versions if x["n"] == wanted), None) if wanted else versions[-1]
        if v is None:
            raise HTTPException(404, "no such version")
        slug = (a.get("published") or {}).get("slug") or ""
        meta = self._meta(slug)
        if not meta or meta.get("artifact") != a["id"] or meta.get("user") != ctx.user_id:
            slug = address_of(a.get("title", ""))
        site = self.publish_dir / "site" / slug
        site.mkdir(parents=True, exist_ok=True)
        (self.publish_dir / "meta").mkdir(parents=True, exist_ok=True)
        (site / "index.html").write_text(page_of(a.get("type", "html"), v["content"], a.get("title", "")))
        now = _now()
        (self.publish_dir / "meta" / f"{slug}.json").write_text(json.dumps(
            {"slug": slug, "user": ctx.user_id, "artifact": a["id"], "title": a.get("title", ""), "version": v["n"], "at": now},
            ensure_ascii=False))
        self._index()
        a["published"] = {"slug": slug, "url": f"{self.publish_url}/{slug}/", "version": v["n"], "at": now}
        a["updatedAt"] = now
        await self.store.save(KIND, a["id"], a, ctx.user_id)
        return a["published"]

    async def _route_unpublish(self, ident: str, request: Request) -> dict:
        ctx = self._caller(request)
        if self.publish_dir is None:
            raise HTTPException(404, "publishing is not configured")
        a = await self._mine(ctx, ident)
        slug = (a.get("published") or {}).get("slug") or ""
        meta = self._meta(slug)
        if meta and meta.get("artifact") == a["id"] and meta.get("user") == ctx.user_id:
            shutil.rmtree(self.publish_dir / "site" / slug, ignore_errors=True)
            (self.publish_dir / "meta" / f"{slug}.json").unlink(missing_ok=True)
            self._index()
        a.pop("published", None)
        a["updatedAt"] = _now()
        await self.store.save(KIND, a["id"], a, ctx.user_id)
        return {"ok": True}

    def wanted(self, ctx: Context) -> bool:
        return bool(ctx.conversation) and (ctx.user_id, ctx.conversation) in self._active

    async def _all(self, ctx: Context) -> list[dict]:
        if self.store is None:
            raise RuntimeError(T("artifacts.no_store"))
        return sorted(await self.store.list(KIND, ctx.user_id), key=lambda a: -int(a.get("updatedAt") or 0))

    async def _find(self, ctx: Context, ident: str) -> dict:
        items = await self._all(ctx)
        ident = ident.strip()
        if ident:
            for a in items:
                if a.get("id") == ident:
                    return a
            low = ident.lower()           # the model may give the title instead of the id
            for a in items:
                if str(a.get("title", "")).lower() == low:
                    return a
            raise RuntimeError(T("artifacts.not_found", id=ident))
        mine = [a for a in items if ctx.conversation and a.get("conversation") == ctx.conversation]
        if not mine:
            raise RuntimeError(T("artifacts.none_here"))
        return mine[0]

    async def _save(self, ctx: Context, a: dict) -> None:
        await self.store.save(KIND, a["id"], a, ctx.user_id)
        if ctx.conversation:
            self._active.add((ctx.user_id, ctx.conversation))

    @tool
    async def create(self, ctx: Context, content: Annotated[str, "The whole code: a self-contained HTML page, SVG, Mermaid or Markdown"],
                     title: Annotated[str, "Short title"] = "",
                     type: Annotated[str, "html (default), svg, mermaid or markdown"] = "html") -> str:
        """Makes an artifact (interactive page, small app, game, visualisation, SVG picture, Mermaid diagram, Markdown
        document) that the person opens from the conversation."""
        if not content.strip():
            return T("artifacts.empty")
        if len(content) > MAX_CHARS:
            return T("artifacts.too_long", size=len(content), max=MAX_CHARS)
        kind = type.strip().lower()
        a = {"id": uuid.uuid4().hex[:16], "title": title_of(title, content), "type": kind if kind in TYPES else "html",
             "conversation": ctx.conversation, "createdAt": _now(), "versions": []}
        add_version(a, content, T("artifacts.note_created"))
        try:
            await self._save(ctx, a)
        except Exception as exc:  # noqa: BLE001 - the store's own message is enough for the model
            return T("artifacts.no_store") + f" ({exc})"
        return card(a, T("artifacts.created", title=a["title"], id=a["id"]))

    @tool
    async def checklist(self, ctx: Context, title: Annotated[str, "Short title"],
                        items: Annotated[list[dict], "In order, each {\"title\": what to find or do, \"hint\": where or how to find it, \"explanation\": shown only once ticked, \"group\": place or theme}; only title is required"],
                        intro: Annotated[str, "One sentence above the list"] = "") -> str:
        """Makes a small app attached to the conversation: a list to tick (things to find on a visit, steps, a treasure
        hunt…), each item's explanation appearing once it is ticked. What is ticked is kept."""
        listed = checklist_page.items_of(items)
        if not listed:
            return T("artifacts.empty")
        title = title.strip()[:120] or T("artifacts.untitled")
        labels = {"found": T("artifacts.checklist_found"), "all": T("artifacts.checklist_all")}
        return await self.create(ctx, content=checklist_page.page(title, intro.strip(), listed, labels), title=title)

    @tool
    async def edit(self, ctx: Context,
                   replacements: Annotated[list[dict], "Changes, each {\"find\": exact and unique passage of the current code, \"replace\": new text}"] = None,
                   content: Annotated[str, "The whole new code (only to start over); else use replacements"] = "",
                   note: Annotated[str, "What changes, in a few words"] = "",
                   id: Annotated[str, "The artifact's id; empty: the last one of the conversation"] = "") -> str:
        """Changes an artifact by targeted replacements (a new numbered version)."""
        try:
            a = await self._find(ctx, id)
        except RuntimeError as exc:
            return str(exc)
        current = a["versions"][-1]["content"]
        if content.strip():
            new = content
        else:
            new, errors = current, []
            for r in replacements or []:
                find = str(r.get("find") or r.get("search") or "")
                new, count = replace_once(new, find, str(r.get("replace") or "")) if find else (new, 0)
                if count != 1:
                    errors.append(T("artifacts.match", passage=find[:80], count=count))
            if errors:
                return T("artifacts.edit_failed", errors="; ".join(errors))
        if new == current:
            return T("artifacts.unchanged")
        if len(new) > MAX_CHARS:
            return T("artifacts.too_long", size=len(new), max=MAX_CHARS)
        note = note.strip() or T("artifacts.note_edited")
        add_version(a, new, note)
        await self._save(ctx, a)
        return card(a, T("artifacts.edited", title=a["title"], version=a["versions"][-1]["n"], note=note))

    @tool(readonly=True)
    async def read(self, ctx: Context, id: Annotated[str, "The artifact's id; empty: the last one of the conversation"] = "") -> str:
        """Gives the current code of an artifact, to prepare a change."""
        try:
            a = await self._find(ctx, id)
        except RuntimeError as exc:
            return str(exc)
        v = a["versions"][-1]
        return T("artifacts.read", title=a["title"], type=a["type"], version=v["n"]) + "\n\n" + v["content"]

    @tool
    async def restore(self, ctx: Context, version: Annotated[int, "The version to go back to"],
                      id: Annotated[str, "The artifact's id; empty: the last one of the conversation"] = "") -> str:
        """Goes back to an earlier version of an artifact (kept as a new version, identical to it)."""
        try:
            a = await self._find(ctx, id)
        except RuntimeError as exc:
            return str(exc)
        old = next((v for v in a["versions"] if v["n"] == int(version)), None)
        if old is None:
            return T("artifacts.no_version", version=version, versions=", ".join(str(v["n"]) for v in a["versions"]))
        add_version(a, old["content"], T("artifacts.note_restored", version=version))
        await self._save(ctx, a)
        return card(a, T("artifacts.restored", title=a["title"], version=version, now=a["versions"][-1]["n"]))

    @tool(readonly=True)
    async def list_artifacts(self, ctx: Context) -> str:
        """The person's artifacts, the latest first (id, title, type, version)."""
        try:
            items = await self._all(ctx)
        except RuntimeError as exc:
            return str(exc)
        if not items:
            return T("artifacts.none")
        return "\n".join(f"- {a['id']} · {a.get('title', '')} · {a.get('type', '')} · v{a['versions'][-1]['n']}"
                         for a in items[:40] if a.get("versions"))


EXTENSION = Artifacts()
