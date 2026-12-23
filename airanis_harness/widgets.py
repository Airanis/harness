"""Widgets: a way of showing a result that the apps know (a table, a chart, a tablature…), which any tool can give.

A tool puts a widget in its answer (airanis_mcp: self.widget(type, data, title, text)):

    [AIRANIS_WIDGET]{"type": "chart", "title": "Runs in May", "data": {…}, "text": "12 runs, 84 km"}

The harness takes it out of what the model reads (the model gets "text", a short summary the tool wrote, and is told
the widget is shown), sends it to the app ({"widget": {...}} in the chat stream, kept with the turn, returned by
POST /tool_call) and the app draws it under the answer, or in a mini-app's screen. The same widget can therefore be
made by several servers and shown in the chat or in a mini-app without code in either.

Types the apps draw (data), also in SCHEMAS (given to the model when a mini-app asks it for one, see ask.py):
  table      {"columns": [str], "rows": [[str | number]]}
  chart      {"kind": "line" | "bar", "labels": [str], "series": [{"name": str, "values": [number | null],
              "color": "#rrggbb"}], "unit": str, "invert": bool}   (null: no value there; color: optional;
              invert: largest values at the bottom, a depth)
  stats      {"items": [{"label": str, "value": str | number, "unit": str, "hint": str}]}
  list       {"items": [{"title": str, "subtitle": str, "url": str, "prompt": str, "open": page, "check": bool, "todo": bool}]}
              touched: open shows a page, prompt is written in the chat, url is opened; check: a green check (done);
              todo: an amber clock (kept for later)
  map        {"points": [{"lat": number, "lon": number, "label": str, "detail": str, "open": page}], "line": bool,
              "tiles": url template with {z} {x} {y}, "attribution": str}   with tiles, a map to move and zoom (full
              screen on demand), a point touched shows its detail, its bubble opens its page; without, points to scale
  tablature  {"tuning": ["E", "A", "D", "G", "B", "E"] (low to high), "notes": [{"t": column, "s": string (0 = low),
              "f": fret}], "bars": [column, …], "chords": [{"t": column, "name": str}], "tempo": number, "capo": number}
              (a tempo offers a metronome under the tab)
  metronome  {"bpm": number, "beats": number, "subdivision": 1-4, "accent": bool, "controls": bool}   sounds on the
              device; controls: the beats (2-7) and the subdivision can be changed there
  tuner      {"tunings": [{"label": str, "notes": [midi], "transpose": number}], "a4": number}   a tuner listening on
              the device (its microphone, or a USB audio interface): the note heard, how far off, the string to tune
  recorder   {"id": str, "actions": [{"label": str, "tool": "group.tool", "args": {…}, "fields": [field]}], "hint": str}
              records takes on the device (kept there under id; a USB interface when one is plugged in); each action
              sends the take to a tool as its file ("files") and keeps the result with the take; fields as a mini-app's
              actions
  markdown   {"text": str, "image": url, "wide": bool}   (image: shown above the text, a book's cover…, opened full
              screen when touched; wide: across the width, a map…)
  gallery    {"items": [{"image": url, "title": str, "subtitle": str, "url": str, "video": bool, "prompt": str,
              "open": page, "detail": {"text": markdown, "link": url, "link_label": str}}]}   pictures (or videos:
              video true, image = their thumbnail) in a grid; touched like a list, or with "detail" its sheet: the
              picture big (full screen when touched), the text, a button to the link (a video's player…)
  mosaic     {"frames": [{"image": url, "t": seconds, "label": str, "url": str, "prompt": str}], "columns": 2-6}
              pictures of a video at their times (a contact sheet), in a grid with the time on each; touched: url is
              opened (the video at that time), else prompt, else the picture full screen. (McpService.mosaic)
  file       {"items": [{"title": str, "filename": str, "type": mime, "attachment": id | "url": "/api/…"}]}   files made by a tool called
              from a mini-app (the person's creations): a sound or a video plays in place, another opens in its app
  dictation  {"segments": [{"say": str, "show": str}], "rate": number, "repeat": bool, "done": str}   pieces read aloud
              one at a time with the person's own voice (a dictation, a spelling list), Previous / Again / Next
  artifact   {"id": str, "type": "html" | "svg" | "mermaid" | "markdown" | "code", "version": number, "lines": number}
              a card that opens the artifact (builtin/artifacts.py: the store's "artifact" entity) with its versions
A page ("open"): {"title": str, "tool": "group.tool", "args": {…}} (or "blocks" as a mini-app's), with "chat":
{"title", "context", "tools"} to talk about what it shows; the apps draw it as a mini-app's page.
URLs starting with "/" are paths of the gateway: the apps load them with the person's sign-in. A picture can also be
inline, "data:image/jpeg;base64,…" (a tool with no address to serve it from).
An app shows a type it does not know as text: a new type never breaks an older app.
"""
from __future__ import annotations

import json
import re
import uuid

WIDGET_MARK = "[AIRANIS_WIDGET]"
MAX_BYTES = 256 * 1024
TYPE = re.compile(r"[a-z][a-z0-9_]{0,29}")

SCHEMAS = {
    "table": '{"columns": [str], "rows": [[str | number]]}',
    "chart": '{"kind": "line" | "bar", "labels": [str], "series": [{"name": str, "values": [number | null]}], "unit": str, '
             '"views": [{"label": str, "labels": [str], "series": [...]}] (optional: chips switch between views)}',
    "stats": '{"items": [{"label": str, "value": str | number, "unit": str, "hint": str}]}',
    "list": '{"items": [{"title": str, "subtitle": str, "url": str}]}',
    "map": '{"points": [{"lat": number, "lon": number, "label": str, "detail": str}], "line": bool}',
    "gallery": '{"items": [{"image": url, "title": str, "subtitle": str, "url": str}]}',
    "markdown": '{"text": str}',
}


def make(kind: str, data, title: str = "") -> dict | None:
    """A widget for the apps from a type and its data, or None when they cannot be one."""
    if not TYPE.fullmatch(kind or "") or not isinstance(data, dict) or len(json.dumps(data)) > MAX_BYTES:
        return None
    return {"id": uuid.uuid4().hex[:12], "type": kind, "title": str(title or "")[:200], "data": data}


def from_answer(kind: str, text: str, title: str = "") -> dict | None:
    """The [kind] widget a model wrote as JSON in its answer (the data alone, or {"data": …}), or None."""
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            found, _ = decoder.raw_decode(text[i:])
        except ValueError:
            continue
        if isinstance(found, dict) and isinstance(found.get("data"), dict) and set(found) <= {"type", "title", "data", "text"}:
            found = found["data"]
        return make(kind, found, title)
    return None


def extract(text: str) -> tuple[str, list[dict]]:
    """Widgets in a tool's answer: (text for the model, widgets for the app). A malformed one is dropped."""
    if WIDGET_MARK not in text:
        return text, []
    from .texts import T
    out, widgets, rest = [], [], text
    decoder = json.JSONDecoder()
    while WIDGET_MARK in rest:
        before, _, after = rest.partition(WIDGET_MARK)
        out.append(before)
        try:
            info, end = decoder.raw_decode(after)
            rest = after[end:]
        except ValueError:
            rest = after
            continue
        kind = str(info.get("type") or "") if isinstance(info, dict) else ""
        w = make(kind, info.get("data"), info.get("title")) if isinstance(info, dict) else None
        if w is None:
            continue
        title = w["title"]
        widgets.append(w)
        summary = str(info.get("text") or "").strip()[:4000]
        out.append((summary + "\n" if summary else "") + T("widgets.shown", title=title or kind))
    out.append(rest)
    return "".join(out).strip(), widgets
