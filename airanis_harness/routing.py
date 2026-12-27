"""Semantic routing: the tool groups a message needs, found by meaning rather than by the client's switches.

The client sends the groups the person switched on; with [routing] enabled, the harness adds the groups the caller
may use whose example sentences are close in meaning to the message (cosine of embeddings, e.g. bge-m3 through
Ollama), unless sentences that need no tool are closer. A short follow-up ("same for Saturday") is judged with the
previous user message.

Examples of a group: those of the help (help.py: given, or written once by the model), its description, and the
lines of `groups.<g>.routing` in the texts files (more sentences, for routing only). Sentences needing no tool:
`routing.none` (one per line). Score of a group = mean of its two best cosines.

[routing]
enabled = true
embed_url = "http://127.0.0.1:11434"   # Ollama-compatible /api/embed (default: the [llm] url)
embed_model = "bge-m3"
threshold = 0.55
margin = 0.03
exclude = ["images"]                   # never added by meaning (only when switched on)

A client can turn it off for a request with "routing": false. Only group names and scores are logged, never text.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math

import httpx

from .texts import T

logger = logging.getLogger("airanis.routing")
FOLLOW_UP = 57          # characters: shorter messages are judged with the previous one
NONE = "_none"


def lines(text: str | None) -> list[str]:
    return [x.strip(" -•\t") for x in (text or "").splitlines() if x.strip(" -•\t")]


def cosine(a: list[float], b: list[float]) -> float:
    na, nb = math.sqrt(sum(x * x for x in a)) or 1.0, math.sqrt(sum(x * x for x in b)) or 1.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


def score(query: list[float], vectors: list[list[float]]) -> float:
    best = sorted((cosine(query, v) for v in vectors), reverse=True)[:2]
    return sum(best) / len(best) if best else 0.0


class Router:
    def __init__(self, toolbox, help_, settings: dict, llm_url: str = ""):
        self.toolbox, self.help = toolbox, help_
        self.enabled = bool(settings.get("enabled", False))
        self.url = str(settings.get("embed_url") or llm_url).rstrip("/")
        self.model = str(settings.get("embed_model", "bge-m3"))
        self.threshold = float(settings.get("threshold", 0.55))
        self.margin = float(settings.get("margin", 0.03))
        self.exclude = set(settings.get("exclude", []))
        self._vectors: dict[str, tuple[str, list[list[float]]]] = {}   # group -> (hash of its sentences, vectors)
        self._lock = asyncio.Lock()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        async with httpx.AsyncClient(timeout=60) as http:
            r = await http.post(f"{self.url}/api/embed", json={"model": self.model, "input": texts})
            r.raise_for_status()
            return r.json()["embeddings"]

    async def sentences(self, group: str) -> list[str]:
        if group == NONE:
            return lines(T.get("routing.none"))
        label, description = self.toolbox.describe(group)
        found = list(self.help.given(group))
        if not found:
            try:
                tools = await self.toolbox.tools(group)
                found = (self.help.cache.get(self.help.key(group, label, description, tools)) or {}).get("examples", [])
            except Exception:
                found = []
        return [s for s in [*found, *lines(T.get(f"groups.{group}.routing")), description] if s]

    async def vectors(self, group: str) -> list[list[float]]:
        texts = await self.sentences(group)
        digest = hashlib.sha256("\n".join([self.model, *texts]).encode()).hexdigest()
        cached = self._vectors.get(group)
        if cached and cached[0] == digest:
            return cached[1]
        vectors = await self.embed(texts) if texts else []
        self._vectors[group] = (digest, vectors)
        return vectors

    async def scores(self, messages: list[dict], candidates: list[str]) -> tuple[dict[str, float], float]:
        """How close the last user message is to each candidate group, best first, and to the sentences that need no tool;
        ({}, 0) when off or on error."""
        candidates = [g for g in candidates if g not in self.exclude]
        users = [str(m.get("content") or "") for m in messages if m.get("role") == "user"]
        if not (self.enabled and candidates and users and users[-1].strip()):
            return {}, 0.0
        text = users[-1]
        if len(text) < FOLLOW_UP and len(users) > 1:
            text = f"{users[-2][-500:]}\n{text}"
        try:
            async with self._lock:
                table = {g: await self.vectors(g) for g in [*candidates, NONE]}
            query = (await self.embed([text[-1000:]]))[0]
        except Exception as exc:
            logger.warning("routing unavailable: %s", type(exc).__name__)
            return {}, 0.0
        scores = {g: score(query, v) for g, v in table.items() if v}
        none = scores.pop(NONE, 0.0)
        return dict(sorted(scores.items(), key=lambda x: -x[1])), none

    async def route(self, messages: list[dict], candidates: list[str]) -> list[str]:
        """The candidate groups the last user message needs, best first; [] when off or on error."""
        scores, none = await self.scores(messages, candidates)
        if not scores:
            return []
        chosen = [g for g, s in scores.items() if s >= self.threshold and s >= none + self.margin]
        logger.info("routing: %s (none %.2f; best %s)", chosen, none, ", ".join(f"{g} {s:.2f}" for g, s in list(scores.items())[:3]))
        return chosen[:3]

    async def nearest(self, messages: list[dict], candidates: list[str]) -> str:
        """The closest candidate group, even under the threshold: for an answer that announced work without the tool to do it.
        "" when no tool is closer than the sentences that need none."""
        scores, none = await self.scores(messages, candidates)
        group, best = next(iter(scores.items()), ("", 0.0))
        found = group if best >= none + self.margin else ""
        logger.info("routing: nearest %s (none %.2f; best %s %.2f)", found or "-", none, group or "-", best)
        return found
