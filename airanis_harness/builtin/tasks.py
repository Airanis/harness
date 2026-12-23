"""Tasks: a simple to-do list per account, the "task" documents the apps show in their Tasks screen.

A task is {id, title, category, description, done, createdAt, updatedAt} (milliseconds), with an optional checklist
`subtasks` [{id, title, done}] (the luggage of a trip…). The category is free text (the apps group tasks by it); no
priority or deadline: that is the point.

Besides the account's own list, each shared space of the store the person belongs to (`[spaces.<name>]`, GET /spaces)
is a shared list: everyone in it sees and ticks the same tasks. Reached through the store's routes (`call`), so only
with a store that has them (HttpEntities).
"""
from __future__ import annotations

import json
import time
import unicodedata
import uuid
from typing import Annotated, Optional
from urllib.parse import quote

from ..entities import entities_for
from ..extensions import Context, Extension, Host, tool
from ..texts import T

KIND = "task"


def _now() -> int:
    return int(time.time() * 1000)


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return " ".join(text.split())


def _out(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _item(title: str, done: bool = False) -> dict:
    return {"id": uuid.uuid4().hex[:12], "title": " ".join(title.split())[:300], "done": done}


def _lines(items) -> list[str]:
    """Checklist items as given: a list, or lines of one text (a pasted list), without bullets or blanks."""
    out = []
    for raw in items or []:
        for line in str(raw).splitlines():
            line = line.strip().lstrip("-*•☐☑✓ ").strip()
            if line:
                out.append(line)
    return out[:200]


class Tasks(Extension):
    group = "tasks"
    category = "organisation"
    label = "Tasks"
    description = "The user's to-do list and the lists shared with their household: add, tick off, edit, remove " \
                  "tasks, sorted into categories, each with an optional checklist."
    hint = "Use the tasks tools for the user's to-do lists and checklists (luggage, shopping for a trip…); never " \
           "claim a task or an item is added or ticked without calling them."
    profiles = frozenset({"user", "child"})

    def setup(self, host: Host) -> None:
        self.store = entities_for(host)

    # ---- storage: the account's own list ("") or a shared space ------------------------------------------------

    def _shared_ok(self) -> bool:
        return callable(getattr(self.store, "call", None))

    async def _spaces(self, ctx: Context) -> list[dict]:
        """Shared lists the person may write to: [{name, label}]."""
        if not self._shared_ok():
            return []
        try:
            got = await self.store.call("GET", "/spaces", ctx.user_id)
        except Exception:
            return []
        return [{"name": s["name"], "label": s.get("label") or s["name"]} for s in got.get("spaces", [])
                if isinstance(s, dict) and s.get("name") and not s.get("readOnly")]

    async def _items(self, ctx: Context, space: str) -> list[dict]:
        if self.store is None:
            raise RuntimeError(T("tasks.no_store"))
        if not space:
            return [t for t in await self.store.list(KIND, ctx.user_id) if t.get("id")]
        got = await self.store.call("GET", f"/entities/{KIND}?records_only=1&space={quote(space)}", ctx.user_id)
        out = []
        for r in got.get("records", []):
            if r.get("deleted") or not r.get("data"):
                continue
            try:
                t = json.loads(r["data"]) if isinstance(r["data"], str) else r["data"]
            except ValueError:
                continue
            if isinstance(t, dict) and t.get("id"):
                out.append(t)
        return out

    async def _save(self, ctx: Context, task: dict, space: str) -> None:
        if not space:
            await self.store.save(KIND, task["id"], task, ctx.user_id)
        else:
            await self.store.call("PUT", f"/entities/{KIND}/{quote(task['id'])}?space={quote(space)}", ctx.user_id, task)

    async def _delete(self, ctx: Context, task_id: str, space: str) -> None:
        if not space:
            await self.store.delete(KIND, task_id, ctx.user_id)
        else:
            await self.store.call("DELETE", f"/entities/{KIND}/{quote(task_id)}?space={quote(space)}", ctx.user_id)

    async def _lists(self, ctx: Context, wanted: str = "") -> list[tuple[str, str]]:
        """(space, label) of the lists to look in: all of them, or the one named ("" or "mine": the own list)."""
        spaces = await self._spaces(ctx)
        if wanted.strip():
            w = _norm(wanted)
            if w in ("", "mine", "moi", "perso", "personal", "personnel", "personnelle"):
                return [("", "")]
            for s in spaces:
                if w in (_norm(s["name"]), _norm(s["label"])):
                    return [(s["name"], s["label"])]
            raise LookupError(T("tasks.no_list", list=wanted, lists=", ".join(s["label"] for s in spaces) or "-"))
        return [("", "")] + [(s["name"], s["label"]) for s in spaces]

    async def _all(self, ctx: Context, wanted: str = "") -> list[tuple[dict, str, str]]:
        out = []
        for space, label in await self._lists(ctx, wanted):
            out += [(t, space, label) for t in await self._items(ctx, space)]
        return out

    async def _find(self, ctx: Context, task: str, wanted: str = "") -> tuple[tuple[dict, str, str] | None, str]:
        try:
            items = await self._all(ctx, wanted)
        except LookupError as e:
            return None, str(e)
        for found in items:
            if found[0]["id"] == task:
                return found, ""
        target = _norm(task)
        exact = [f for f in items if _norm(f[0].get("title", "")) == target]
        close = exact or [f for f in items if target and target in _norm(f[0].get("title", ""))]
        open_ = [f for f in close if not f[0].get("done")]
        if len(close) > 1 and len(open_) == 1:
            close = open_
        if len(close) == 1:
            return close[0], ""
        if not close:
            return None, T("tasks.not_found", task=task)
        return None, T("tasks.ambiguous", task=task, titles=", ".join(
            f"{t['title']}{' [' + label + ']' if label else ''} ({t['id']})" for t, _, label in close[:8]))

    @staticmethod
    def _category(items: list[dict], wanted: str) -> str:
        """An existing category written differently ("courses" for "Courses") keeps its spelling; else the new one."""
        wanted = " ".join((wanted or "").split())[:60]
        for t in items:
            if wanted and _norm(t.get("category", "")) == _norm(wanted):
                return t["category"]
        return wanted

    @staticmethod
    def _shown(t: dict, label: str, full: bool) -> dict:
        subs = [s for s in t.get("subtasks") or [] if isinstance(s, dict)]
        out = {"id": t["id"], "title": t.get("title", ""), "category": t.get("category", "")}
        if label:
            out["list"] = label
        if t.get("description"):
            out["description"] = t["description"]
        out["done"] = bool(t.get("done"))
        if subs:
            out["checklist"] = f"{sum(1 for s in subs if s.get('done'))}/{len(subs)}"
            if full:
                out["items"] = [{"item": s.get("title", ""), "done": bool(s.get("done"))} for s in subs]
        return out

    # ---- tools -------------------------------------------------------------------------------------------------

    @tool(readonly=True)
    async def tasks_list(self, ctx: Context, include_done: Annotated[bool, "Also list finished tasks"] = False,
                         category: Annotated[str, "Only this category"] = "",
                         list: Annotated[str, "Only this list: a shared list's name (see lists), or \"mine\"; empty: all"] = "",
                         task: Annotated[str, "One task (id or title): with every item of its checklist"] = "") -> str:
        """The user's tasks (their own and those of the shared lists), unfinished first, with their category,
        description and checklist progress; one task with its whole checklist."""
        if task.strip():
            found, error = await self._find(ctx, task, list)
            if found is None:
                return error
            return _out({"task": self._shown(found[0], found[2], full=True)})
        try:
            all_items = await self._all(ctx, list)
        except LookupError as e:
            return str(e)
        items = sorted(all_items, key=lambda f: (bool(f[0].get("done")), -int(f[0].get("createdAt") or 0)))
        if category.strip():
            items = [f for f in items if _norm(f[0].get("category", "")) == _norm(category)]
        shown = [self._shown(t, label, full=False) for t, _, label in items if include_done or not t.get("done")]
        categories = sorted({t.get("category", "") for t, _, _ in all_items if t.get("category")}, key=str.lower)
        lists = [s["label"] for s in await self._spaces(ctx)]
        return _out({"tasks": shown, "unfinished": sum(1 for f in items if not f[0].get("done")),
                     "categories": categories, **({"lists": lists} if lists else {})})

    @tool
    async def tasks_add(self, ctx: Context, titles: Annotated[list[str], "One or more tasks, a short title each, without the details (they go in details)"],
                        category: Annotated[str, "Category of these tasks: one in use (see tasks_list) or a new one"] = "",
                        details: Annotated[str, "Details of the task (quantity, specifics, place…), when there is one task: never in the title"] = "",
                        when: Annotated[str, "Day or time the user said for it (\"saturday\", \"before Friday\"…), as said; empty if none"] = "",
                        checklist: Annotated[list[str], "Items to tick off inside the task (luggage, things to bring…), when there is one task"] = [],
                        list: Annotated[str, "A shared list's name (see tasks_list) to add them there, for everyone in it; empty: the user's own"] = "") -> str:
        """Adds tasks to the user's list, or to a shared list."""
        if self.store is None:
            return T("tasks.no_store")
        try:
            (space, label), = await self._lists(ctx, list or "mine")
        except LookupError as e:
            return str(e)
        category = self._category(await self._items(ctx, space), category)
        added = []
        titles = [t.strip()[:300] for t in titles or [] if t and t.strip()][:50]
        items = _lines(checklist) if len(titles) == 1 else []
        for title in titles:
            now = _now()
            task = {"id": uuid.uuid4().hex[:12], "title": title, "category": category,
                    "description": "\n".join(x for x in (when.strip()[:200], details.strip()[:4000] if len(titles) == 1 else "") if x),
                    "done": False, "createdAt": now, "updatedAt": now}
            if items:
                task["subtasks"] = [_item(i) for i in items]
            await self._save(ctx, task, space)
            added.append({"id": task["id"], "title": title, "category": category, **({"list": label} if label else {}),
                          **({"checklist": len(items)} if items else {})})
        return _out({"added": added}) if added else T("tasks.nothing")

    @tool
    async def tasks_done(self, ctx: Context, task: Annotated[str, "Task id, or its title"],
                         done: Annotated[bool, "false to mark it unfinished again"] = True) -> str:
        """Ticks a whole task off (or back on). For an item of its checklist, use tasks_checklist."""
        found, error = await self._find(ctx, task)
        if found is None:
            return error
        t, space, _ = found
        t = {**t, "done": done, "updatedAt": _now()}
        await self._save(ctx, t, space)
        return _out({"task": t["title"], "done": done})

    @tool
    async def tasks_checklist(self, ctx: Context, task: Annotated[str, "Task id, or its title"],
                              add: Annotated[list[str], "Items to add (several lines: several items)"] = [],
                              check: Annotated[list[str], "Items to tick, by their text; [\"*\"]: all"] = [],
                              uncheck: Annotated[list[str], "Items to untick, by their text; [\"*\"]: all"] = [],
                              remove: Annotated[list[str], "Items to take out, by their text; [\"*\"]: all; [\"done\"]: the ticked ones"] = [],
                              copy_from: Annotated[str, "Another task (id or title) whose checklist is copied in, unticked, without duplicates"] = "") -> str:
        """Changes the checklist inside a task: add, tick, untick or remove items, or copy another task's
        checklist (the luggage of the last trip…)."""
        found, error = await self._find(ctx, task)
        if found is None:
            return error
        t, space, _ = found
        subs = [dict(s) for s in t.get("subtasks") or [] if isinstance(s, dict)]
        have = {_norm(s.get("title", "")) for s in subs}

        def matching(names: list[str]) -> list[dict]:
            if any(n.strip() == "*" for n in names):
                return subs
            hits = []
            for n in names:
                w = _norm(n)
                exact = [s for s in subs if _norm(s.get("title", "")) == w]
                hits += exact or [s for s in subs if w and w in _norm(s.get("title", ""))]
            return hits

        missing = []
        if copy_from.strip():
            other, error = await self._find(ctx, copy_from)
            if other is None:
                return error
            for s in other[0].get("subtasks") or []:
                name = (s or {}).get("title", "") if isinstance(s, dict) else ""
                if name and _norm(name) not in have:
                    subs.append(_item(name)); have.add(_norm(name))
        for name in _lines(add):
            if _norm(name) not in have:
                subs.append(_item(name)); have.add(_norm(name))
        for names, value in ((check, True), (uncheck, False)):
            for n in names:
                if not matching([n]):
                    missing.append(n)
            for s in matching(names):
                s["done"] = value
        if remove:
            gone = {id(s) for s in (([s for s in subs if s.get("done")] if any(_norm(r) in ("done", "coches", "faits") for r in remove)
                                     else []) + matching([r for r in remove if _norm(r) not in ("done", "coches", "faits")]))}
            subs = [s for s in subs if id(s) not in gone]
        t = {**t, "subtasks": subs, "updatedAt": _now()}
        await self._save(ctx, t, space)
        return _out({"task": t["title"], "checklist": [{"item": s["title"], "done": bool(s.get("done"))} for s in subs],
                     **({"not_found": missing} if missing else {})})

    @tool
    async def tasks_edit(self, ctx: Context, task: Annotated[str, "Task id, or its title"],
                         title: Annotated[str, "New title (empty: unchanged)"] = "",
                         category: Annotated[Optional[str], "New category (\"\" removes it; omit: unchanged)"] = None,
                         details: Annotated[Optional[str], "New details (\"\" removes them; omit: unchanged)"] = None,
                         move_to: Annotated[str, "Move it to this list: a shared list's name, or \"mine\" (omit: unchanged)"] = "") -> str:
        """Changes a task's title, category or description, or moves it to another list (shared or own)."""
        found, error = await self._find(ctx, task)
        if found is None:
            return error
        t, space, _ = found
        changes = {}
        if title.strip():
            changes["title"] = title.strip()[:300]
        if category is not None:
            changes["category"] = self._category(await self._items(ctx, space), category)
        if details is not None:
            changes["description"] = details.strip()[:4000]
        target = space
        if move_to.strip():
            try:
                (target, _), = await self._lists(ctx, move_to)
            except LookupError as e:
                return str(e)
        if not changes and target == space:
            return T("tasks.nothing")
        t = {**t, **changes, "updatedAt": _now()}
        await self._save(ctx, t, target)
        if target != space:
            await self._delete(ctx, t["id"], space)
            changes["list"] = move_to
        return _out({"task": t["title"], **{k: v for k, v in changes.items() if k != "title"}})

    @tool(confirm=True)
    async def tasks_delete(self, ctx: Context, task: Annotated[str, "Task id, or its title"]) -> str:
        """Removes a task from its list (finished tasks can simply be ticked off)."""
        found, error = await self._find(ctx, task)
        if found is None:
            return error
        await self._delete(ctx, found[0]["id"], found[1])
        return _out({"deleted": found[0].get("title", "")})

    @tool(confirm=True)
    async def tasks_clear_done(self, ctx: Context) -> str:
        """Removes every finished task of the user's own list."""
        done = [t for t in await self._items(ctx, "") if t.get("done")]
        for t in done:
            await self._delete(ctx, t["id"], "")
        return _out({"deleted": len(done)})


EXTENSION = Tasks()
