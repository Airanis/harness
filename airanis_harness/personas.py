"""The assistant's personalities: who it is for whom.

An administrator gives the assistant a name, a voice and instructions (a prompt), for everyone and then for some
people: a person, a group of the identity provider (a family group…) or a profile (child…). Each rule targets any
of these; the most precise rule that matches the caller wins (a person before a group, a group before a profile,
then the first in the list), and fills in what it sets over the default.

    GET /assistant          -> {name, voice, rule}: the personality of the caller (the apps use name and voice)
    GET /assistant/config   -> {default, rules, users, groups, profiles} (admin)
    PUT /assistant/config   <- {default, rules} (admin)

Stored in a JSON file ([assistant] file, default data/assistant.json); the groups seen in requests are kept there too,
so the editor can offer them. The chat loop adds the prompt and the name to the system message of every chat.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .extensions import Context
from .texts import T

logger = logging.getLogger("airanis.personas")

FIELDS = ("name", "voice", "prompt")
PROFILES = ["admin", "user", "child"]


def _clean_persona(d: dict) -> dict:
    d = d if isinstance(d, dict) else {}
    return {"name": str(d.get("name") or "").strip()[:40], "voice": str(d.get("voice") or "").strip()[:80],
            "prompt": str(d.get("prompt") or "").strip()[:8000]}


def _strings(v, limit: int = 200) -> list[str]:
    return list(dict.fromkeys(str(x).strip()[:120] for x in (v or []) if str(x).strip()))[:limit]


def _clean_rule(d: dict) -> dict:
    d = d if isinstance(d, dict) else {}
    return {"id": str(d.get("id") or uuid.uuid4().hex[:10])[:40], "label": str(d.get("label") or "").strip()[:80],
            "users": _strings(d.get("users")), "groups": _strings(d.get("groups")),
            "profiles": _strings(d.get("profiles"), 10), **_clean_persona(d)}


class Personas:
    def __init__(self, path: str = "data/assistant.json"):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self.default: dict = _clean_persona({})
        self.rules: list[dict] = []
        self.groups_seen: list[str] = []
        self._load()

    def _load(self) -> None:
        if not self.path or not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            logger.warning("cannot read %s: %s", self.path, exc)
            return
        self.default = _clean_persona(data.get("default"))
        self.rules = [_clean_rule(r) for r in data.get("rules", []) if isinstance(r, dict)]
        self.groups_seen = _strings(data.get("groups_seen"), 500)

    def _save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"default": self.default, "rules": self.rules, "groups_seen": self.groups_seen},
                                  ensure_ascii=False, indent=1))
        os.replace(tmp, self.path)

    def set(self, default: dict, rules: list) -> None:
        with self._lock:
            self.default = _clean_persona(default)
            self.rules = [_clean_rule(r) for r in rules if isinstance(r, dict)][:200]
            self._save()

    def note_groups(self, groups) -> None:
        new = [g for g in groups if g and g not in self.groups_seen]
        if new:
            with self._lock:
                self.groups_seen = (self.groups_seen + new)[-500:]
                self._save()

    @staticmethod
    def _score(rule: dict, ctx: Context) -> int:
        if ctx.user_id and ctx.user_id in rule["users"]:
            return 3
        if set(ctx.groups) & set(rule["groups"]):
            return 2
        if ctx.profile in rule["profiles"]:
            return 1
        return 0

    def for_ctx(self, ctx: Context) -> dict:
        """The caller's personality: the default, overlaid by the best rule's fields."""
        best, score = None, 0
        for rule in self.rules:
            s = self._score(rule, ctx)
            if s > score:
                best, score = rule, s
        out = dict(self.default)
        if best:
            out.update({k: best[k] for k in FIELDS if best[k]})
        out["rule"] = best["label"] if best else ""
        return out


class Config(BaseModel):
    default: dict = {}
    rules: list = []


def router(personas: Personas, store=None) -> APIRouter:
    r = APIRouter()

    def admin(request: Request) -> Context:
        ctx: Context = request.state.ctx
        if ctx.anonymous or ctx.profile != "admin":
            raise HTTPException(403, "administrators only")
        return ctx

    @r.get("/assistant")
    async def mine(request: Request) -> dict:
        p = personas.for_ctx(request.state.ctx)
        return {"name": p["name"], "voice": p["voice"], "rule": p["rule"]}

    @r.get("/assistant/presets")
    async def presets() -> dict:
        """Ready-made instructions to choose from (texts [presets.*]), for a person's own or a personality's."""
        ids = list(dict.fromkeys(k.split(".")[1] for k in T.texts if k.startswith("presets.") and k.count(".") == 2))
        return {"presets": [{"id": i, "label": T.get(f"presets.{i}.label") or i, "prompt": T.get(f"presets.{i}.prompt")}
                            for i in ids if T.get(f"presets.{i}.prompt")]}

    @r.get("/assistant/config")
    async def get_config(request: Request) -> dict:
        admin(request)
        users = []
        if store is not None:
            try:
                users = [{"id": u["id"], "name": u.get("name") or u["id"].split(":")[-1]} for u in await store.users()
                         if not str(u["id"]).startswith("service:")]
            except Exception as exc:              # the store may be down: the editor still works with ids
                logger.warning("users unavailable: %s", type(exc).__name__)
        return {"default": personas.default, "rules": personas.rules, "users": users,
                "groups": sorted(personas.groups_seen), "profiles": PROFILES}

    @r.put("/assistant/config")
    async def put_config(body: Config, request: Request) -> dict:
        admin(request)
        personas.set(body.default, body.rules)
        return {"default": personas.default, "rules": personas.rules}

    return r
