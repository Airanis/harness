"""Calendar arithmetic shared by the calendar extension and its hosts: events, recurrences, iCalendar in and out.

An event is a document of kind "event":

    {id, title, start, end, allDay, notes, location, rrule, person, source, readOnly, createdAt, updatedAt}

- start/end are milliseconds since the epoch. A whole-day event starts at local midnight and ends one millisecond
  before the midnight that follows its last day (what the apps write).
- rrule is an iCalendar RRULE without the "RRULE:" prefix ("FREQ=WEEKLY;BYDAY=MO"), or empty. start/end are those
  of the first occurrence; occurrences keep the same local time across daylight saving changes.
- source is empty for the account's own events; "feed:<name>" for events imported from an external calendar, which
  are read-only and replaced at each import.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

logger = logging.getLogger("airanis.calendar")
DAY_MS = 86_400_000
WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
_ENGLISH_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def to_ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def from_ms(ms: int | float, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(int(ms) / 1000, tz)


def midnight(day: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=tz)


def parse_moment(value: str, tz: ZoneInfo, now: datetime | None = None) -> tuple[datetime, bool]:
    """(instant, date only) from YYYY-MM-DD, YYYY-MM-DDTHH:MM (local time unless it says its zone), today,
    tomorrow or now."""
    text = (value or "").strip()
    now = now or datetime.now(tz)
    word = text.lower()
    if word == "now":
        return now, False
    if word in ("today", "tomorrow", "yesterday"):
        return midnight(now.date() + timedelta(days={"today": 0, "tomorrow": 1, "yesterday": -1}[word]), tz), True
    if len(text) == 10:
        return midnight(date.fromisoformat(text), tz), True
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return (moment.replace(tzinfo=tz) if moment.tzinfo is None else moment.astimezone(tz)), False


def bounds(start: str, end: str, all_day: bool, tz: ZoneInfo) -> tuple[datetime, datetime, bool]:
    """Start and exclusive end of an event given as text; a whole-day end names the last day, included."""
    begin, date_only = parse_moment(start, tz)
    all_day = all_day or date_only
    if all_day:
        begin = midnight(begin.date(), tz)
    if end:
        finish, end_date_only = parse_moment(end, tz)
        if all_day:
            finish = midnight(finish.date() + timedelta(days=1), tz)
    else:
        finish = midnight(begin.date() + timedelta(days=1), tz) if all_day else begin + timedelta(hours=1)
    if finish <= begin:
        raise ValueError("end")
    return begin, finish, all_day


def first_occurrence_end(begin: datetime, finish: datetime, all_day: bool, rule: str) -> datetime:
    """A timed occurrence of a series lasts less than a day: when the end given is a later day (the date of the
    second occurrence, or of the end of the series), keep its time on the first day."""
    if not rule or all_day or finish - begin < timedelta(hours=24):
        return finish
    fin = begin.replace(hour=finish.hour, minute=finish.minute, second=0, microsecond=0)
    return fin if fin > begin else begin + timedelta(hours=1)


def weekday_code(name: str, local_names: list[str] = ()) -> str | None:
    key = (name or "").strip().lower()
    if key.upper() in WEEKDAYS:
        return key.upper()
    for names in (_ENGLISH_DAYS, [n.strip().lower() for n in local_names]):
        if key in names:
            return WEEKDAYS[names.index(key)]
        if len(key) >= 3:
            for i, n in enumerate(names[:7]):
                if n.startswith(key):
                    return WEEKDAYS[i]
    return None


def build_rrule(frequency: str, interval: int = 1, weekdays: list[str] | None = None, until: str = "",
                count: int = 0, all_day: bool = False, tz: ZoneInfo = ZoneInfo("UTC"),
                local_day_names: list[str] = ()) -> str:
    """An RRULE from plain parameters. Raises ValueError naming the faulty parameter."""
    frequency = (frequency or "").strip().upper()
    if frequency in ("", "NONE", "NO"):
        return ""
    if frequency not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        raise ValueError("recurrence")
    if not 1 <= interval <= 365:
        raise ValueError("recurrence_interval")
    if not 0 <= count <= 1000:
        raise ValueError("recurrence_count")
    if until and count:
        raise ValueError("recurrence_until")
    parts = [f"FREQ={frequency}"] + ([f"INTERVAL={interval}"] if interval != 1 else [])
    if weekdays:
        if frequency != "WEEKLY":
            raise ValueError("recurrence_weekdays")
        codes = []
        for name in weekdays:
            code = weekday_code(str(name), local_day_names)
            if code is None:
                raise ValueError("recurrence_weekdays")
            if code not in codes:
                codes.append(code)
        parts.append("BYDAY=" + ",".join(codes))
    if until:
        last, date_only = parse_moment(until, tz)
        if all_day:
            parts.append(f"UNTIL={last:%Y%m%d}")
        else:
            if date_only:
                last = last.replace(hour=23, minute=59, second=59)
            parts.append("UNTIL=" + last.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    if count:
        parts.append(f"COUNT={count}")
    return ";".join(parts)


def span(event: dict, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Start and exclusive end of an event's first occurrence."""
    start = from_ms(event.get("start") or 0, tz)
    end_ms = event.get("end") or 0
    if event.get("allDay"):
        start = midnight(start.date(), tz)
        last = from_ms(end_ms, tz).date() if end_ms and end_ms > event.get("start", 0) else start.date()
        return start, midnight(last + timedelta(days=1), tz)
    end = from_ms(end_ms, tz) if end_ms and end_ms > (event.get("start") or 0) else start
    return start, end


def occurrences(events: list[dict], begin: datetime, end: datetime, tz: ZoneInfo, limit: int = 2000) -> list[dict]:
    """Occurrences overlapping [begin, end[, series expanded, sorted by start."""
    out = []
    for e in events:
        if not e.get("start"):
            continue
        start, finish = span(e, tz)
        duration = finish - start
        starts = [start]
        rule = (e.get("rrule") or "").strip()
        if rule:
            try:
                rr = rrulestr(rule if rule.upper().startswith("RRULE:") else f"RRULE:{rule}", dtstart=start,
                              ignoretz=False)
                starts = rr.between(begin - duration - timedelta(seconds=1), end, inc=True)[:500]
            except Exception as exc:   # unreadable rule: the first occurrence only
                logger.warning("event %s: unreadable recurrence (%s)", e.get("id"), exc)
        for s in starts:
            s = s.astimezone(tz)
            if e.get("allDay"):
                s = midnight(s.date(), tz)
            f = (midnight(s.date() + duration_days(duration), tz) if e.get("allDay") else s + duration)
            if s < end and (f > begin if f > s else s >= begin):
                out.append({
                    "id": f"{e['id']}@{s.date().isoformat()}" if rule else str(e.get("id")),
                    "eventId": e.get("id"),
                    "title": e.get("title") or "",
                    "start": s.isoformat(timespec="minutes"),
                    "end": f.isoformat(timespec="minutes") if f > s else None,
                    "allDay": bool(e.get("allDay")),
                    "location": e.get("location") or "",
                    "notes": (e.get("notes") or "")[:2000],
                    "source": e.get("source") or "",
                    "readOnly": bool(e.get("readOnly")),
                    "recurrent": bool(rule),
                })
        if len(out) >= limit:
            break
    return sorted(out, key=lambda o: (o["start"], not o["allDay"], o["title"]))[:limit]


def duration_days(duration: timedelta) -> timedelta:
    return timedelta(days=max(1, round(duration.total_seconds() / 86400)))


# iCalendar ---------------------------------------------------------------------------------------------------------

def to_ics(events: list[dict], name: str, tz: ZoneInfo, domain: str = "airanis") -> bytes:
    """An iCalendar feed of the account's own events (imported ones are left out: they would come back twice)."""
    from icalendar import Calendar, Event as VEvent, vRecur

    cal = Calendar()
    cal.add("prodid", "-//Airanis//Calendar//EN")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", name)
    cal.add("x-wr-timezone", tz.key)
    for e in events:
        if e.get("source") or not e.get("start"):
            continue
        start, finish = span(e, tz)
        v = VEvent()
        v.add("uid", f"{e['id']}@{domain}")
        v.add("summary", e.get("title") or "")
        if e.get("allDay"):
            v.add("dtstart", start.date())
            v.add("dtend", finish.date())
        else:
            v.add("dtstart", start)
            v.add("dtend", finish if finish > start else start + timedelta(minutes=30))
        if e.get("location"):
            v.add("location", e["location"])
        if e.get("notes"):
            v.add("description", e["notes"])
        if e.get("rrule"):
            v.add("rrule", vRecur.from_ical(e["rrule"].removeprefix("RRULE:")))
        stamp = datetime.fromtimestamp(int(e.get("updatedAt") or e.get("createdAt") or 0) / 1000, timezone.utc)
        v.add("dtstamp", stamp)
        v.add("last-modified", stamp)
        cal.add_component(v)
    return cal.to_ical()


def from_ics(data: bytes | str, feed: str, begin: datetime, end: datetime, tz: ZoneInfo) -> list[dict]:
    """Occurrences of an iCalendar feed in [begin, end[, as read-only events with ids stable across imports."""
    import icalendar
    import recurring_ical_events

    cal = icalendar.Calendar.from_ical(data)
    out: dict[str, dict] = {}
    for comp in recurring_ical_events.of(cal).between(begin, end):
        if comp.name != "VEVENT":
            continue
        raw_start = comp.decoded("DTSTART")
        all_day = not isinstance(raw_start, datetime)
        raw_end = comp.decoded("DTEND") if comp.get("DTEND") else None
        if all_day:
            first = raw_start
            last = (raw_end - timedelta(days=1)) if isinstance(raw_end, date) and raw_end > raw_start else raw_start
            start, finish = midnight(first, tz), midnight(last + timedelta(days=1), tz) - timedelta(milliseconds=1)
        else:
            start = raw_start if raw_start.tzinfo else raw_start.replace(tzinfo=tz)
            finish = raw_end if isinstance(raw_end, datetime) else start
            finish = finish if finish.tzinfo else finish.replace(tzinfo=tz)
        uid = str(comp.get("UID", "")) or str(comp.get("SUMMARY", ""))
        key = hashlib.sha1(f"{uid}#{start.isoformat()}".encode()).hexdigest()[:16]
        event_id = f"feed-{feed}-{key}"
        stamp = comp.decoded("LAST-MODIFIED") if comp.get("LAST-MODIFIED") else None
        out[event_id] = {
            "id": event_id, "title": str(comp.get("SUMMARY", "")),
            "start": to_ms(start), "end": to_ms(finish), "allDay": all_day,
            "notes": str(comp.get("DESCRIPTION", ""))[:4000], "location": str(comp.get("LOCATION", ""))[:300],
            "rrule": "", "source": f"feed:{feed}", "readOnly": True,
            "updatedAt": to_ms(stamp) if isinstance(stamp, datetime) else 0,
        }
    return list(out.values())
