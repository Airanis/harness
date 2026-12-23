"""Example extension: date and time. Copy this file to start a real extension.

Enable it with `[extensions] enabled = ["clock_extension"]` and `path = ["examples"]` in harness.toml.
"""
import re
from datetime import datetime
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from airanis_harness import Context, Extension, Host, tool


class Clock(Extension):
    group = "clock"
    category = "general"
    label = "Clock"
    description = "Current date and time, anywhere."
    hint = "Use the clock tools instead of guessing the date or time."
    profiles = frozenset({"user", "child"})   # also offered to child profiles
    anonymous = True                              # harmless: usable without a token
    default_zone = "UTC"
    # Activated by itself when the user asks for the time, even if the client did not enable it.
    request_re = re.compile(r"\b(what time|what day|today's date|quelle heure|quel jour)\b", re.IGNORECASE)

    def setup(self, host: Host) -> None:
        # host.config is the [extensions.clock] table of harness.toml.
        self.default_zone = host.config.get("timezone", "UTC")

    @tool
    def now(self, timezone: Annotated[str, "IANA time zone, e.g. Europe/Paris; empty for the default"] = "") -> str:
        """Current date and time in a time zone."""
        try:
            zone = ZoneInfo(timezone or self.default_zone)
        except (ZoneInfoNotFoundError, ValueError):
            return f"Unknown time zone {timezone!r}."
        return datetime.now(zone).strftime(f"%A %d %B %Y, %H:%M ({zone.key})")

    @tool
    def whoami(self, ctx: Context) -> str:
        """Which account is talking (shows how a tool receives the caller's context)."""
        return "anonymous" if ctx.anonymous else (ctx.user_id or "service")


EXTENSION = Clock()
