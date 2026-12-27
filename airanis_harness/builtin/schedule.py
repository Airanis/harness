"""Scheduled tasks: an instruction the assistant carries out on its own, once or every day/week, as the account that
created it (same tools, same profile). Each run is added to the task's conversation and shown in the work in progress.

A task is a document of kind "scheduled_task":

    {id, title, prompt, frequency: once|daily|weekly, time: "HH:MM", weekdays: ["MO", …] (weekly),
     date: "YYYY-MM-DD" (once), trigger: "calendar.created" (event), enabled, lastRunAt, nextRunAt,
     conversationId, lastError, createdAt, updatedAt}

The apps create and edit them; the chat too (tools schedule_*). Needs `[store] url` (the store lists the accounts).

Settings ([extensions.schedule]): timezone (default UTC), poll_seconds (default 60), model (default: the harness's).
Route: POST /schedule/run/<id> runs one of the caller's tasks now.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Annotated, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request

from ..entities import entities_for, notify
from ..extensions import Context, Extension, Host, tool
from ..texts import T
from . import ical

KIND = "scheduled_task"
SKIP_PREFIXES = ("space:", "group:", "service:", "guest:")
logger = logging.getLogger("airanis.schedule")


def _ms() -> int:
    return int(time.time() * 1000)


def _out(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def next_run(task: dict, after: datetime, tz: ZoneInfo) -> Optional[datetime]:
    """First moment the task is due strictly after `after`, or None (finished, disabled or invalid)."""
    if not task.get("enabled", True):
        return None
    try:
        hour, minute = (int(x) for x in str(task.get("time") or "08:00").split(":")[:2])
    except ValueError:
        return None
    frequency = task.get("frequency") or "once"
    if frequency == "event":
        return None
    if frequency == "once":
        try:
            at = datetime.combine(date.fromisoformat(str(task.get("date"))[:10]), datetime.min.time(), tz)
        except ValueError:
            return None
        at = at.replace(hour=hour, minute=minute)
        return None if task.get("lastRunAt") else at
    days = [d for d in task.get("weekdays") or [] if d in ical.WEEKDAYS] if frequency == "weekly" else ical.WEEKDAYS
    if not days:
        return None
    local = after.astimezone(tz)
    for offset in range(0, 8):
        day = local.date() + timedelta(days=offset)
        candidate = datetime.combine(day, datetime.min.time(), tz).replace(hour=hour, minute=minute)
        if candidate > local and ical.WEEKDAYS[day.weekday()] in days:
            return candidate
    return None


def is_due(task: dict, now: datetime, tz: ZoneInfo) -> bool:
    """Due when its next moment after the last run (or its creation) has come; a missed run happens once."""
    since = task.get("lastRunAt") or task.get("createdAt") or 0
    after = datetime.fromtimestamp(since / 1000, tz) if since else now - timedelta(days=1)
    at = next_run(task, after, tz)
    return at is not None and at <= now


class Schedule(Extension):
    group = "schedule"
    category = "organisation"
    label = "Scheduled tasks"
    description = "Instructions the assistant carries out later on its own, once or every day/week."
    hint = ("To do something later or regularly (a morning summary, a weekly reminder…), create a scheduled task "
            "with schedule_task; the result appears in its own conversation.")
    profiles = frozenset({"user"})

    def __init__(self, **overrides):
        super().__init__(**overrides)
        self.router = APIRouter()
        self.router.add_api_route("/schedule/run/{task_id}", self._route_run, methods=["POST"])
        self.tz = ZoneInfo("UTC")
        self.store = self.jobs = self.loop = None
        self.poll = 60
        self.model = ""
        self._running: set[str] = set()

    def setup(self, host: Host) -> None:
        config = host.config.get("schedule") if isinstance(host.config.get("schedule"), dict) else host.config
        self.tz = ZoneInfo(config.get("timezone") or os.environ.get("AIRANIS_TIMEZONE") or "UTC")
        self.poll = max(15, int(config.get("poll_seconds", 60)))
        self.model = config.get("model", "")
        self.store, self.jobs, self.loop = entities_for(host), host.jobs, host.loop

    def background(self):
        return [self._loop]

    # Running -----------------------------------------------------------------------------------------------------

    async def run(self, task: dict, user: str, profile: str = "user", provenance: str = "scheduler") -> str:
        """Carries the task out now as `user`, adds the exchange to its conversation and returns the answer."""
        from ..loop import ChatRequest   # here: loop imports the extensions module
        key = f"{user}/{task['id']}"
        if key in self._running or self.loop is None:
            return ""
        self._running.add(key)
        # Chosen now (first run) so the job and the tools it calls already point to the conversation it writes.
        conversation_id = task.get("conversationId") or str(uuid.uuid4())
        job = self.jobs.start(user, self.group, "run", task.get("title") or T("schedule.untitled"),
                              conversation_id) if self.jobs else None
        ctx = Context(user_id=user, profile=profile or "user", anonymous=False, provenance=provenance,
                      conversation=conversation_id)
        answer, error = "", ""
        try:
            now = datetime.now(self.tz)
            groups = [g for g in self.loop.toolbox.groups(ctx) if g != self.group]
            req = ChatRequest(messages=[
                {"role": "system", "content": T("schedule.run_hint", now=now.strftime("%Y-%m-%d %H:%M"))},
                {"role": "user", "content": task.get("prompt") or ""}],
                model=self.model, tools=groups, provenance="scheduler", conversation=ctx.conversation)
            async for event in self.loop.run(req, ctx):
                if event.get("message"):
                    answer += event["message"].get("content", "")
                if event.get("error"):
                    error = event["error"]
        except Exception as exc:
            logger.exception("scheduled task %s of %s failed", task.get("id"), user)
            error = type(exc).__name__
        now_ms = _ms()
        conversation = next((c for c in await self.store.list("conversation", user) if c.get("id") == conversation_id),
                            None) or {"id": conversation_id, "title": task.get("title") or T("schedule.untitled"),
                                      "createdAt": now_ms, "origin": "scheduler", "projectId": None, "messages": []}
        conversation["messages"] = list(conversation.get("messages") or []) + [
            {"role": "user", "content": task.get("prompt") or ""},
            {"role": "assistant", "content": answer.strip() or T("schedule.failed", error=error or "?"),
             **({"failed": True} if error and not answer.strip() else {})}]
        conversation["updatedAt"] = now_ms
        await self.store.save("conversation", conversation_id, conversation, user)
        task = {**task, "lastRunAt": now_ms, "conversationId": conversation_id, "lastError": error, "updatedAt": now_ms}
        following = next_run(task, datetime.now(self.tz), self.tz)
        task["nextRunAt"] = ical.to_ms(following) if following else 0
        await self.store.save(KIND, task["id"], task, user)
        await notify(self.store, user, task.get("title") or T("schedule.untitled"),
                     answer.strip() or T("schedule.failed", error=error or "?"), conversation_id)
        if job:
            self.jobs.finish(job, not error, answer.strip()[:2000], error)
        self._running.discard(key)
        return answer

    async def trigger(self, event: str, user: str, profile: str = "user") -> int:
        """Starts the enabled rules for a real in-process event.  Each execution keeps its conversation and result."""
        if self.store is None or not re.fullmatch(r"[a-z][a-z0-9_.-]{1,60}", event or ""):
            return 0
        rules = [t for t in await self.store.list(KIND, user)
                 if t.get("frequency") == "event" and t.get("trigger") == event and t.get("enabled", True)]
        for rule in rules:
            asyncio.create_task(self.run(rule, user, profile, f"automation:{event}"), name=f"automation:{event}")
        return len(rules)

    async def tick(self) -> int:
        """One pass over every account; returns how many tasks ran."""
        if self.store is None or not hasattr(self.store, "users"):
            return 0
        ran = 0
        now = datetime.now(self.tz)
        for user in await self.store.users():
            uid = user["id"]
            if uid.startswith(SKIP_PREFIXES):
                continue
            for task in await self.store.list(KIND, uid):
                if task.get("id") and task.get("prompt") and is_due(task, now, self.tz):
                    await self.run(task, uid, user.get("profile") or "user")
                    ran += 1
        return ran

    async def _loop(self) -> None:
        if self.store is None or not hasattr(self.store, "users"):
            logger.warning("scheduled tasks inactive: no Airanis Store configured ([store] url)")
            return
        await asyncio.sleep(10)
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("scheduled tasks: pass failed")
            await asyncio.sleep(self.poll)

    # Tools -------------------------------------------------------------------------------------------------------

    async def _mine(self, ctx: Context) -> list[dict]:
        if self.store is None:
            raise RuntimeError(T("schedule.no_store"))
        return [t for t in await self.store.list(KIND, ctx.user_id) if t.get("id")]

    def _show(self, t: dict) -> dict:
        out = {"id": t["id"], "title": t.get("title", ""), "frequency": t.get("frequency", "once"),
               "time": t.get("time", ""), "enabled": t.get("enabled", True)}
        if t.get("frequency") == "weekly":
            out["weekdays"] = t.get("weekdays", [])
        if t.get("frequency", "once") == "once":
            out["date"] = t.get("date", "")
        if t.get("frequency") == "event":
            out["trigger"] = t.get("trigger", "")
        nxt = next_run(t, datetime.now(self.tz), self.tz) if t.get("frequency") != "once" else \
            (None if t.get("lastRunAt") else next_run(t, datetime.now(self.tz), self.tz))
        if nxt:
            out["next"] = nxt.strftime("%Y-%m-%d %H:%M")
        return out

    async def _find(self, ctx: Context, task: str) -> tuple[dict | None, str]:
        items = await self._mine(ctx)
        hits = [t for t in items if t["id"] == task] or \
            [t for t in items if task.strip().lower() and task.strip().lower() in str(t.get("title", "")).lower()]
        if len(hits) == 1:
            return hits[0], ""
        return None, T("schedule.not_found" if not hits else "schedule.ambiguous", task=task,
                       titles=", ".join(f"{t.get('title')} ({t['id']})" for t in hits[:8]))

    @tool
    async def schedule_task(
            self, ctx: Context, title: Annotated[str, "Short name"],
            prompt: Annotated[str, "The instruction to carry out at each run, written as a request"],
            frequency: Annotated[str, "once, daily, weekly or event"] = "once",
            time_of_day: Annotated[str, "HH:MM, local time"] = "08:00",
            day: Annotated[str, "once: the day, YYYY-MM-DD (default today, or tomorrow if the time is past)"] = "",
            weekdays: Annotated[Optional[list[str]], "weekly: days, e.g. [\"MO\", \"FR\"]"] = None,
            trigger: Annotated[str, "event only: calendar.created or calendar.updated"] = "") -> str:
        """Creates a scheduled task."""
        if self.store is None:
            return T("schedule.no_store")
        frequency = (frequency or "once").strip().lower()
        if frequency not in ("once", "daily", "weekly", "event"):
            return T("schedule.bad_frequency")
        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", (time_of_day or "").strip()):
            return T("schedule.bad_time")
        hh, mm = time_of_day.strip().split(":")
        days: list[str] = []
        if frequency == "weekly":
            names = [d.strip() for d in (T.get("calendar.weekdays") or "").split(",") if d.strip()]
            days = [c for c in (ical.weekday_code(str(d), names) for d in weekdays or []) if c]
            if not days:
                return T("schedule.bad_weekdays")
        on_day = ""
        if frequency == "once":
            now = datetime.now(self.tz)
            try:
                on_day = date.fromisoformat(day[:10]).isoformat() if day else \
                    (now.date() + timedelta(days=1 if (int(hh), int(mm)) <= (now.hour, now.minute) else 0)).isoformat()
            except ValueError:
                return T("calendar.bad_date")
        now_ms = _ms()
        trigger = trigger.strip().lower()
        if frequency == "event" and trigger not in ("calendar.created", "calendar.updated"):
            return "event trigger must be calendar.created or calendar.updated"
        task = {"id": uuid.uuid4().hex[:12], "title": title.strip()[:120] or T("schedule.untitled"),
                "prompt": prompt.strip()[:4000], "frequency": frequency, "time": f"{int(hh):02d}:{mm}",
                "weekdays": days, "date": on_day, "trigger": trigger, "enabled": True, "lastRunAt": 0, "conversationId": "",
                "lastError": "", "createdAt": now_ms, "updatedAt": now_ms}
        nxt = next_run(task, datetime.now(self.tz), self.tz)
        task["nextRunAt"] = ical.to_ms(nxt) if nxt else 0
        await self.store.save(KIND, task["id"], task, ctx.user_id)
        return _out({"scheduled": self._show(task)})

    @tool(readonly=True)
    async def schedule_list(self, ctx: Context) -> str:
        """The user's scheduled tasks."""
        return _out({"tasks": [self._show(t) for t in await self._mine(ctx)]})

    @tool
    async def schedule_pause(self, ctx: Context, task: Annotated[str, "Task id or title"],
                             enabled: Annotated[bool, "true to resume it"] = False) -> str:
        """Pauses (or resumes) a scheduled task."""
        found, error = await self._find(ctx, task)
        if found is None:
            return error
        found = {**found, "enabled": enabled, "updatedAt": _ms()}
        await self.store.save(KIND, found["id"], found, ctx.user_id)
        return _out({"task": found.get("title"), "enabled": enabled})

    @tool(confirm=True)
    async def schedule_cancel(self, ctx: Context, task: Annotated[str, "Task id or title"]) -> str:
        """Deletes a scheduled task (its past results stay in their conversation)."""
        found, error = await self._find(ctx, task)
        if found is None:
            return error
        await self.store.delete(KIND, found["id"], ctx.user_id)
        return _out({"deleted": found.get("title")})

    # Route -------------------------------------------------------------------------------------------------------

    async def _route_run(self, task_id: str, request: Request):
        ctx = getattr(request.state, "ctx", None)
        if ctx is None or ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        task = next((t for t in await self._mine(ctx) if t["id"] == task_id), None)
        if task is None:
            raise HTTPException(404, "unknown task")
        asyncio.get_running_loop().create_task(self.run(task, ctx.user_id, ctx.profile))
        return {"started": True}


EXTENSION = Schedule()
