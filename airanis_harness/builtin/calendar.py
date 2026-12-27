"""Calendar: the account's events ("event" documents), series included, with optional links to external calendars.

Settings ([extensions.calendar] in harness.toml):

    timezone = "Europe/Paris"            # local time of the events the model reads and writes (default UTC)
    import_days_back = 60                 # window of an external calendar kept as read-only events
    import_days_ahead = 400

    # Import: an external calendar's iCalendar link (Proton "share with anyone", Google "secret address",
    # Nextcloud…), read every few minutes into an account. Its events are read-only.
    [[extensions.calendar.feeds]]
    user = "oidc:alice"                   # account that receives the events
    name = "proton"                       # short id: [a-z0-9_-]
    label = "Proton"
    url_env = "ALICE_PROTON_ICS"          # the link is a secret: give the environment variable holding it
    every_minutes = 15

    # Export: an iCalendar feed of the account's own events, that an external calendar subscribes to.
    # Served at <harness>/calendar/export/<token>.ics: make that path public in the gateway.
    [[extensions.calendar.exports]]
    user = "oidc:alice"
    token_env = "ALICE_CALENDAR_TOKEN"    # at least 32 characters
    name = "Airanis"

    # Write the account's own changes to a chosen CalDAV calendar too (Nextcloud, a CalDAV bridge…). The URL is the
    # calendar collection, not the server root. Use an app password in the environment. This complements an incoming
    # iCalendar feed: changes made in Airanis then return to the calendar of origin.
    [[extensions.calendar.caldav]]
    user = "oidc:alice"
    name = "nextcloud"
    url_env = "ALICE_CALDAV_URL"
    username_env = "ALICE_CALDAV_USER"
    password_env = "ALICE_CALDAV_PASSWORD"

Routes: GET /calendar/occurrences?start=YYYY-MM-DD&end=YYYY-MM-DD (the caller's events, series expanded, for the
apps), GET /calendar/feeds (state of the caller's imports), GET /calendar/export/<token>.ics.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Annotated, Optional
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from ..entities import entities_for
from ..extensions import Context, Extension, Host, tool
from ..texts import T, group_text
from . import ical

KIND = "event"
logger = logging.getLogger("airanis.calendar")


_EXPORT_PATH = re.compile(r"(/calendar/export/)[^/\s\"]+\.ics")


class _HideLinks(logging.Filter):
    """The links of external calendars are secrets (httpx logs every URL it requests), and so are the export tokens
    (the web server logs every path it serves): mask both."""

    def __init__(self):
        super().__init__()
        self.links: set[str] = set()

    def hide(self, text: str) -> str:
        text = _EXPORT_PATH.sub(r"\1<token>.ics", text)   # the export token is in the path
        for link in self.links:
            text = re.sub(re.escape(link) + r"[^\s\"']*", "<calendar link>", text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        # Masked inside the arguments: some formatters (uvicorn's access log) read record.args themselves.
        if isinstance(record.args, tuple) and record.args:
            args = []
            for arg in record.args:
                if not isinstance(arg, (int, float)) and (hidden := self.hide(str(arg))) != str(arg):
                    arg = hidden
                args.append(arg)
            record.args = tuple(args)
        if isinstance(record.msg, str):
            record.msg = self.hide(record.msg)
        return True


_HIDE = _HideLinks()


def _out(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _now_ms() -> int:
    return int(time.time() * 1000)


class Calendar(Extension):
    group = "calendar"
    category = "organisation"
    label = "Calendar"
    description = "The user's calendar: events, availability, adding, moving and removing events, series."
    hint = ("Use the calendar tools for any question about the user's schedule. Times are local "
            "(YYYY-MM-DDTHH:MM). Check availability before adding an event, then add it in the same turn; never "
            "say it is added without calling calendar_add_event. Imported events are read-only.")
    profiles = frozenset({"user"})

    def __init__(self, **overrides):
        super().__init__(**overrides)
        self.router = APIRouter()
        self.router.add_api_route("/calendar/occurrences", self._route_occurrences, methods=["GET"])
        self.router.add_api_route("/calendar/feeds", self._route_feeds, methods=["GET"])
        self.router.add_api_route("/calendar/export/{token}.ics", self._route_export, methods=["GET"])
        self.tz = ZoneInfo("UTC")
        self.store = None
        self.feeds: list[dict] = []
        self.exports: list[dict] = []
        self.caldav: list[dict] = []
        self.status: dict[str, dict] = {}
        self.schedule = None

    # Setup -------------------------------------------------------------------------------------------------------

    def setup(self, host: Host) -> None:
        config = host.config.get("calendar") if isinstance(host.config.get("calendar"), dict) else host.config
        self.tz = ZoneInfo(config.get("timezone") or os.environ.get("AIRANIS_TIMEZONE") or "UTC")
        self.store = entities_for(host)
        self.schedule = getattr(getattr(host, "registry", None), "items", {}).get("schedule")
        self.days_back = int(config.get("import_days_back", 60))
        self.days_ahead = int(config.get("import_days_ahead", 400))
        self.feeds = []
        for f in config.get("feeds", []):
            name = str(f.get("name", ""))
            url = f.get("url") or os.environ.get(f.get("url_env", ""), "")
            if not re.fullmatch(r"[a-z0-9_-]{1,40}", name) or not f.get("user"):
                raise ValueError(f"calendar feed {name!r}: name [a-z0-9_-] and user are required")
            if url:
                _HIDE.links.add(url.split("?")[0])
                for name_ in ("httpx", "httpcore"):
                    if _HIDE not in logging.getLogger(name_).filters:
                        logging.getLogger(name_).addFilter(_HIDE)
            self.feeds.append({"user": f["user"], "name": name, "label": f.get("label") or name, "url": url,
                               "every": max(5, int(f.get("every_minutes", 15))), "proxy": f.get("proxy") or None})
            self.status[name] = {"label": f.get("label") or name, "configured": bool(url), "last_success": None,
                                 "last_error": None, "events": 0}
        self.exports = []
        if config.get("exports") and _HIDE not in logging.getLogger("uvicorn.access").filters:
            logging.getLogger("uvicorn.access").addFilter(_HIDE)
        for x in config.get("exports", []):
            token = x.get("token") or os.environ.get(x.get("token_env", ""), "")
            if token and len(token) >= 32 and x.get("user"):
                self.exports.append({"user": x["user"], "token": token, "name": x.get("name") or "Airanis"})
            elif x.get("user"):
                logger.warning("calendar export for %s ignored: token missing or shorter than 32", x.get("user"))
        self.caldav = []
        for raw in config.get("caldav", []):
            name, user = str(raw.get("name") or ""), str(raw.get("user") or "")
            url = str(raw.get("url") or os.environ.get(str(raw.get("url_env") or ""), "")).rstrip("/")
            username = str(raw.get("username") or os.environ.get(str(raw.get("username_env") or ""), ""))
            password = str(raw.get("password") or os.environ.get(str(raw.get("password_env") or ""), ""))
            if not (re.fullmatch(r"[a-z0-9_-]{1,40}", name) and user):
                raise ValueError(f"calendar caldav {name!r}: name [a-z0-9_-] and user are required")
            if url:
                _HIDE.links.add(url)
                for logger_name in ("httpx", "httpcore"):
                    if _HIDE not in logging.getLogger(logger_name).filters:
                        logging.getLogger(logger_name).addFilter(_HIDE)
            self.caldav.append({"name": name, "user": user, "url": url, "username": username, "password": password})
            self.status[f"caldav:{name}"] = {"label": raw.get("label") or name, "configured": bool(url and username and password),
                                                "last_success": None, "last_error": None}

    def background(self):
        return [lambda f=f: self._import_loop(f) for f in self.feeds if f["url"]]

    def hint_for(self, ctx: Context) -> str:
        """The hint of the texts file (hosts that do not localize hints get it too), with today's date."""
        today = self._fmt(datetime.now(self.tz), False)
        return f"{group_text(self.group, 'hint', self.hint)} {T('calendar.today', now=today)}".strip()

    # Helpers -----------------------------------------------------------------------------------------------------

    def _day_names(self) -> list[str]:
        return [d.strip() for d in (T.get("calendar.weekdays") or "").split(",") if d.strip()]

    def _fmt(self, moment: datetime, all_day: bool) -> str:
        names = self._day_names() or ical._ENGLISH_DAYS
        label = f"{names[moment.weekday()]} {moment:%Y-%m-%d}"
        return label if all_day else f"{label} {moment:%H:%M}"

    async def _events(self, owner: str) -> list[dict]:
        if self.store is None:
            raise RuntimeError(T("calendar.no_store"))
        return [e for e in await self.store.list(KIND, owner) if e.get("id") and e.get("start")]

    def _describe(self, occ: dict) -> dict:
        start = datetime.fromisoformat(occ["start"])
        end = datetime.fromisoformat(occ["end"]) if occ.get("end") else None
        out = {"id": occ["eventId"], "title": occ["title"], "start": self._fmt(start, occ["allDay"])}
        if end:
            out["end"] = self._fmt(end - timedelta(days=1) if occ["allDay"] else end, occ["allDay"])
        if occ["allDay"]:
            out["all_day"] = True
        for key in ("location", "notes"):
            if occ.get(key):
                out[key] = occ[key][:400]
        if occ["recurrent"]:
            out["series"] = True
        if occ["readOnly"]:
            out["read_only"] = self.status.get(occ["source"].removeprefix("feed:"), {}).get("label") or occ["source"]
        return out

    async def _between(self, ctx: Context, begin: datetime, end: datetime) -> list[dict]:
        return ical.occurrences(await self._events(ctx.user_id), begin, end, self.tz)

    def _error(self, exc: Exception) -> str:
        key = str(exc)
        return T(f"calendar.bad_{key}") if T.get(f"calendar.bad_{key}") else T("calendar.bad_value", details=key)

    async def _editable(self, ctx: Context, event_id: str) -> tuple[dict | None, str]:
        for e in await self._events(ctx.user_id):
            if str(e["id"]) == str(event_id):
                if e.get("readOnly") or e.get("source"):
                    return None, T("calendar.read_only", source=self.status.get(
                        str(e.get("source", "")).removeprefix("feed:"), {}).get("label") or e.get("source", ""))
                return e, ""
        return None, T("calendar.not_found", id=event_id)

    async def _caldav_write(self, event: dict, owner: str, remove: bool = False) -> dict:
        """Mirrors one of the account's events to its explicitly configured CalDAV calendars.

        Each endpoint is an opt-in personal calendar.  A failed remote write never deletes the local event; status
        exposes the failure so a transient network outage cannot silently lose a person's appointment.
        """
        report: dict[str, str] = {}
        links = dict(event.get("caldav") or {})
        for target in (x for x in self.caldav if x["user"] == owner and x["url"] and x["username"] and x["password"]):
            name, state = target["name"], self.status[f"caldav:{target['name']}"]
            href = links.get(name) or f"{target['url']}/{event['id']}.ics"
            try:
                async with httpx.AsyncClient(timeout=30, follow_redirects=False, auth=(target["username"], target["password"])) as client:
                    if remove:
                        response = await client.delete(href)
                        if response.status_code not in (200, 202, 204, 404):
                            response.raise_for_status()
                    else:
                        response = await client.put(href, content=ical.to_ics([event], "Airanis", self.tz),
                                                    headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"})
                        if response.status_code == 412:  # it already exists: overwrite that stable UID
                            response = await client.put(href, content=ical.to_ics([event], "Airanis", self.tz),
                                                        headers={"Content-Type": "text/calendar; charset=utf-8"})
                        response.raise_for_status()
                        links[name] = href
                state.update(last_success=datetime.now(self.tz).isoformat(timespec="seconds"), last_error=None)
                report[name] = "deleted" if remove else "saved"
            except Exception as exc:
                state["last_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
                logger.warning("calendar CalDAV %s failed: %s", name, state["last_error"])
                report[name] = "failed"
        if not remove and links:
            event["caldav"] = links
        return report

    def _person_title(self, title: str, person: str) -> str:
        clean, who = title.strip(), (person or "").strip().strip("[]")
        if not who or (clean.startswith("[") and "]" in clean[:100]):
            return clean
        return f"[{who[:60]}] {clean}"

    # Tools -------------------------------------------------------------------------------------------------------

    @tool(readonly=True)
    async def calendar_events(self, ctx: Context,
                              start: Annotated[str, "YYYY-MM-DD or YYYY-MM-DDTHH:MM; empty: today"] = "",
                              end: Annotated[str, "Exclusive end, same format; empty: 7 days after start"] = "",
                              query: Annotated[str, "Only events whose title, notes or place contain this"] = "",
                              limit: int = 50) -> str:
        """Events between two dates, series expanded, soonest first."""
        try:
            begin = ical.parse_moment(start, self.tz)[0] if start else ical.midnight(datetime.now(self.tz).date(), self.tz)
            finish = ical.parse_moment(end, self.tz)[0] if end else begin + timedelta(days=7)
        except ValueError:
            return T("calendar.bad_date")
        occ = await self._between(ctx, begin, finish)
        if query.strip():
            needle = query.strip().lower()
            occ = [o for o in occ if needle in f"{o['title']} {o['notes']} {o['location']}".lower()]
        occ = occ[:max(1, min(limit, 200))]
        return _out({"now": self._fmt(datetime.now(self.tz), False), "from": self._fmt(begin, False),
                     "to": self._fmt(finish, False), "count": len(occ), "events": [self._describe(o) for o in occ]})

    @tool(readonly=True)
    async def calendar_search(self, ctx: Context, query: Annotated[str, "Words of the title, notes or place"],
                              days_back: int = 30, days_ahead: int = 365) -> str:
        """Finds events by keyword around today."""
        today = ical.midnight(datetime.now(self.tz).date(), self.tz)
        occ = await self._between(ctx, today - timedelta(days=max(0, min(days_back, 3650))),
                                  today + timedelta(days=max(1, min(days_ahead, 3650))))
        needle = query.strip().lower()
        occ = [o for o in occ if needle and needle in f"{o['title']} {o['notes']} {o['location']}".lower()][:50]
        return _out({"now": self._fmt(datetime.now(self.tz), False), "count": len(occ),
                     "events": [self._describe(o) for o in occ]})

    @tool(readonly=True)
    async def calendar_person_events(self, ctx: Context, person: Annotated[str, "First name, as in [Name] titles"] = "",
                                     days_back: int = 30, days_ahead: int = 365) -> str:
        """Events of one person: those whose title starts with [Name]."""
        who = (person or "").strip().strip("[]").lower()
        if not who:
            return T("calendar.no_person")
        today = ical.midnight(datetime.now(self.tz).date(), self.tz)
        occ = await self._between(ctx, today - timedelta(days=max(0, min(days_back, 3650))),
                                  today + timedelta(days=max(1, min(days_ahead, 3650))))
        occ = [o for o in occ if o["title"].lower().startswith(f"[{who}]")][:200]
        return _out({"person": person, "count": len(occ), "events": [self._describe(o) for o in occ]})

    @tool(readonly=True)
    async def calendar_check_availability(self, ctx: Context, start: Annotated[str, "YYYY-MM-DDTHH:MM"],
                                          end: Annotated[str, "Default: one hour after start"] = "") -> str:
        """Is the user free? Lists the events overlapping a time slot."""
        try:
            begin, finish, _ = ical.bounds(start, end, False, self.tz)
        except ValueError as exc:
            return self._error(exc)
        busy = [o for o in await self._between(ctx, begin, finish) if not o["allDay"]]
        return _out({"slot": f"{self._fmt(begin, False)} → {finish:%H:%M}", "free": not busy,
                     "conflicts": [self._describe(o) for o in busy]})

    @tool(readonly=True)
    async def calendar_free_slots(self, ctx: Context, day: Annotated[str, "YYYY-MM-DD, today or tomorrow"],
                                  from_hour: int = 8, to_hour: int = 20, min_minutes: int = 30) -> str:
        """Free time slots of a day; whole-day events do not count as busy."""
        try:
            first = ical.midnight(ical.parse_moment(day, self.tz)[0].date(), self.tz)
        except ValueError:
            return T("calendar.bad_date")
        window_start = first + timedelta(hours=max(0, min(from_hour, 23)))
        window_end = first + timedelta(hours=max(1, min(to_hour, 24)))
        busy = sorted((max(datetime.fromisoformat(o["start"]), window_start),
                       min(datetime.fromisoformat(o["end"] or o["start"]), window_end))
                      for o in await self._between(ctx, window_start, window_end) if not o["allDay"])
        slots, cursor = [], window_start
        for b_start, b_end in busy:
            if b_start - cursor >= timedelta(minutes=min_minutes):
                slots.append(f"{cursor:%H:%M} → {b_start:%H:%M}")
            cursor = max(cursor, b_end)
        if window_end - cursor >= timedelta(minutes=min_minutes):
            slots.append(f"{cursor:%H:%M} → {window_end:%H:%M}")
        return _out({"day": self._fmt(first, True), "free_slots": slots})

    @tool
    async def calendar_add_event(
            self, ctx: Context, title: str,
            start: Annotated[str, "YYYY-MM-DDTHH:MM (local time), or YYYY-MM-DD for a whole day"],
            end: Annotated[str, "Default: one hour later; for whole days, the last day (included)"] = "",
            all_day: bool = False, notes: str = "", location: str = "",
            recurrence: Annotated[str, "none, daily, weekly, monthly or yearly"] = "none",
            recurrence_interval: Annotated[int, "Every N days/weeks/months/years"] = 1,
            recurrence_weekdays: Annotated[Optional[list[str]], "Weekly only: days, e.g. [\"MO\", \"WE\"]"] = None,
            recurrence_until: Annotated[str, "Last day of the series (YYYY-MM-DD)"] = "",
            recurrence_count: Annotated[int, "Number of occurrences (instead of until)"] = 0,
            person: Annotated[str, "Who the event is for: prefixes the title with [Name]; empty for nobody"] = "") -> str:
        """Adds an event. For a series, start and end are those of the FIRST occurrence (same day). Reports
        conflicts."""
        if self.store is None:
            return T("calendar.no_store")
        try:
            begin, finish, all_day = ical.bounds(start, end, all_day, self.tz)
            rule = ical.build_rrule(recurrence, recurrence_interval, recurrence_weekdays, recurrence_until,
                                    recurrence_count, all_day, self.tz, self._day_names())
            finish = ical.first_occurrence_end(begin, finish, all_day, rule)
        except ValueError as exc:
            return self._error(exc)
        conflicts = [] if all_day else [o for o in await self._between(ctx, begin, finish) if not o["allDay"]]
        event = await self.add(ctx.user_id, self._person_title(title, person), begin, finish, all_day, notes,
                               location, rule)
        await self._trigger("calendar.created", ctx)
        added = ical.occurrences([event], begin, finish + timedelta(days=1), self.tz)[:1]
        result = {"added": self._describe(added[0]) if added else {"id": event["id"], "title": event["title"]}}
        if event.get("caldav"):
            result["caldav"] = "saved"
        if rule:
            result["recurrence"] = rule
        if conflicts:
            result["conflicts"] = [self._describe(o) for o in conflicts]
        return _out(result)

    @tool
    async def calendar_update_event(
            self, ctx: Context, event_id: str, title: str = "",
            start: Annotated[str, "New start, same format as calendar_add_event"] = "",
            end: Annotated[str, "New end"] = "",
            notes: Annotated[Optional[str], "New notes (empty text clears them)"] = None,
            location: Annotated[Optional[str], "New place (empty text clears it)"] = None,
            recurrence: Annotated[Optional[str], "none, daily, weekly, monthly or yearly"] = None,
            recurrence_interval: int = 1, recurrence_weekdays: Optional[list[str]] = None,
            recurrence_until: str = "", recurrence_count: int = 0) -> str:
        """Changes an event of the user (a whole series at once). Only the fields given change."""
        event, error = await self._editable(ctx, event_id)
        if event is None:
            return error
        try:
            if start or end:
                cur_start, cur_end = ical.span(event, self.tz)
                if event.get("allDay"):
                    begin, finish, _ = ical.bounds(start or cur_start.date().isoformat(),
                                                   end or ((cur_end - timedelta(days=1)).date().isoformat() if not start else ""),
                                                   True, self.tz)
                else:
                    begin = ical.parse_moment(start, self.tz)[0] if start else cur_start
                    finish = ical.parse_moment(end, self.tz)[0] if end else begin + (cur_end - cur_start)
                if finish <= begin:
                    raise ValueError("end")
                event["start"] = ical.to_ms(begin)
                event["end"] = ical.to_ms(finish) - (1 if event.get("allDay") else 0)
            if recurrence is not None:
                event["rrule"] = ical.build_rrule(recurrence, recurrence_interval, recurrence_weekdays,
                                                  recurrence_until, recurrence_count, bool(event.get("allDay")),
                                                  self.tz, self._day_names())
            if event.get("rrule") and not event.get("allDay"):
                b, f = ical.span(event, self.tz)
                event["end"] = ical.to_ms(ical.first_occurrence_end(b, f, False, event["rrule"]))
        except ValueError as exc:
            return self._error(exc)
        if title.strip():
            event["title"] = title.strip()[:300]
        if notes is not None:
            event["notes"] = notes.strip()[:4000]
        if location is not None:
            event["location"] = location.strip()[:300]
        event["updatedAt"] = _now_ms()
        await self.store.save(KIND, event["id"], event, ctx.user_id)
        await self._caldav_write(event, ctx.user_id)
        await self.store.save(KIND, event["id"], event, ctx.user_id)
        await self._trigger("calendar.updated", ctx)
        b, _ = ical.span(event, self.tz)
        shown = ical.occurrences([event], b, b + timedelta(days=2), self.tz)[:1]
        return _out({"updated": self._describe(shown[0]) if shown else {"id": event["id"], "title": event["title"]}})

    async def _trigger(self, event: str, ctx: Context) -> None:
        """Calendar-originated automation; automation actions cannot recursively trigger themselves."""
        if self.schedule is not None and not (ctx.provenance or "").startswith("automation:"):
            await self.schedule.trigger(event, ctx.user_id, ctx.profile)

    @tool(confirm=True)
    async def calendar_delete_event(self, ctx: Context, event_id: str) -> str:
        """Removes an event of the user (a whole series at once). Ask the user first."""
        event, error = await self._editable(ctx, event_id)
        if event is None:
            return error
        await self._caldav_write(event, ctx.user_id, remove=True)
        await self.store.delete(KIND, event["id"], ctx.user_id)
        b, _ = ical.span(event, self.tz)
        return _out({"deleted": {"id": event["id"], "title": event.get("title", ""),
                                 "start": self._fmt(b, bool(event.get("allDay")))}})

    @tool(readonly=True)
    async def calendar_sync_status(self, ctx: Context, refresh: Annotated[bool, "Import again right now"] = False) -> str:
        """State of the imports from external calendars into this account."""
        mine = [f for f in self.feeds if f["user"] == ctx.user_id]
        if refresh:
            for f in mine:
                if f["url"]:
                    await self.import_feed(f)
        return _out({"imports": [self.status[f["name"]] for f in mine],
                     "exports": len([x for x in self.exports if x["user"] == ctx.user_id]),
                     "note": T("calendar.export_note")})

    # For hosts (apps' routes, other tools) ----------------------------------------------------------------------

    async def add(self, owner: str, title: str, begin: datetime, finish: datetime, all_day: bool = False,
                  notes: str = "", location: str = "", rule: str = "") -> dict:
        """Saves a new event of owner; finish is exclusive (the midnight after the last day for whole days)."""
        now = _now_ms()
        event = {"id": uuid.uuid4().hex[:12], "title": title.strip()[:300],
                 "start": ical.to_ms(begin), "end": ical.to_ms(finish) - (1 if all_day else 0), "allDay": all_day,
                 "notes": (notes or "").strip()[:4000], "location": (location or "").strip()[:300], "rrule": rule,
                 "source": "", "readOnly": False, "createdAt": now, "updatedAt": now}
        await self.store.save(KIND, event["id"], event, owner)
        await self._caldav_write(event, owner)
        await self.store.save(KIND, event["id"], event, owner)
        return event

    async def occurrences_of(self, owner: str, begin: datetime, end: datetime) -> list[dict]:
        """owner's occurrences overlapping [begin, end[, series expanded (see ical.occurrences)."""
        return ical.occurrences(await self._events(owner), begin, end, self.tz)

    # Import ------------------------------------------------------------------------------------------------------

    async def import_feed(self, feed: dict) -> dict:
        state = self.status[feed["name"]]
        state["last_attempt"] = datetime.now(self.tz).isoformat(timespec="seconds")
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True, proxy=feed["proxy"]) as client:
                r = await client.get(feed["url"])
                r.raise_for_status()
            now = datetime.now(self.tz)
            fresh = await asyncio.to_thread(ical.from_ics, r.content, feed["name"],
                                            now - timedelta(days=self.days_back), now + timedelta(days=self.days_ahead),
                                            self.tz)
            source = f"feed:{feed['name']}"
            current = {e["id"]: e for e in await self.store.list(KIND, feed["user"]) if e.get("source") == source}
            stamp, written = _now_ms(), 0
            for e in fresh:
                old = current.pop(e["id"], None)
                same = old is not None and all(old.get(k) == v for k, v in e.items() if k != "updatedAt")
                if not same:
                    await self.store.save(KIND, e["id"], {**e, "createdAt": (old or {}).get("createdAt") or stamp,
                                                          "updatedAt": stamp}, feed["user"])
                    written += 1
            for event_id in current:
                await self.store.delete(KIND, event_id, feed["user"])
            state.update(last_success=state["last_attempt"], last_error=None, events=len(fresh),
                         changed=written, removed=len(current))
        except Exception as exc:
            message = str(exc).replace(feed["url"], "<link>") if feed["url"] else str(exc)
            state["last_error"] = f"{type(exc).__name__}: {message}"[:300]
            logger.warning("calendar import %s failed: %s", feed["name"], state["last_error"])
        return state

    async def _import_loop(self, feed: dict) -> None:
        await asyncio.sleep(5)
        while True:
            if self.store is not None:
                await self.import_feed(feed)
            await asyncio.sleep(feed["every"] * 60)

    # Routes ------------------------------------------------------------------------------------------------------

    def _caller(self, request: Request) -> str:
        ctx = getattr(request.state, "ctx", None)
        if ctx is None or ctx.anonymous or not ctx.user_id or not self.allowed(ctx):
            raise HTTPException(401, "sign-in required")
        return ctx.user_id

    async def _route_occurrences(self, request: Request, start: str = "", end: str = ""):
        user = self._caller(request)
        try:
            d0 = datetime.fromisoformat(start[:10]).date() if start else datetime.now(self.tz).date()
            d1 = datetime.fromisoformat(end[:10]).date() if end else d0 + timedelta(days=42)
        except ValueError:
            raise HTTPException(400, "dates are YYYY-MM-DD")
        if d1 <= d0 or (d1 - d0).days > 400:
            raise HTTPException(400, "at most 400 days")
        items = ical.occurrences(await self._events(user), ical.midnight(d0, self.tz), ical.midnight(d1, self.tz),
                                 self.tz)
        return {"start": d0.isoformat(), "end": d1.isoformat(), "timezone": self.tz.key, "items": items}

    async def _route_feeds(self, request: Request):
        user = self._caller(request)
        return {"imports": [self.status[f["name"]] for f in self.feeds if f["user"] == user]}

    async def _route_export(self, token: str):
        for x in self.exports:
            if hmac.compare_digest(token.encode(), x["token"].encode()):
                events = await self._events(x["user"])
                return Response(ical.to_ics(events, x["name"], self.tz), media_type="text/calendar; charset=utf-8",
                                headers={"Cache-Control": "private, max-age=300"})
        raise HTTPException(404, "not found")


EXTENSION = Calendar()
