"""Actions on the phone the person is using: open an app, a timer, the flashlight, the volume, a call or a text
message made ready (the person presses call or send), directions in the maps app, a settings panel, the camera, a home screen
widget (described by blocks the app draws itself, HomeWidgets.kt, never code).

The tool does not act: it returns {"airanis_device": {...}, "text": ...} (tools.device_action); the harness sends
the action to the app as a "device" event and only the Android app runs it, on the phone, with no other service.
Contacts are looked up on the phone, never sent here. From anything but the Android app (provenance android, voice,
capture) the tool says the action only works there. Children (profile child) only get what stays on the phone:
timer, flashlight, volume. Alarms are reminders (builtin/reminders.py, alarm=true).
"""
from __future__ import annotations

import json
from datetime import date
from typing import Annotated, Literal

from ..extensions import Context, Extension, tool
from ..texts import T
from ..tools import DEVICE

APP_PROVENANCES = ("android", "voice", "capture")
CHILD = frozenset({"timer", "flashlight", "volume"})
PANELS = ("wifi", "bluetooth", "internet", "sound", "nfc", "battery", "location", "display", "do_not_disturb",
          "airplane_mode")


MAX_BLOCKS = 8
# The blocks of a home screen widget: {type: {field: (kind, needed)}}. The app checks them again.
BLOCKS = {
    "text": {"text": ("text", True)},
    "tasks": {"category": ("text", False), "max": ("number", False)},
    "calendar": {"days": ("number", False), "max": ("number", False)},
    "reminders": {"max": ("number", False)},
    "note": {"note": ("text", True)},
    "weather": {"place": ("text", True), "days": ("number", False)},
    "countdown": {"date": ("date", True), "label": ("text", True)},
    "button": {"label": ("text", True), "action": ("action", True), "prompt": ("text", False)},
}
WIDGET_ACTIONS = ("chat", "assistant", "tasks", "calendar", "notes")


def widget_blocks(raw) -> list[dict]:
    """The blocks, cleaned; ValueError says what is wrong, for the model."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_BLOCKS:
        raise ValueError(f"blocks: 1 to {MAX_BLOCKS}")
    blocks = []
    for i, b in enumerate(raw, 1):
        kind = b.get("type") if isinstance(b, dict) else None
        if not isinstance(kind, str) or kind not in BLOCKS:
            raise ValueError(f"block {i}: type {'|'.join(BLOCKS)}")
        out = {"type": kind}
        for key, (sort, needed) in BLOCKS[kind].items():
            value = b.get(key)
            if value is None or str(value).strip() == "":
                if needed:
                    raise ValueError(f"block {i} ({kind}): {key} missing")
                continue
            if sort == "number":
                try:
                    out[key] = max(1, min(31, int(value)))
                except (TypeError, ValueError, OverflowError):
                    raise ValueError(f"block {i} ({kind}): {key} is a number") from None
                continue
            value = str(value).strip()[:500]
            if sort == "date":
                try:
                    value = date.fromisoformat(value).isoformat()
                except ValueError:
                    raise ValueError(f"block {i} ({kind}): {key} YYYY-MM-DD") from None
            if sort == "action" and value not in WIDGET_ACTIONS:
                raise ValueError(f"block {i} ({kind}): {key} {'|'.join(WIDGET_ACTIONS)}")
            out[key] = value
        blocks.append(out)
    return blocks


class Phone(Extension):
    group = "phone"
    category = "general"
    label = "Phone"
    description = "Actions on this phone: open an app, timer, flashlight, volume, call or text made ready, directions, settings, camera, home screen widgets."
    hint = ("Phone actions: call the tool, then say in one sentence what happens on the phone. A call or a text is only "
            "made ready: the person presses call or send. Never say it was done without calling the tool.")
    profiles = frozenset({"user", "child"})

    def _act(self, ctx: Context, action: dict, done: str) -> str:
        if not any(ctx.provenance.startswith(p) for p in APP_PROVENANCES):
            return T("phone.not_here")
        if ctx.profile == "child" and action["type"] not in CHILD:
            return T("phone.ask_a_parent")
        return json.dumps({DEVICE: action, "text": done}, ensure_ascii=False)

    @tool
    async def open_app(self, ctx: Context, name: Annotated[str, "The app's name as shown on the phone"]) -> str:
        """Opens an app of the phone by its name."""
        return self._act(ctx, {"type": "app", "name": name.strip()[:80]}, T("phone.app", name=name.strip()))

    @tool
    async def timer(self, ctx: Context, seconds: Annotated[int, "Length in seconds"],
                    label: Annotated[str, "What it is for"] = "") -> str:
        """Starts a countdown timer in the phone's clock app."""
        seconds = max(1, min(int(seconds), 24 * 3600))
        return self._act(ctx, {"type": "timer", "seconds": seconds, "label": label[:60]}, T("phone.timer", minutes=f"{seconds / 60:g}"))

    @tool
    async def flashlight(self, ctx: Context, on: Annotated[bool, "true: on, false: off"] = True) -> str:
        """Turns the flashlight on or off."""
        return self._act(ctx, {"type": "flashlight", "on": bool(on)}, T("phone.flashlight_on" if on else "phone.flashlight_off"))

    @tool
    async def volume(self, ctx: Context, level: Annotated[str, "0 to 100, or up, down, mute"]) -> str:
        """Sets the media volume."""
        level = str(level).strip().lower()
        if level not in ("up", "down", "mute"):
            try:
                level = str(max(0, min(100, int(float(level.rstrip("%"))))))
            except ValueError:
                return T("phone.bad_volume")
        return self._act(ctx, {"type": "volume", "level": level}, T("phone.volume"))

    @tool(name="call")                       # not a method named call: Extension.call runs the tools
    async def dial(self, ctx: Context, contact: Annotated[str, "A contact's name, looked up on the phone"] = "",
                   number: Annotated[str, "Or a phone number"] = "") -> str:
        """Makes a call ready: the number is dialled, the person presses call."""
        if not (contact.strip() or number.strip()):
            return T("phone.who")
        return self._act(ctx, {"type": "call", "contact": contact.strip()[:80], "number": number.strip()[:30]}, T("phone.call"))

    @tool
    async def text_message(self, ctx: Context, text: Annotated[str, "The message"],
                           contact: Annotated[str, "A contact's name, looked up on the phone"] = "",
                           number: Annotated[str, "Or a phone number"] = "") -> str:
        """Makes a text message (SMS) ready: the person reads it again and sends it."""
        if not (contact.strip() or number.strip()):
            return T("phone.who")
        return self._act(ctx, {"type": "sms", "contact": contact.strip()[:80], "number": number.strip()[:30],
                               "text": text[:1000]}, T("phone.sms"))

    @tool
    async def directions(self, ctx: Context, destination: Annotated[str, "Address or place"],
                         mode: Annotated[Literal["driving", "walking", "cycling", "transit"], "How to go"] = "driving") -> str:
        """Opens directions to a place in the phone's maps app."""
        return self._act(ctx, {"type": "directions", "destination": destination.strip()[:200], "mode": mode},
                         T("phone.directions", destination=destination.strip()))

    @tool
    async def settings_panel(self, ctx: Context, panel: Annotated[Literal["wifi", "bluetooth", "internet", "sound", "nfc", "battery", "location", "display",
                                                       "do_not_disturb", "airplane_mode"], "Which panel"]) -> str:
        """Opens a settings panel for the person to switch it (Android lets no app switch Wi-Fi or Bluetooth itself)."""
        return self._act(ctx, {"type": "settings", "panel": panel if panel in PANELS else ""}, T("phone.settings"))

    @tool
    async def camera(self, ctx: Context, mode: Annotated[Literal["photo", "video", "selfie"], "What to take"] = "photo") -> str:
        """Opens the camera."""
        return self._act(ctx, {"type": "camera", "mode": mode}, T("phone.camera"))

    @tool
    async def home_widget(self, ctx: Context, title: Annotated[str, "Short title; the same title replaces that widget"],
                          blocks: Annotated[list[dict], "1 to 8 blocks, in order: {type: text, text}; {type: tasks, category?, max?}; {type: calendar, days?, max?}; "
                                            "{type: reminders, max?}; {type: note, note: its title}; {type: weather, place, days?}; {type: countdown, date: YYYY-MM-DD, label}; "
                                            "{type: button, label, action: chat|assistant|tasks|calendar|notes, prompt?: what the chat opens with}"]) -> str:
        """Makes a widget for the home screen of the Android phone, from ready-made blocks the app keeps up to date. To
        change one, give it again whole with the same title. Nothing private in it: others see the screen."""
        if ctx.provenance.endswith(":ios"):
            return T("phone.widget_android")
        title = title.strip()[:60]
        try:
            if not title:
                raise ValueError("title missing")
            checked = widget_blocks(blocks)
        except ValueError as exc:
            return T("phone.widget_bad", reason=str(exc))
        return self._act(ctx, {"type": "widget", "title": title, "blocks": checked}, T("phone.widget", title=title))


EXTENSION = Phone()
