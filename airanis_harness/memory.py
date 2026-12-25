"""Airanis Memory client, and the built-in "memory" tool group.

A chat request names the memories it may use (`memories: ["notes"]`). Before the model answers, the harness searches
them with the last user message and adds what it finds to the system prompt. The "memory" group lets the model
store or look up something explicitly.
"""
from __future__ import annotations

import logging
from typing import Annotated

import httpx

from .extensions import Context, Extension, tool
from .texts import T

logger = logging.getLogger("airanis.memory")


def auth_headers(token: str) -> dict:
    """The memory service's own token ([memory] token_env)."""
    return {"Authorization": f"Bearer {token}"} if token else {}


class MemoryClient:
    def __init__(self, url: str, results: int = 5, token: str = ""):
        self.url = url.rstrip("/")
        self.headers = auth_headers(token)
        self.results = results

    async def search(self, names: list[str], query: str, n: int | None = None) -> list[str]:
        found: list[str] = []
        async with httpx.AsyncClient(timeout=20, headers=self.headers) as client:
            for name in names:
                try:
                    r = await client.post(f"{self.url}/memories/{name}/search",
                                          json={"query": query, "n": n or self.results})
                    r.raise_for_status()
                    found += [t for t in r.json().get("results", []) if t not in found]
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("memory %s: search failed (%s)", name, type(exc).__name__)
        return found

    async def consider(self, name: str, text: str, conversation: str = "") -> None:
        """Gives an exchange to the memory service, which decides by itself whether something in it is worth
        remembering (POST /memories/{name}/consider: queued there, never blocks the answer)."""
        async with httpx.AsyncClient(timeout=20, headers=self.headers) as client:
            r = await client.post(f"{self.url}/memories/{name}/consider",
                                  json={"text": text, **({"source_conversation_id": conversation} if conversation else {})})
            r.raise_for_status()

    async def store(self, name: str, text: str) -> None:
        async with httpx.AsyncClient(timeout=30, headers=self.headers) as client:
            r = await client.post(f"{self.url}/memories/{name}/store", json={"text": text, "kind": "fact"})
            r.raise_for_status()


    # Documents (builtin/documents.py): a file kept with a sentence found by meaning, kind "document".

    async def store_document(self, name: str, *, text: str, data_b64: str, mime: str, title: str, file_name: str,
                             fields: dict, conversation: str = "") -> str:
        async with httpx.AsyncClient(timeout=120, headers=self.headers) as client:
            r = await client.post(f"{self.url}/memories/{name}/documents", json={
                "text": text, "file_base64": data_b64, "mime": mime, "title": title, "file_name": file_name,
                "fields": fields, **({"source_conversation_id": conversation} if conversation else {})})
            r.raise_for_status()
            return str(r.json()["id"])

    async def matches(self, names: list[str], query: str, n: int = 12) -> list[dict]:
        """Search results with their details ({id, text, kind, distance, title, …, memory}), closest first."""
        found: list[dict] = []
        async with httpx.AsyncClient(timeout=30, headers=self.headers) as client:
            for name in names:
                try:
                    r = await client.post(f"{self.url}/memories/{name}/search", json={"query": query, "n": n})
                    r.raise_for_status()
                    found += [{**m, "memory": name} for m in r.json().get("matches", [])]
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("memory %s: search failed (%s)", name, type(exc).__name__)
        return sorted(found, key=lambda m: float(m.get("distance", 1.0)))

    async def items(self, names: list[str]) -> list[dict]:
        found: list[dict] = []
        async with httpx.AsyncClient(timeout=30, headers=self.headers) as client:
            for name in names:
                try:
                    r = await client.get(f"{self.url}/memories/{name}/items")
                    r.raise_for_status()
                    found += [{**i, "memory": name} for i in r.json().get("items", [])]
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("memory %s: list failed (%s)", name, type(exc).__name__)
        return found

    async def all_items(self, name: str, kinds: str = "") -> list[dict]:
        """Every item of one memory, page by page (kinds: "llm,fact" to list only those)."""
        found: list[dict] = []
        async with httpx.AsyncClient(timeout=60, headers=self.headers) as client:
            while True:
                r = await client.get(f"{self.url}/memories/{name}/items",
                                     params={"limit": 1000, "offset": len(found), **({"kinds": kinds} if kinds else {})})
                r.raise_for_status()
                page = r.json().get("items", [])
                found += [{**i, "memory": name} for i in page]
                if len(page) < 1000:
                    return found

    async def store_meta(self, name: str, text: str, kind: str, meta: dict) -> None:
        """A memory with its own kind and a few metadata (the synthesis of the projects)."""
        async with httpx.AsyncClient(timeout=30, headers=self.headers) as client:
            r = await client.post(f"{self.url}/memories/{name}/store", json={"text": text, "kind": kind, "meta": meta})
            r.raise_for_status()

    async def delete(self, name: str, item_id: str) -> None:
        async with httpx.AsyncClient(timeout=30, headers=self.headers) as client:
            r = await client.delete(f"{self.url}/memories/{name}/items/{item_id}")
            r.raise_for_status()


def context_message(found: list[str]) -> dict | None:
    if not found:
        return None
    return {"role": "system", "content": T("memory.context", items="\n".join(f"- {t}" for t in found))}


class MemoryTools(Extension):
    group = "memory"
    label = "Memory"
    description = "Remember something for later, or look up what was remembered."
    hint = "Store only what the user would want remembered; never secrets."

    def __init__(self, client: MemoryClient):
        super().__init__()
        self.client = client

    def allowed(self, ctx: Context) -> bool:
        return super().allowed(ctx) and bool(ctx.memories or ctx.shared)

    @tool
    async def remember(self, ctx: Context, text: Annotated[str, "The fact to remember, as one short sentence"],
                       shared: Annotated[bool, "True only when the user asks to remember it for the whole group "
                                               "(family, team…), not just for them"] = False) -> str:
        """Store a fact in the user's memory, or in the memory their group shares."""
        target = (ctx.shared if shared else ctx.memories) or []
        if not target:
            return T("memory.no_shared") if shared else T("memory.nothing_found")
        await self.client.store(target[0], text.strip()[:2000])
        return T("memory.remembered_shared") if shared else T("memory.remembered")

    @tool
    async def recall(self, ctx: Context, query: Annotated[str, "What to look for"]) -> str:
        """Search the user's memory and the memories their groups share."""
        found = await self.client.search(ctx.memories + ctx.shared, query)
        return "\n".join(f"- {t}" for t in found) or T("memory.nothing_found")
