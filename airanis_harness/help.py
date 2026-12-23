"""Help for the apps: what the assistant can do for the caller, with sentences to try, built from the tool groups
the caller may use. A server or an extension added later appears in the help by itself.

Example sentences of a group, the first found: `examples` of its [mcp.<name>] table (a list), `groups.<g>.examples`
of the texts files (one sentence per line), else the first six of its `groups.<g>.routing` sentences (written by
people too), an extension's `examples` attribute (a list); otherwise the model
writes three, once, in the configured language, from the group's description and tools. Written examples are kept
([help] file, default data/help.json) and written again when the group's tools change.

GET /help → {"groups": [{"id", "label", "description", "examples": [...], "tools": n}], "pending": n}; groups whose
examples are still being written come back without them (and are written in the background).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from .texts import T

logger = logging.getLogger("airanis.help")


class Help:
    def __init__(self, toolbox, llm, path: str = "data/help.json", model: str = ""):
        self.toolbox, self.llm, self.model = toolbox, llm, model
        self.path = Path(path) if path else None
        self.cache: dict[str, dict] = {}
        self._writing: set[str] = set()
        if self.path and self.path.is_file():
            try:
                self.cache = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.cache = {}

    def _save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cache, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning("help: cannot save %s (%s)", self.path, exc)

    def given(self, group: str) -> list[str]:
        """Examples written by people (configuration, texts, extension), if any."""
        if group in self.toolbox.mcp:
            listed = getattr(self.toolbox.mcp[group].cfg, "examples", None) or []
            if listed:
                return [str(e) for e in listed]
        for key, most in (("examples", 0), ("routing", 6)):
            text = T.get(f"groups.{group}.{key}")
            lines = [line.strip(" -•\t") for line in (text or "").splitlines() if line.strip(" -•\t")]
            if lines:
                return lines[:most] if most else lines
        if group in self.toolbox.extensions.items:
            return [str(e) for e in getattr(self.toolbox.extensions[group], "examples", None) or []]
        return []

    @staticmethod
    def key(group: str, label: str, description: str, tools: list[dict]) -> str:
        digest = hashlib.sha256(json.dumps([T.lang, label, description, [(t["name"], t.get("description", ""))
                                                                          for t in tools]]).encode()).hexdigest()
        return f"{group}:{digest[:16]}"

    async def write(self, group: str, key: str, label: str, description: str, tools: list[dict]) -> None:
        """Has the model write three example sentences for a group."""
        listing = "\n".join(f"- {t['name']}: {(t.get('description') or '')[:200]}" for t in tools[:25])
        prompt = T("help.examples_prompt", label=label, description=description or "-", tools=listing or "-")
        out = ""
        try:
            async for event in self.llm.stream([{"role": "system", "content": T("help.examples_system")},
                                                {"role": "user", "content": prompt}], None, model=self.model or None):
                if event["type"] == "content":
                    out += event["text"]
        except Exception as exc:
            logger.warning("help: examples of %s not written (%s)", group, type(exc).__name__)
            return
        finally:
            self._writing.discard(key)
        examples = _sentences(out)
        if examples:
            self.cache[key] = {"examples": examples[:4]}
            self._save()

    async def groups(self, ctx) -> tuple[list[dict], int]:
        out, pending = [], 0
        for group in self.toolbox.groups(ctx):
            label, description = self.toolbox.describe(group)
            try:
                tools = await self.toolbox.tools(group)
            except Exception:       # server down: listed without its tools
                tools = []
            examples = self.given(group)
            if not examples and tools:
                key = self.key(group, label, description, tools)
                examples = (self.cache.get(key) or {}).get("examples", [])
                if not examples:
                    pending += 1
                    if key not in self._writing:
                        self._writing.add(key)
                        asyncio.get_running_loop().create_task(self.write(group, key, label, description, tools))
            out.append({"id": group, "label": label, "description": description, "examples": examples,
                        "tools": len(tools)})
        return sorted(out, key=lambda g: g["label"].lower()), pending


def _sentences(text: str) -> list[str]:
    """The model's list: JSON if it gave some, else one sentence per line."""
    text = (text or "").strip()
    start, end = text.find("["), text.rfind("]")
    if start >= 0 and end > start:
        try:
            items = json.loads(text[start:end + 1])
            found = [str(i).strip() for i in items if str(i).strip()]
            if found:
                return found
        except ValueError:
            pass
    return [line.strip(" -•*\t\"0123456789.)") for line in text.splitlines() if len(line.strip()) > 3]


def router(help_: Help) -> APIRouter:
    r = APIRouter()

    @r.get("/help")
    async def get_help(request: Request):
        ctx = getattr(request.state, "ctx", None)
        if ctx is None:
            raise HTTPException(401, "no caller")
        groups, pending = await help_.groups(ctx)
        return {"groups": groups, "pending": pending}

    return r
