"""Notes: free text the user keeps (an idea, a code, a list of books…), the "note" documents the apps show in their
Notes screen and edit offline.

A note is {id, title, text, createdAt, updatedAt} (milliseconds). The title is optional: without one, the apps show
the first line of the text. Notes written by an older app have only `text`: they read the same.
"""
from __future__ import annotations

import json
import time
import unicodedata
import uuid
from typing import Annotated, Optional

from ..entities import entities_for
from ..extensions import Context, Extension, Host, tool
from ..texts import T

KIND = "note"
MAX_TEXT = 20000


def _now() -> int:
    return int(time.time() * 1000)


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return " ".join(text.split())


def _out(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def title_of(note: dict) -> str:
    """The note's title, else its first line (as the apps show it)."""
    t = " ".join((note.get("title") or "").split())
    if t:
        return t
    first = next((line.strip() for line in (note.get("text") or "").splitlines() if line.strip()), "")
    return first[:80]


class Notes(Extension):
    group = "notes"
    category = "organisation"
    label = "Notes"
    description = "The user's notes: free text they keep (ideas, codes, lists of books…), to find, read, write, " \
                  "complete or remove."
    hint = "Use the notes tools for what the user keeps as a note; never claim a note is written or changed without " \
           "calling them. Things to do go to the tasks, appointments to the calendar."
    profiles = frozenset({"user", "child"})

    def setup(self, host: Host) -> None:
        self.store = entities_for(host)

    async def _items(self, ctx: Context) -> list[dict]:
        if self.store is None:
            raise RuntimeError(T("notes.no_store"))
        return [n for n in await self.store.list(KIND, ctx.user_id) if n.get("id")]

    async def _find(self, ctx: Context, note: str) -> tuple[dict | None, str]:
        items = await self._items(ctx)
        for n in items:
            if n["id"] == note:
                return n, ""
        target = _norm(note)
        exact = [n for n in items if _norm(title_of(n)) == target]
        close = exact or [n for n in items if target and target in _norm(title_of(n))]
        if len(close) == 1:
            return close[0], ""
        if not close:
            return None, T("notes.not_found", note=note)
        return None, T("notes.ambiguous", note=note, titles=", ".join(f"{title_of(n)} ({n['id']})" for n in close[:8]))

    @staticmethod
    def _shown(n: dict, full: bool) -> dict:
        text = n.get("text") or ""
        out = {"id": n["id"], "title": title_of(n), "updated": time.strftime("%Y-%m-%d", time.localtime((n.get("updatedAt") or 0) / 1000))}
        if full:
            out["text"] = text
        else:
            out["preview"] = " ".join(text.split())[:160]
        return out

    # ---- tools -------------------------------------------------------------------------------------------------

    @tool(readonly=True)
    async def notes_list(self, ctx: Context, query: Annotated[str, "Only the notes whose title or text contain these words"] = "",
                         limit: Annotated[int, "At most this many notes"] = 30) -> str:
        """The user's notes, the most recently changed first: title and the start of the text. With query: a
        search in titles and texts."""
        try:
            items = await self._items(ctx)
        except RuntimeError as e:
            return str(e)
        items.sort(key=lambda n: -int(n.get("updatedAt") or 0))
        words = _norm(query).split()
        if words:
            items = [n for n in items if all(w in _norm(title_of(n) + " " + (n.get("text") or "")) for w in words)]
        return _out({"notes": [self._shown(n, full=False) for n in items[:max(1, min(limit, 200))]], "count": len(items)})

    @tool(readonly=True)
    async def notes_read(self, ctx: Context, note: Annotated[str, "Note id, or its title"]) -> str:
        """One note, with its whole text."""
        found, error = await self._find(ctx, note)
        return error if found is None else _out({"note": self._shown(found, full=True)})

    @tool
    async def notes_add(self, ctx: Context, text: Annotated[str, "The note's text, as the user gave it (Markdown allowed)"],
                        title: Annotated[str, "A short title; empty: the first line of the text is shown"] = "") -> str:
        """Writes a new note."""
        if self.store is None:
            return T("notes.no_store")
        text = (text or "").strip()[:MAX_TEXT]
        if not text and not title.strip():
            return T("notes.nothing")
        now = _now()
        n = {"id": uuid.uuid4().hex, "title": " ".join(title.split())[:200], "text": text, "createdAt": now, "updatedAt": now}
        await self.store.save(KIND, n["id"], n, ctx.user_id)
        return _out({"added": {"id": n["id"], "title": title_of(n)}})

    @tool
    async def notes_edit(self, ctx: Context, note: Annotated[str, "Note id, or its title"],
                         title: Annotated[Optional[str], "New title (\"\" removes it; omit: unchanged)"] = None,
                         text: Annotated[Optional[str], "New whole text, replacing the old one (omit: unchanged)"] = None,
                         append: Annotated[str, "Text added at the end, on a new line (keeps the rest)"] = "") -> str:
        """Changes a note: its title, its whole text, or text added at the end."""
        found, error = await self._find(ctx, note)
        if found is None:
            return error
        n = dict(found)
        if title is not None:
            n["title"] = " ".join(title.split())[:200]
        if text is not None:
            n["text"] = text.strip()[:MAX_TEXT]
        if append.strip():
            n["text"] = ((n.get("text") or "").rstrip() + "\n" + append.strip()).strip()[:MAX_TEXT]
        if n == found:
            return T("notes.nothing")
        n["updatedAt"] = _now()
        await self.store.save(KIND, n["id"], n, ctx.user_id)
        return _out({"note": title_of(n), "length": len(n.get("text") or "")})

    @tool(confirm=True)
    async def notes_delete(self, ctx: Context, note: Annotated[str, "Note id, or its title"]) -> str:
        """Removes a note."""
        found, error = await self._find(ctx, note)
        if found is None:
            return error
        await self.store.delete(KIND, found["id"], ctx.user_id)
        return _out({"deleted": title_of(found)})


EXTENSION = Notes()
