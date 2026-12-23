"""Documents of an account (tasks, events, preferences…), as the Airanis Store keeps them: one JSON per (kind, id).

Built-in extensions read and write them through an `Entities`:

- `HttpEntities` talks to an Airanis Store (`[store] url` in harness.toml, token in AIRANIS_STORE_TOKEN);
- `FunctionEntities` wraps three coroutine functions, for a host that already has its own store client.

`entities_for(host)` picks one from what the harness lends an extension.
"""
from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Protocol

import httpx


class Entities(Protocol):
    async def list(self, kind: str, owner: str) -> list[dict]: ...
    async def save(self, kind: str, entity_id: str, data: dict, owner: str) -> None: ...
    async def delete(self, kind: str, entity_id: str, owner: str) -> None: ...


class StoreError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


class HttpEntities:
    """Airanis Store client acting for one account per call (the harness is trusted by the store's token)."""

    def __init__(self, url: str, token: str, user_header: str = "X-Airanis-User", timeout: float = 20):
        self.url, self.token, self.user_header, self.timeout = url.rstrip("/"), token, user_header, timeout

    def _headers(self, owner: str) -> dict:
        return {"Authorization": f"Bearer {self.token}", self.user_header: owner}

    async def list(self, kind: str, owner: str) -> list[dict]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            r = await client.get(f"{self.url}/entities/{kind}", headers=self._headers(owner))
            r.raise_for_status()
        out = []
        for raw in r.json().get("items", []):
            try:
                item = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
        return out

    async def save(self, kind: str, entity_id: str, data: dict, owner: str) -> None:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            r = await client.put(f"{self.url}/entities/{kind}/{entity_id}", headers=self._headers(owner),
                                 content=json.dumps(data, ensure_ascii=False).encode())
            r.raise_for_status()

    async def delete(self, kind: str, entity_id: str, owner: str) -> None:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            r = await client.delete(f"{self.url}/entities/{kind}/{entity_id}", headers=self._headers(owner))
            r.raise_for_status()

    async def call(self, method: str, path: str, owner: str, body: Any = None) -> Any:
        """Any other route of the store (messages…), for one account: the decoded JSON answer."""
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            r = await client.request(method, f"{self.url}{path}", headers=self._headers(owner),
                                     json=body if body is not None else None)
        if r.status_code >= 400:
            raise StoreError(r.status_code, (r.json().get("detail") if r.headers.get("content-type", "").startswith(
                "application/json") else r.text) or str(r.status_code))
        return r.json()

    async def attach(self, owner: str, attachment_id: str, data: bytes, filename: str, content_type: str) -> None:
        """Saves a file in the account's attachments."""
        from urllib.parse import quote
        async with httpx.AsyncClient(timeout=max(self.timeout, 120)) as client:
            r = await client.put(f"{self.url}/attachments/{attachment_id}", content=data, headers={
                **self._headers(owner), "Content-Type": content_type or "application/octet-stream",
                "X-Airanis-Filename": quote(filename[:180], safe=" ._-()")})
            r.raise_for_status()

    async def read_attachment(self, owner: str, attachment_id: str) -> tuple[bytes, str]:
        """A file of the account's attachments: (bytes, content type)."""
        async with httpx.AsyncClient(timeout=max(self.timeout, 120)) as client:
            r = await client.get(f"{self.url}/attachments/{attachment_id}", headers=self._headers(owner))
            r.raise_for_status()
        return r.content, r.headers.get("content-type", "application/octet-stream").split(";")[0]

    async def put_raw(self, owner: str, path: str, data: bytes, content_type: str, headers: dict) -> dict:
        """PUT of raw bytes to a store route (the vault…), as [owner]; StoreError when refused."""
        async with httpx.AsyncClient(timeout=max(self.timeout, 120)) as client:
            r = await client.put(f"{self.url}{path}", content=data, headers={
                **self._headers(owner), "Content-Type": content_type or "application/octet-stream", **headers})
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", "")
            except ValueError:
                detail = r.text[:200]
            raise StoreError(r.status_code, str(detail))
        return r.json() if r.content else {}

    async def users(self) -> list[dict]:
        """Accounts the store knows, with the last profile the gateway gave them: [{id, name, profile}]."""
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            r = await client.get(f"{self.url}/users", headers=self._headers("service:airanis-harness"))
            r.raise_for_status()
        return [u for u in r.json().get("users", []) if isinstance(u, dict) and u.get("id")]


class FunctionEntities:
    """list(kind, owner), save(kind, id, data, owner), delete(kind, id, owner): the host's own functions."""

    def __init__(self, list_fn: Callable[..., Awaitable[list[dict]]], save_fn: Callable[..., Awaitable[Any]],
                 delete_fn: Callable[..., Awaitable[Any]]):
        self._list, self._save, self._delete = list_fn, save_fn, delete_fn

    async def list(self, kind: str, owner: str) -> list[dict]:
        return [i for i in await self._list(kind, owner) if isinstance(i, dict)]

    async def save(self, kind: str, entity_id: str, data: dict, owner: str) -> None:
        await self._save(kind, entity_id, data, owner)

    async def delete(self, kind: str, entity_id: str, owner: str) -> None:
        await self._delete(kind, entity_id, owner)


def entities_for(host: Any) -> Entities | None:
    """host.store, else store_list/store_save/store_delete functions, else store_url in the extension's settings."""
    if getattr(host, "store", None) is not None:
        return host.store
    config = getattr(host, "config", None) or {}
    if all(callable(config.get(k)) for k in ("store_list", "store_save", "store_delete")):
        return FunctionEntities(config["store_list"], config["store_save"], config["store_delete"])
    if config.get("store_url"):
        import os
        return HttpEntities(config["store_url"], os.environ.get(config.get("store_token_env", "AIRANIS_STORE_TOKEN"), ""),
                            config.get("store_user_header", "X-Airanis-User"))
    return None


async def notify(store: Entities | None, owner: str, title: str, body: str, conversation_id: str = "") -> None:
    """Shows a notification on the owner's devices: a "notification" document, pushed by the store and picked up by
    the apps when they sync. Never raises: a notification that cannot be written is only lost."""
    if store is None:
        return
    import time
    import uuid
    now = int(time.time() * 1000)
    nid = uuid.uuid4().hex[:12]
    try:
        await store.save("notification", nid, {"id": nid, "title": (title or "")[:120], "body": " ".join((body or "").split())[:300],
                                               "conversationId": conversation_id or "", "createdAt": now, "updatedAt": now}, owner)
    except Exception:  # noqa: BLE001 - a lost notification must not break the work that produced it
        import logging
        logging.getLogger("airanis.entities").warning("notification for %s not written", owner)
