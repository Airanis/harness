"""Work document: one Markdown document per project, written by the assistant in the project's conversations and
read, edited and restored by people in the apps.

Stored in the store: the document is the "workdoc" entity whose id is the project's id, {project, content,
updatedAt, by}; each change keeps the content before it as a "workdoc_version" ({project, content, at, by, note}),
the last MAX_VERSIONS of each project. The apps write the same entities (edit, restore), the same way.

The group is offered by itself in a conversation of a project (the app sends the project's id): the model is told to
write conclusions there, not the conversation.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from typing import Annotated

from ..entities import entities_for
from ..extensions import Context, Extension, Host, tool
from ..texts import T

KIND = "workdoc"
VERSION_KIND = "workdoc_version"
MAX_VERSIONS = 30
MAX_CHARS = 60_000


def _now() -> int:
    return int(time.time() * 1000)


def _sections(content: str) -> list[tuple[str, int, int]]:
    """(title, start, end) of each "## " section."""
    heads = [(m.group(1).strip(), m.start()) for m in re.finditer(r"(?m)^##\s+(.+?)\s*$", content)]
    return [(t, s, heads[i + 1][1] if i + 1 < len(heads) else len(content)) for i, (t, s) in enumerate(heads)]


def _same(a: str, b: str) -> bool:
    return " ".join(a.lower().split()) == " ".join(b.lower().split())


class WorkDoc(Extension):
    group = "workdoc"
    category = "organisation"
    label = "Work document"
    description = "The project's work document: conclusions, decisions and open questions kept across its conversations."
    hint = ("This project has a work document (workdoc tools): write conclusions, decisions and open questions there "
            "(write_section to keep a section up to date, append for a dated note), never the conversation. Read a "
            "section before rewriting it and say briefly what you noted.")
    profiles = frozenset({"user", "child"})

    def setup(self, host: Host) -> None:
        self.store = entities_for(host)

    def wanted(self, ctx: Context) -> bool:
        return bool(ctx.project)

    async def _doc(self, ctx: Context) -> dict:
        if self.store is None:
            raise RuntimeError(T("workdoc.no_store"))
        if not ctx.project:
            raise RuntimeError(T("workdoc.no_project"))
        for d in await self.store.list(KIND, ctx.user_id):
            if d.get("id") == ctx.project or d.get("project") == ctx.project:
                return d
        return {"id": ctx.project, "project": ctx.project, "content": ""}

    async def _save(self, ctx: Context, doc: dict, content: str, note: str) -> None:
        before = doc.get("content", "")
        if before == content:
            return
        if before:
            v = {"id": uuid.uuid4().hex[:12], "project": ctx.project, "content": before, "at": _now(),
                 "by": doc.get("by", ""), "note": note}
            await self.store.save(VERSION_KIND, v["id"], v, ctx.user_id)
            old = sorted((x for x in await self.store.list(VERSION_KIND, ctx.user_id) if x.get("project") == ctx.project),
                         key=lambda x: -int(x.get("at") or 0))
            for x in old[MAX_VERSIONS:]:
                await self.store.delete(VERSION_KIND, x["id"], ctx.user_id)
        await self.store.save(KIND, ctx.project, {"id": ctx.project, "project": ctx.project, "content": content[:MAX_CHARS],
                                                  "updatedAt": _now(), "by": "assistant"}, ctx.user_id)

    @tool(readonly=True)
    async def read(self, ctx: Context, section: Annotated[str, "Title of one section (without ##); empty: all"] = "") -> str:
        """Reads the project's work document, or one of its sections."""
        try:
            content = (await self._doc(ctx)).get("content", "")
        except RuntimeError as exc:
            return str(exc)
        if not content.strip():
            return T("workdoc.empty")
        if section.strip():
            for title, start, end in _sections(content):
                if _same(title, section):
                    return content[start:end].strip()
            return T("workdoc.no_section", section=section, titles=", ".join(t for t, _, _ in _sections(content)) or "—")
        return content

    @tool
    async def write_section(self, ctx: Context, title: Annotated[str, "Title of the section (without ##)"],
                            content: Annotated[str, "Whole Markdown content of the section, without its title"]) -> str:
        """Writes a section of the work document: replaces it if its title exists, else adds it at the end."""
        try:
            doc = await self._doc(ctx)
        except RuntimeError as exc:
            return str(exc)
        text = doc.get("content", "")
        block = f"## {title.strip()}\n\n{content.strip()}\n"
        for t, start, end in _sections(text):
            if _same(t, title):           # the section keeps the title as it was written
                block = f"## {t}\n\n{content.strip()}\n"
                new = text[:start] + block + ("\n" + text[end:].lstrip("\n") if text[end:].strip() else "")
                break
        else:
            new = (text.rstrip() + "\n\n" if text.strip() else "") + block
        await self._save(ctx, doc, new, T("workdoc.note_section", title=title.strip()))
        return json.dumps({"written": title.strip()}, ensure_ascii=False)

    @tool
    async def append(self, ctx: Context, text: Annotated[str, "Markdown of the note"],
                     section: Annotated[str, "Section title; empty: the journal"] = "") -> str:
        """Adds a dated note to a section (made if needed), leaving the rest as it is."""
        try:
            doc = await self._doc(ctx)
        except RuntimeError as exc:
            return str(exc)
        name = section.strip() or T("workdoc.journal")
        content = doc.get("content", "")
        entry = f"- **{datetime.now():%d/%m/%Y %H:%M}** — {text.strip()}\n"
        for t, start, end in _sections(content):
            if _same(t, name):
                body = content[start:end].rstrip() + "\n" + entry
                new = content[:start] + body + ("\n" + content[end:].lstrip("\n") if content[end:].strip() else "")
                break
        else:
            new = (content.rstrip() + "\n\n" if content.strip() else "") + f"## {name}\n\n{entry}"
        await self._save(ctx, doc, new, T("workdoc.note_append", section=name))
        return json.dumps({"appended": name}, ensure_ascii=False)

    @tool(confirm=True)
    async def replace_all(self, ctx: Context, content: Annotated[str, "The whole new document, in Markdown"]) -> str:
        """Rewrites the whole work document (the previous one stays in the history). Only when asked, or to reorganise."""
        try:
            doc = await self._doc(ctx)
        except RuntimeError as exc:
            return str(exc)
        await self._save(ctx, doc, content.strip() + "\n", T("workdoc.note_all"))
        return json.dumps({"rewritten": True})


EXTENSION = WorkDoc()
