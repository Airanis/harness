"""Synthesis of the project memories into the main one: what is worth knowing in every conversation (who the person
is, their family, work, home, lasting constraints and preferences, the big projects in a line) comes up from each
project's memory; the details stay in the project.

Only the projects the person chose ("synthesis": true in the project, off by default) take part.
Once a week (and on request: POST /synthesis/run, or the tool), for each account, the local model reads each such project's
memory (what was remembered, not the passages of documents) with what the main memory already has from that project,
and gives back a few facts. They replace that project's earlier facts in the main memory (kind "synthesis", meta
"project"). A project whose memory has not changed since is skipped (signatures kept in data/synthesis.json); facts of
a deleted or archived project, or one no longer shared, go away. Only with a local
model: the project memories never leave the machine.

Settings ([extensions.synthesis]): main (the apps' memory name, default "chat"), scope ("gateway": the gateway's
per-user prefix "u…_", as `memory_scope` in Airanis Gateway; "none": names as they are), every_days (7),
hour (3, local), timezone, model, max_facts (8). Needs `[store] url` (projects and accounts) and `[memory] url`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request

from ..entities import entities_for
from ..extensions import Context, Extension, Host, tool
from ..texts import T

logger = logging.getLogger("airanis.synthesis")

KIND = "synthesis"
SKIP_PREFIXES = ("space:", "group:", "service:", "guest:")
FILE_TITLE = re.compile(r"^\[[^\]]*\.(pdf|docx?|odt|rtf|txt|md|ics|csv|xlsx?|ods|pptx?|odp|epub|html?|jpe?g|png)\b",
                        re.IGNORECASE)
TITLE = re.compile(r"^\[([^\]]{1,120})\]")


def gateway_scope(user_id: str) -> str:
    """The prefix Airanis Gateway gives a user's memories (its memory_scope): "u" + 10 hex characters."""
    canonical = user_id.split(":", 1)[1] if ":" in user_id else user_id
    return "u" + hashlib.sha256(f"{user_id}:{canonical}".encode()).hexdigest()[:10]


def remembered(items: list[dict]) -> list[dict]:
    """What a memory remembers about the person, without the passages of documents: no bulk-indexed passage, no
    file, no excerpt whose title repeats (a document cut in pieces), no earlier synthesis."""
    titles = Counter(m.group(1) for i in items if (m := TITLE.match(i.get("text") or "")))
    out = []
    for i in items:
        text = (i.get("text") or "").strip()
        if not text or i.get("kind") in ("document", KIND) or i.get("groupe") or FILE_TITLE.match(text):
            continue
        m = TITLE.match(text)
        if m and titles[m.group(1)] > 2:
            continue
        out.append(i)
    return out


def signature(items: list[dict]) -> str:
    return hashlib.sha256("\n".join(sorted(f"{i.get('id')}:{len(i.get('text') or '')}" for i in items)).encode()).hexdigest()[:16]


def parse_facts(text: str, limit: int) -> list[str] | None:
    """{"facts": [...]} anywhere in the model's answer; None when there is none."""
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            found, _ = decoder.raw_decode(text[i:])
        except ValueError:
            continue
        if isinstance(found, dict) and isinstance(found.get("facts"), list):
            facts = [" ".join(str(f).split())[:300] for f in found["facts"] if str(f).strip()]
            return facts[:limit]
    return None


class Synthesis(Extension):
    group = "synthesis"
    category = "general"
    label = "Memory synthesis"
    description = "Brings what is worth knowing everywhere up from the project memories into the main memory."
    hint = "When the person asks to update their main memory from their projects, use synthesize_projects."
    profiles = frozenset({"user"})

    def __init__(self, **overrides):
        super().__init__(**overrides)
        self.router = APIRouter()
        self.router.add_api_route("/synthesis/run", self._route_run, methods=["POST"])
        self.router.add_api_route("/synthesis", self._route_state, methods=["GET"])
        self.store = self.memory = self.llm = self.loop = None
        self.main, self.scope, self.model = "chat", "gateway", ""
        self.every_days, self.hour, self.max_facts = 7.0, 3, 8
        self.tz = ZoneInfo("UTC")
        self.state_file = Path("data/synthesis.json")
        self._running: set[str] = set()

    def setup(self, host: Host) -> None:
        cfg = host.config or {}
        self.store, self.memory, self.llm, self.loop = entities_for(host), host.memory, host.llm, host.loop
        self.main = str(cfg.get("main") or self.main)
        self.scope = str(cfg.get("scope") or self.scope)
        self.model = str(cfg.get("model") or "")
        self.every_days = float(cfg.get("every_days", 7))
        self.hour = int(cfg.get("hour", 3))
        self.max_facts = max(1, int(cfg.get("max_facts", 8)))
        self.tz = ZoneInfo(cfg.get("timezone") or os.environ.get("AIRANIS_TIMEZONE") or "UTC")
        self.state_file = Path(cfg.get("file") or self.state_file)

    def available(self) -> bool:
        return self.store is not None and self.memory is not None and self.llm is not None and bool(self.llm.local)

    def allowed(self, ctx: Context) -> bool:
        return super().allowed(ctx) and self.available()

    def background(self):
        return [self._loop]

    def name(self, user: str, memory: str) -> str:
        return f"{gateway_scope(user)}_{memory}" if self.scope == "gateway" else memory

    # State ------------------------------------------------------------------------------------------------------

    def _state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save_state(self, user: str, when: int, result: dict) -> None:
        state = self._state()
        state[user] = {"last": when, **result}
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(self.state_file)

    # Work -------------------------------------------------------------------------------------------------------

    async def _ask(self, title: str, items: list[dict], earlier: list[str], main: list[str]) -> list[str] | None:
        notes = []
        size = 0
        for i in sorted(items, key=lambda i: str(i.get("timestamp") or ""), reverse=True):
            text = " ".join((i.get("text") or "").split())[:700]
            if size + len(text) > 12000:
                break
            notes.append(f"- {text}")
            size += len(text)
        prompt = T("synthesis.prompt", project=title, notes="\n".join(notes), max=str(self.max_facts),
                   earlier="\n".join(f"- {f}" for f in earlier) or T("synthesis.none"),
                   main="\n".join(f"- {f}" for f in main[:80]) or T("synthesis.none"))
        if self.loop is not None:
            await self.loop.priority.wait()          # conversations first
        out = []
        async for event in self.llm.stream([{"role": "user", "content": prompt}], model=self.model or None,
                                           temperature=0.2, max_tokens=1200):
            if event.get("type") == "content":
                out.append(event["text"])
        return parse_facts("".join(out), self.max_facts)

    def _version(self) -> str:
        """The instructions and model used: a change makes every project be read again."""
        return hashlib.sha256(f"{self.model}\n{T('synthesis.prompt', project='', notes='', max='', earlier='', main='')}"
                              .encode()).hexdigest()[:8]

    async def run(self, user: str, force: bool = False) -> dict:
        """One account: returns {"projects": n read, "changed": n reviewed, "facts": n in the main memory from projects}."""
        if user in self._running or not self.available():
            return {}
        self._running.add(user)
        try:
            main = self.name(user, self.main)
            mine = self._state().get(user) or {}
            before = dict(mine.get("signatures") or {})
            before_counts = dict(mine.get("counts") or {})
            projects = [p for p in await self.store.list("project", user) if p.get("id")]
            current = await self.memory.all_items(main)
            old: dict[str, list[dict]] = {}
            for i in current:
                if i.get("kind") == KIND and i.get("project"):
                    old.setdefault(i["project"], []).append(i)
            own = [i.get("text", "") for i in current if i.get("kind") in ("llm", "fact")]
            known = {m: [o.get("text", "") for o in items] for m, items in old.items()}   # facts by project
            signatures: dict[str, str] = {}
            counts: dict[str, int] = {}
            changed = 0
            for p in projects:
                if p.get("archived") or p.get("deleted") or p.get("synthesis") is not True:
                    continue                          # only the projects the person shares with the main memory
                memory = self.name(user, str(p.get("memory") or f"p-{p['id']}"))
                if memory == main or memory in signatures:
                    continue
                items = remembered(await self.memory.all_items(memory, "llm,fact,explicit"))
                sig = signature(items) + self._version()
                signatures[memory] = sig
                counts[memory] = len(old.get(memory, []))
                if before.get(memory) == sig and before_counts.get(memory) == counts[memory] and not force:
                    continue                          # nothing new in this project since the last synthesis
                title = str(p.get("name") or p.get("title") or "?")
                others = own + [f for m, fs in known.items() if m != memory for f in fs]
                facts = await self._ask(title, items, known.get(memory, []), others) if items else []
                if facts is None:                     # the model answered nonsense: keep what was there, retry later
                    logger.warning("synthesis of a project of %s: unreadable answer", user)
                    signatures[memory] = before.get(memory, "")
                    continue
                for o in old.get(memory, []):
                    await self.memory.delete(main, o["id"])
                for f in facts:
                    await self.memory.store_meta(main, f, KIND, {"project": memory, "project_title": title[:120]})
                counts[memory] = len(facts)
                known[memory] = facts                 # known now: the next projects do not repeat it
                changed += 1
            for memory, items in old.items():         # projects deleted or archived since
                if memory not in signatures:
                    for o in items:
                        await self.memory.delete(main, o["id"])
            result = {"projects": len(signatures), "changed": changed, "facts": sum(counts.values())}
            self._save_state(user, int(time.time() * 1000), {**result, "signatures": signatures, "counts": counts})
            logger.info("synthesis for %s: %s", user, result)
            return result
        finally:
            self._running.discard(user)

    def due(self, user: str, now: datetime) -> bool:
        last = int((self._state().get(user) or {}).get("last") or 0)
        return now.hour >= self.hour and (time.time() * 1000 - last) >= self.every_days * 86400000 - 3600000

    async def _loop(self) -> None:
        if not self.available():
            logger.info("memory synthesis inactive: needs a store, a memory service and a local model")
            return
        await asyncio.sleep(60)
        while True:
            try:
                now = datetime.now(self.tz)
                for u in await self.store.users():
                    uid = u.get("id", "")
                    if uid and not uid.startswith(SKIP_PREFIXES) and (u.get("profile") or "user") != "child" \
                            and self.due(uid, now):
                        await self.run(uid)
            except Exception:
                logger.exception("memory synthesis: pass failed")
            await asyncio.sleep(1800)

    # Tool and routes --------------------------------------------------------------------------------------------

    @tool
    async def synthesize_projects(self, ctx: Context) -> str:
        """Updates the main memory now with what is worth knowing everywhere from each project's memory."""
        result = await self.run(ctx.user_id)
        if not result:
            return T("synthesis.busy")
        return T("synthesis.done", projects=str(result["projects"]), changed=str(result["changed"]),
                 facts=str(result["facts"]))

    async def _route_run(self, request: Request):
        ctx = getattr(request.state, "ctx", None)
        if ctx is None or ctx.anonymous or not ctx.user_id or ctx.profile == "child":
            raise HTTPException(401, "sign-in required")
        if not self.available():
            raise HTTPException(503, T("synthesis.unavailable"))
        force = request.query_params.get("force") in ("1", "true")
        asyncio.get_running_loop().create_task(self.run(ctx.user_id, force))
        return {"started": True}

    async def _route_state(self, request: Request):
        ctx = getattr(request.state, "ctx", None)
        if ctx is None or ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        mine = {k: v for k, v in (self._state().get(ctx.user_id) or {}).items() if k not in ("signatures", "counts")}
        return {**mine, "running": ctx.user_id in self._running,
                "available": self.available()}


EXTENSION = Synthesis()
