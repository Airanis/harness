"""Reminders: "remind me tomorrow at 8 to call the garage". The phone rings at the time, even offline: the apps keep
the "reminder" documents and set an alarm for each (the store pushes a silent sync when one is written, see
[push] sync_kinds).

A reminder is {id, text, at, alarm, done, conversationId, createdAt, updatedAt}: `at` in milliseconds (UTC), `alarm`
true for an alarm that rings until stopped, false for a notification; `done` once it has rung or was cancelled.

Settings ([extensions.reminders], or the host's own settings): timezone = "Europe/Paris" (local time of what the
model reads and writes; default AIRANIS_TIMEZONE, then UTC).
"""
from __future__ import annotations

import json
import os
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Annotated
from zoneinfo import ZoneInfo

from ..entities import entities_for
from ..extensions import Context, Extension, Host, tool
from ..texts import T, group_text
from . import ical

KIND = "reminder"


def _now() -> int:
    return int(time.time() * 1000)


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return " ".join(text.split())


def _out(value) -> str:
    return json.dumps(value, ensure_ascii=False)


class Reminders(Extension):
    group = "reminders"
    category = "organisation"
    label = "Reminders"
    description = "Reminders at a given time: the phone rings or shows a notification then, even offline."
    hint = ("Use the reminders tools when the user asks to be reminded of something at a time; never say a reminder "
            "is set without calling reminders_add. Times are local (YYYY-MM-DDTHH:MM).")
    profiles = frozenset({"user", "child"})

    def __init__(self, **overrides):
        super().__init__(**overrides)
        self.tz = ZoneInfo("UTC")
        self.store = None

    def setup(self, host: Host) -> None:
        config = host.config.get("reminders") if isinstance(host.config.get("reminders"), dict) else host.config
        self.tz = ZoneInfo(config.get("timezone") or os.environ.get("AIRANIS_TIMEZONE") or "UTC")
        self.store = entities_for(host)

    def hint_for(self, ctx: Context) -> str:
        return f"{group_text(self.group, 'hint', self.hint)} {T('reminders.now', now=self._fmt(_now()))}".strip()

    def _fmt(self, ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(self.tz).strftime("%Y-%m-%dT%H:%M (%A)")

    async def _all(self, ctx: Context) -> list[dict]:
        if self.store is None:
            raise RuntimeError(T("reminders.no_store"))
        return [r for r in await self.store.list(KIND, ctx.user_id) if r.get("id")]

    def _shown(self, r: dict) -> dict:
        return {"id": r["id"], "text": r.get("text", ""), "at": self._fmt(int(r.get("at") or 0)),
                "alarm": bool(r.get("alarm")), "done": bool(r.get("done"))}

    @tool(readonly=True)
    async def reminders_list(self, ctx: Context, include_done: Annotated[bool, "Also list reminders that already rang"] = False) -> str:
        """The user's reminders, the next one first."""
        items = sorted(await self._all(ctx), key=lambda r: int(r.get("at") or 0))
        return _out({"now": self._fmt(_now()),
                     "reminders": [self._shown(r) for r in items if include_done or not r.get("done")]})

    @tool
    async def reminders_add(self, ctx: Context, text: Annotated[str, "What to remind the user of, short, as they would read it"],
                            at: Annotated[str, "When: YYYY-MM-DDTHH:MM, local time"],
                            alarm: Annotated[bool, "true: an alarm that rings until stopped (to wake up, not to miss it); false: a notification"] = False) -> str:
        """Sets a reminder: at that time the phone shows it (or rings, for an alarm)."""
        if self.store is None:
            return T("reminders.no_store")
        text = " ".join((text or "").split())[:300]
        if not text:
            return T("reminders.nothing")
        try:
            moment, date_only = ical.parse_moment(at, self.tz)
        except ValueError:
            return T("reminders.bad_time")
        if date_only:
            return T("reminders.bad_time")
        at_ms = int(moment.timestamp() * 1000)
        if at_ms < _now() - 60_000:
            return T("reminders.past", at=self._fmt(at_ms))
        now = _now()
        reminder = {"id": uuid.uuid4().hex[:12], "text": text, "at": at_ms, "alarm": bool(alarm), "done": False,
                    "conversationId": ctx.conversation or "", "createdAt": now, "updatedAt": now}
        await self.store.save(KIND, reminder["id"], reminder, ctx.user_id)
        return _out({"added": self._shown(reminder)})

    @tool
    async def reminders_cancel(self, ctx: Context, reminder: Annotated[str, "Reminder id, or its text"]) -> str:
        """Cancels a reminder that has not rung yet."""
        items = [r for r in await self._all(ctx) if not r.get("done")]
        found = [r for r in items if r["id"] == reminder]
        if not found:
            wanted = _norm(reminder)
            found = [r for r in items if wanted and wanted in _norm(r.get("text", ""))]
        if not found:
            return T("reminders.not_found", reminder=reminder)
        if len(found) > 1:
            return T("reminders.ambiguous", reminder=reminder,
                     texts=", ".join(f"{r['text']} ({r['id']}, {self._fmt(int(r.get('at') or 0))})" for r in found[:8]))
        await self.store.delete(KIND, found[0]["id"], ctx.user_id)
        return _out({"cancelled": self._shown(found[0])})


EXTENSION = Reminders()
