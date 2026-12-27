"""Usage log, for the usage screen of the apps: one line per chat answer, and one per tool call.

Metadata only, never what was said:
- per answer: user, provenance (chat, voice, "miniapp:<id>"…), project, model, tool groups used, token counts,
  duration, time to the first word and whether it failed;
- per tool call (from an answer or a mini-app): user, provenance, group, tool, duration and whether it failed.
Kept in SQLite ([usage] file, 400 days by default); [usage] enabled = false turns it off.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

logger = logging.getLogger("airanis.usage")

MINIAPP = "miniapp"


def miniapp_of(provenance: str) -> str:
    """The mini-app a provenance names ("miniapp:<id>" → id; "miniapp" alone → ""); None when it is not one."""
    head, _, rest = (provenance or "").partition(":")
    return rest if head == MINIAPP else None


def _pct(values: list[int], q: float) -> int | None:
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))]


class Usage:
    def __init__(self, path: str = "data/usage.db", keep_days: int = 400, enabled: bool = True,
                 prices: dict | None = None):
        self.path, self.keep_days, self.enabled = path, keep_days, enabled
        # Per-million-token prices, supplied by the administrator.  They are intentionally configuration, rather than
        # a stale built-in table: providers and personal contracts change often.
        self.prices = prices or {}
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            db = sqlite3.connect(self.path, check_same_thread=False)
            db.execute("""CREATE TABLE IF NOT EXISTS usage (
                ts REAL NOT NULL, user_id TEXT, provenance TEXT, model TEXT, tools TEXT,
                prompt_tokens INTEGER, output_tokens INTEGER, ms INTEGER, ok INTEGER)""")
            columns = {r[1] for r in db.execute("PRAGMA table_info(usage)")}
            for name, kind in (("ttft_ms", "INTEGER"), ("project", "TEXT"), ("cost_micros", "INTEGER")):
                if name not in columns:          # logs written before these were kept
                    db.execute(f"ALTER TABLE usage ADD COLUMN {name} {kind}")
            db.execute("CREATE INDEX IF NOT EXISTS usage_user_ts ON usage(user_id, ts)")
            db.execute("""CREATE TABLE IF NOT EXISTS tool_calls (
                ts REAL NOT NULL, user_id TEXT, provenance TEXT, grp TEXT, tool TEXT, ms INTEGER, ok INTEGER)""")
            db.execute("CREATE INDEX IF NOT EXISTS tool_calls_user_ts ON tool_calls(user_id, ts)")
            old = time.time() - self.keep_days * 86400
            db.execute("DELETE FROM usage WHERE ts < ?", (old,))
            db.execute("DELETE FROM tool_calls WHERE ts < ?", (old,))
            db.commit()
            self._conn = db
        return self._conn

    def cost(self, model: str, prompt_tokens: int, output_tokens: int) -> int:
        """Estimated cost in millionths of the configured currency (usually EUR or USD); zero if unknown."""
        spec = self.prices.get(model) or self.prices.get("*") or {}
        try:
            inp = float(spec.get("input_per_million", 0))
            out = float(spec.get("output_per_million", inp))
            return max(0, round((max(0, int(prompt_tokens)) * inp + max(0, int(output_tokens)) * out)))
        except (AttributeError, TypeError, ValueError):
            return 0

    def budget(self, user_id: str, model: str, prompt_tokens: int, max_output_tokens: int,
               daily_limit: int = 0, monthly_limit: int = 0) -> dict:
        """Whether the conservative upper bound for a remote request still fits its configured caps.

        Limits and returned amounts are micros of the configured currency.  A price is required: an unknown model is
        not guessed and therefore remains usable, with an explicit `estimated` value of zero.
        """
        estimated = self.cost(model, prompt_tokens, max_output_tokens)
        if not estimated or not (daily_limit or monthly_limit) or not user_id:
            return {"allowed": True, "estimated": estimated}
        now = time.time()
        day = now - 86400
        month = now - 31 * 86400
        with self._lock:
            db = self._db()
            daily = db.execute("SELECT COALESCE(SUM(cost_micros), 0) FROM usage WHERE user_id = ? AND ts >= ?", (user_id, day)).fetchone()[0]
            monthly = db.execute("SELECT COALESCE(SUM(cost_micros), 0) FROM usage WHERE user_id = ? AND ts >= ?", (user_id, month)).fetchone()[0]
        blocked = (daily_limit and daily + estimated > daily_limit) or (monthly_limit and monthly + estimated > monthly_limit)
        return {"allowed": not blocked, "estimated": estimated, "daily": daily, "monthly": monthly,
                "daily_limit": daily_limit, "monthly_limit": monthly_limit}

    def record(self, user_id: str, provenance: str, model: str, tools: list[str], prompt_tokens: int,
               output_tokens: int, ms: int, ok: bool, ttft_ms: int | None = None, project: str = "") -> None:
        if not self.enabled or not user_id:
            return
        try:
            with self._lock:
                db = self._db()
                cost = self.cost(model, prompt_tokens, output_tokens)
                db.execute("INSERT INTO usage (ts, user_id, provenance, model, tools, prompt_tokens, output_tokens, ms, ok, "
                           "ttft_ms, project, cost_micros) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                           (time.time(), user_id, provenance[:80], model[:80], ",".join(tools)[:500],
                            int(prompt_tokens), int(output_tokens), int(ms), 1 if ok else 0,
                            None if ttft_ms is None else int(ttft_ms), (project or "")[:80], cost))
                db.commit()
        except sqlite3.Error as exc:
            logger.warning("usage not recorded: %s", exc)

    def record_tool(self, user_id: str, provenance: str, group: str, tool: str, ms: int, ok: bool) -> None:
        if not self.enabled or not user_id:
            return
        try:
            with self._lock:
                db = self._db()
                db.execute("INSERT INTO tool_calls VALUES (?,?,?,?,?,?,?)",
                           (time.time(), user_id, (provenance or "")[:80], group[:80], tool[:120], int(ms), 1 if ok else 0))
                db.commit()
        except sqlite3.Error as exc:
            logger.warning("tool call not recorded: %s", exc)

    def summary(self, user_id: str | None, days: int = 30, groups: list[str] | None = None) -> dict:
        """Totals, by day, model, project, origin, mini-app and tool; user_id None: everybody (admins).
        groups: the tool groups that exist, to list those never called over the period."""
        days = max(1, min(int(days), self.keep_days))
        since = time.time() - days * 86400
        where, args = ("ts >= ?", [since]) if user_id is None else ("ts >= ? AND user_id = ?", [since, user_id])
        with self._lock:
            db = self._db()
            rows = db.execute(f"SELECT ts, user_id, provenance, model, tools, prompt_tokens, output_tokens, ms, ok, ttft_ms, "
                f"project, cost_micros FROM usage WHERE {where}", args).fetchall()
            calls = db.execute(f"SELECT ts, user_id, provenance, grp, tool, ms, ok FROM tool_calls WHERE {where}",
                               args).fetchall()

        def bucket() -> dict:
            return {"answers": 0, "prompt_tokens": 0, "output_tokens": 0, "cost_micros": 0, "seconds": 0.0, "failed": 0}

        def add(b: dict, r) -> None:
            b["answers"] += 1
            b["prompt_tokens"] += r[5] or 0
            b["output_tokens"] += r[6] or 0
            b["cost_micros"] += r[11] or 0
            b["seconds"] = round(b["seconds"] + (r[7] or 0) / 1000, 1)
            b["failed"] += 0 if r[8] else 1

        def day_of(ts: float) -> str:
            return datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%Y-%m-%d")

        total, daily, models, tools, provenances, users, projects = bucket(), {}, {}, {}, {}, {}, {}
        miniapps: dict[str, dict] = {}
        ttfts, durations = [], []
        for r in rows:
            add(total, r)
            add(daily.setdefault(day_of(r[0]), bucket()), r)
            add(models.setdefault(r[3] or "?", bucket()), r)
            add(provenances.setdefault(r[2] or "chat", bucket()), r)
            add(projects.setdefault(r[10] or "", bucket()), r)
            if user_id is None:
                u = users.setdefault(r[1] or "?", {**bucket(), "last": 0})
                add(u, r)
                u["last"] = max(u["last"], round(r[0]))
            app = miniapp_of(r[2])
            if app is not None:
                add(miniapps.setdefault(app, {**bucket(), "tool_calls": 0}), r)
            for t in filter(None, (r[4] or "").split(",")):
                tools[t] = tools.get(t, 0) + 1
            if r[8] and r[9] is not None:
                ttfts.append(r[9])
            if r[8]:
                durations.append(r[7] or 0)

        stats: dict[tuple[str, str], dict] = {}
        by_group: dict[str, dict] = {}
        times: dict[tuple[str, str], list[int]] = {}
        call_days: dict[str, int] = {}
        for ts, _, prov, grp, tool, ms, ok in calls:
            s = stats.setdefault((grp, tool), {"group": grp, "tool": tool, "calls": 0, "failed": 0, "last": 0.0})
            s["calls"] += 1
            s["failed"] += 0 if ok else 1
            s["last"] = max(s["last"], ts)
            times.setdefault((grp, tool), []).append(ms or 0)
            g = by_group.setdefault(grp, {"name": grp, "calls": 0, "failed": 0})
            g["calls"] += 1
            g["failed"] += 0 if ok else 1
            call_days[day_of(ts)] = call_days.get(day_of(ts), 0) + 1
            app = miniapp_of(prov)
            if app is not None:
                miniapps.setdefault(app, {**bucket(), "tool_calls": 0})["tool_calls"] += 1
        for key, s in stats.items():
            ms = times[key]
            s["avg_ms"] = int(sum(ms) / len(ms))
            s["p95_ms"] = _pct(ms, 0.95)
            s["last"] = round(s["last"])

        total["tool_calls"] = len(calls)
        total["tool_failed"] = sum(1 for c in calls if not c[6])
        total["avg_ms"] = int(sum(durations) / len(durations)) if durations else None
        total["avg_ttft_ms"] = int(sum(ttfts) / len(ttfts)) if ttfts else None
        total["p90_ttft_ms"] = _pct(ttfts, 0.9)

        def ranked(d: dict) -> list[dict]:
            return [{"name": k, **v} for k, v in sorted(d.items(), key=lambda kv: -kv[1]["answers"])]
        days_list = sorted(set(daily) | set(call_days))
        out = {"days": days, "total": total,
               "daily": [{"day": k, **daily.get(k, bucket()), "tool_calls": call_days.get(k, 0)} for k in days_list],
               "models": ranked(models), "provenances": ranked(provenances), "projects": ranked(projects),
               "miniapps": sorted(({"name": k, **v} for k, v in miniapps.items()),
                                  key=lambda m: -(m["answers"] + m["tool_calls"])),
               "tools": [{"name": k, "calls": v} for k, v in sorted(tools.items(), key=lambda kv: -kv[1])],
               "tool_stats": sorted(stats.values(), key=lambda s: -s["calls"]),
               "groups": sorted(by_group.values(), key=lambda g: -g["calls"])}
        if groups is not None:
            used = set(by_group) | set(tools)
            out["unused_groups"] = sorted(g for g in groups if g not in used)
        if user_id is None:
            out["users"] = ranked(users)
        return out
