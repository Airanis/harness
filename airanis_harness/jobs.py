"""Work in progress: every tool call of an account, and the long jobs MCP servers run in the background.

A job is {id, user, group, tool, label (group · title), title (what the tool does, in words), subject (what it is
about: a short argument), groupLabel, fields ([label, value] of the arguments), status: running|done|failed, progress: 0..1|null, message, result,
results (files or links found in the result, see results_pattern), conversation, meta (what the caller adds, e.g.
{"temporary": true}), startedAt, updatedAt, follow?}. The apps list them (GET /jobs) even when the chat that started them was closed.

Long jobs, the generic convention. A tool that starts work it cannot finish in time answers at once with a line

    [AIRANIS_JOB]{"id": "<job id on the server>", "title": "Video of the cat", "hours": 8}

(airanis_mcp.McpService.start_job writes it; "hours", optional, is how long to follow it). The harness removes that
line from what the model reads, keeps the job "running" and calls the same server's `job_status` tool with
{"job": "<id>"} every few seconds until it answers {"status": "done"|"failed", "progress": 0..1, "message": "...",
"result": "..."}; "running" goes on, "unknown" three times in a row means the server lost it. Any MCP server can
speak this protocol, with or without airanis_mcp. Followed jobs survive a restart of the harness (the registry is
kept in a JSON file).

Settings ([jobs] in harness.toml): file (default data/jobs.json, empty = memory only), keep_hours (finished jobs,
default 24), follow_seconds (default 15), follow_hours (give up after, default 8), per_user (default 100),
results_pattern (regular expression: what of a result to list as produced files, e.g. "/gen/[\\w.-]+").

Files in a long job's result ([AIRANIS_FILE] lines, airanis_mcp.McpService.file) become the person's creations, like
those of a quick tool: `on_result` (set by the harness) keeps them and leaves a short line in the result.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Awaitable, Callable, Optional

logger = logging.getLogger("airanis.jobs")
MARK = re.compile(r"^\[AIRANIS_JOB\](\{.*\})\s*$", re.MULTILINE)
INTERNAL_TOOLS = {"job_status"}   # called by the harness itself, never offered to the model
LOST_AFTER = 3          # "unknown" answers in a row before a followed job is given up


def _ms() -> int:
    return int(time.time() * 1000)


class Jobs:
    def __init__(self, path: str = "", keep_hours: float = 24, follow_seconds: float = 15, follow_hours: float = 8,
                 per_user: int = 100, results_pattern: str | re.Pattern | None = None):
        self.path = Path(path) if path else None
        self.keep_ms = int(keep_hours * 3600_000)
        self.follow_seconds = follow_seconds
        self.follow_ms = int(follow_hours * 3600_000)
        self.per_user = per_user
        # on_result(job, result) -> result: called when a followed job is done (the harness keeps its files).
        self.on_result: Optional[Callable[[dict, str], Awaitable[str]]] = None
        self.results_re = re.compile(results_pattern) if isinstance(results_pattern, str) and results_pattern \
            else results_pattern or None
        self.items: dict[str, dict] = {}
        self.cleared: dict[str, dict[str, int]] = {}   # user → {status or "all": time of the last clear, ms}
        self._lock = threading.Lock()
        self._saved = 0.0
        self.status_caller: Optional[Callable[[str, str, dict], Awaitable[str]]] = None   # (group, tool, args) → text
        self._load()

    # Persistence ---------------------------------------------------------------------------------------------

    def _load(self) -> None:
        if not self.path or not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data.get("jobs"), dict):
                self.cleared = data.get("cleared") or {}
                data = data["jobs"]
            self.items = {k: v for k, v in data.items() if isinstance(v, dict) and v.get("user") and v.get("id")}
        except (OSError, ValueError) as exc:
            logger.warning("jobs: unreadable %s (%s)", self.path, exc)
        for job in self.items.values():   # interrupted by the restart, unless a server keeps it going
            if job.get("status") == "running" and not job.get("follow"):
                job.update(status="failed", message="interrupted", updatedAt=_ms())

    def save(self, force: bool = True) -> None:
        if not self.path or (not force and time.monotonic() - self._saved < 5):
            return
        self._saved = time.monotonic()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with self._lock:
                tmp.write_text(json.dumps({"jobs": self.items, "cleared": self.cleared}, ensure_ascii=False),
                               encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning("jobs: cannot save %s (%s)", self.path, exc)

    def _prune(self, user: str) -> None:
        now = _ms()
        mine = sorted((j for j in self.items.values() if j["user"] == user), key=lambda j: j["updatedAt"])
        for job in mine:
            if job["status"] != "running" and now - job["updatedAt"] > self.keep_ms:
                self.items.pop(job["id"], None)
        mine = [j for j in mine if j["id"] in self.items]
        for job in mine[:max(0, len(mine) - self.per_user)]:
            if job["status"] != "running":
                self.items.pop(job["id"], None)

    # Recording -----------------------------------------------------------------------------------------------

    def start(self, user: str, group: str, tool: str, label: str = "", conversation: str = "",
              meta: dict | None = None, title: str = "", subject: str = "", fields: list | None = None,
              group_label: str = "") -> str:
        job_id = uuid.uuid4().hex[:12]
        now = _ms()
        with self._lock:
            self.items[job_id] = {"id": job_id, "user": user, "group": group, "tool": tool, "label": label or tool,
                                  "title": title or label or tool, "subject": subject, "groupLabel": group_label or group,
                                  "fields": list(fields or []),
                                  "status": "running", "progress": None, "message": "", "result": "", "results": [],
                                  "conversation": conversation, "meta": dict(meta or {}),
                                  "startedAt": now, "updatedAt": now}
            self._prune(user)
        self.save(force=False)
        return job_id

    def progress(self, job_id: str, fraction: Optional[float], message: str = "") -> None:
        job = self.items.get(job_id)
        if job is None:
            return
        if fraction is not None:
            job["progress"] = max(0.0, min(1.0, float(fraction)))
        if message:
            job["message"] = message[:300]
        job["updatedAt"] = _ms()
        self.save(force=False)

    def finish(self, job_id: str, ok: bool, result: str = "", message: str = "") -> None:
        job = self.items.get(job_id)
        if job is None:
            return
        job.update(status="done" if ok else "failed", result=(result or "")[:2000], updatedAt=_ms())
        if self.results_re is not None:
            job["results"] = list(dict.fromkeys(self.results_re.findall(result or "")))[:4]
        if ok:
            job["progress"] = 1.0
        if message:
            job["message"] = message[:300]
        job.pop("follow", None)
        self.save()

    def after_tool(self, job_id: str, group: str, text: str, failed: bool) -> str:
        """End of a tool call: finished, or followed when the tool started a long job. Returns the text for the
        model, without the job line."""
        found = MARK.search(text or "")
        if not found:
            self.finish(job_id, not failed, text)
            return text
        try:
            ref = json.loads(found.group(1))
        except ValueError:
            ref = {}
        clean = MARK.sub("", text).strip()
        job = self.items.get(job_id)
        if not ref.get("id") or job is None:
            self.finish(job_id, not failed, clean)
            return clean
        job.update(follow=str(ref["id"]), label=str(ref.get("title") or job["label"])[:200], message=clean[:300],
                   updatedAt=_ms())
        if ref.get("title"):                 # the server's own words for it ("Video of the cat")
            job["subject"] = str(ref["title"])[:200]
        try:
            if ref.get("hours"):
                job["followMs"] = int(float(ref["hours"]) * 3600_000)
        except (TypeError, ValueError):
            pass
        self.save()
        asyncio.get_running_loop().create_task(self.follow(job_id))
        return clean

    async def follow(self, job_id: str) -> None:
        job = self.items.get(job_id)
        unknown = 0
        while job is not None and job.get("status") == "running" and job.get("follow"):
            if _ms() - job["startedAt"] > job.get("followMs", self.follow_ms):
                self.finish(job_id, False, message="timeout")
                return
            await asyncio.sleep(self.follow_seconds)
            if self.status_caller is None:
                continue
            try:
                state = json.loads(await self.status_caller(job["group"], "job_status", {"job": job["follow"]}))
            except Exception as exc:     # server down or restarting: keep trying until follow_hours
                logger.info("jobs: status of %s unavailable (%s)", job_id, type(exc).__name__)
                continue
            status = state.get("status")
            if status in ("done", "failed"):
                result = str(state.get("result") or "")
                if status == "done" and self.on_result is not None and result:
                    try:
                        result = await self.on_result(job, result)
                    except Exception as exc:
                        logger.warning("jobs: result of %s not kept (%s)", job_id, type(exc).__name__)
                self.finish(job_id, status == "done", result, str(state.get("message") or ""))
                return
            if status == "unknown":
                unknown += 1
                if unknown >= LOST_AFTER:
                    self.finish(job_id, False, message=str(state.get("message") or "lost by the server"))
                    return
                continue
            unknown = 0
            self.progress(job_id, state.get("progress"), str(state.get("message") or ""))

    def resume(self) -> None:
        """At startup: follow again the long jobs a server was still running."""
        for job_id, job in list(self.items.items()):
            if job.get("status") == "running" and job.get("follow"):
                asyncio.get_running_loop().create_task(self.follow(job_id))

    # Reading -------------------------------------------------------------------------------------------------

    def of(self, user: str | None, with_user: bool = False) -> list[dict]:
        """The jobs of one user (all users with None, for an administrator), running first."""
        hidden = ("follow", "followMs") if with_user else ("user", "follow", "followMs")
        with self._lock:
            for u in {j["user"] for j in self.items.values()} if user is None else {user}:
                self._prune(u)
            rows = [{k: v for k, v in j.items() if k not in hidden}
                    for j in self.items.values() if user is None or j["user"] == user]
        return sorted(rows, key=lambda j: (j["status"] != "running", -j["updatedAt"]))

    def clear(self, user: str | None, job_id: str = "", status: str = "", by: str = "") -> int:
        """Forgets one finished job, or the finished jobs ("done", "failed" or both) of the user (of everyone with
        None). The time is kept (cleared_at) so other lists can hide what is older too."""
        with self._lock:
            gone = [k for k, j in self.items.items() if (user is None or j["user"] == user) and j["status"] != "running"
                    and (not job_id or k == job_id) and (not status or j["status"] == status)]
            for k in gone:
                self.items.pop(k, None)
            if not job_id:
                self.cleared.setdefault(by or user or "", {})[status or "all"] = _ms()
        self.save()
        return len(gone)

    def cleared_at(self, user: str) -> dict[str, int]:
        return dict(self.cleared.get(user, {}))
