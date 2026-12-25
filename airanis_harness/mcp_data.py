"""Data of MCP servers: documents in the store and a memory, under the server's own name, for the person calling.

An MCP server allowed to keep data (`data = true` in its [mcp.<name>] section) declares an `airanis_data` parameter
in its tools. The harness fills it, never the model, with a grant: who is calling (user, profile, groups), the
server's name, an expiry, the harness's address, signed by the harness. The server sends the grant back to the
harness's /mcp-data routes (airanis_mcp.Data does it), which act on:

- **documents**: the store's kind "mcp.<name>.<kind>", of the person, or of one of their groups (owner
  "space:group.<group>"): a shopping list the family shares, for instance;
- **a memory**: the person's (or a group's) memory of that server only, searched by meaning.

So a server keeps nothing of its own, needs no database, and can never read another server's data, nor anyone
else's: the name and the person come from the signed grant, not from the server.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request

from .memory import auth_headers

PARAM = "airanis_data"
KIND = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
ENTITY_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
GRANT_SECONDS = 3600


class Grants:
    def __init__(self, key_file: str = "data/mcp-grant.key", url: str = "http://127.0.0.1:8760"):
        self.url = url.rstrip("/")
        path = Path(key_file)
        if path.is_file():
            self.key = path.read_bytes()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.key = secrets.token_bytes(32)
            path.write_bytes(self.key)
            os.chmod(path, 0o600)

    def issue(self, server: str, user_id: str, profile: str, groups: tuple[str, ...] | list[str]) -> str:
        payload = {"s": server, "u": user_id, "p": profile, "g": list(groups)[:50], "x": int(time.time()) + GRANT_SECONDS,
                   "h": self.url}
        body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        return body + "." + hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()

    def check(self, grant: str) -> dict:
        body, _, sig = grant.partition(".")
        if not body or not hmac.compare_digest(sig, hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()):
            raise HTTPException(401, "invalid grant")
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if payload.get("x", 0) < time.time() or not payload.get("u") or not payload.get("s"):
            raise HTTPException(401, "expired grant")
        return payload


def memory_name(server: str, user_id: str, group: str = "") -> str:
    """The memory of [server] for a person ("m…") or a group ("n…"); never one of the gateway's ("u…", "g…")."""
    if group:
        return "n" + hashlib.sha256(f"{server}:group:{group}".encode()).hexdigest()[:12] + "_" + server
    return "m" + hashlib.sha256(f"{server}:user:{user_id}".encode()).hexdigest()[:12] + "_" + server


def router(grants: Grants, store, memory_url: str, servers: set[str], memory_token: str = "") -> APIRouter:
    """[servers]: the MCP servers allowed to keep data."""
    api = APIRouter(prefix="/mcp-data")

    def who(request: Request) -> dict:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            raise HTTPException(401, "grant required")
        g = grants.check(auth[7:].strip())
        if g["s"] not in servers:
            raise HTTPException(403, "this server may not keep data")
        return g

    def owner(g: dict, group: str) -> str:
        if not group:
            return g["u"]
        if group not in g.get("g", []):
            raise HTTPException(403, "not a member of this group")
        return f"space:group.{group}"

    def kind_of(g: dict, kind: str) -> str:
        if not KIND.fullmatch(kind):
            raise HTTPException(400, "invalid kind")
        return f"mcp.{g['s']}.{kind}"

    def need_store():
        if store is None:
            raise HTTPException(503, "no store configured")
        return store

    @api.get("/whoami")
    async def whoami(request: Request):
        g = who(request)
        return {"server": g["s"], "user": g["u"], "profile": g.get("p", "user"), "groups": g.get("g", [])}

    @api.get("/entities/{kind}")
    async def list_entities(kind: str, request: Request, group: str = ""):
        g = who(request)
        return {"items": await need_store().list(kind_of(g, kind), owner(g, group))}

    @api.put("/entities/{kind}/{entity_id}")
    async def save_entity(kind: str, entity_id: str, request: Request, group: str = ""):
        g = who(request)
        if not ENTITY_ID.fullmatch(entity_id):
            raise HTTPException(400, "invalid id")
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "JSON object expected")
        if not isinstance(data, dict):
            raise HTTPException(400, "JSON object expected")
        data = {**data, "id": entity_id, "updatedAt": int(data.get("updatedAt") or time.time() * 1000)}
        await need_store().save(kind_of(g, kind), entity_id, data, owner(g, group))
        return {"saved": True}

    @api.delete("/entities/{kind}/{entity_id}")
    async def delete_entity(kind: str, entity_id: str, request: Request, group: str = ""):
        g = who(request)
        if not ENTITY_ID.fullmatch(entity_id):
            raise HTTPException(400, "invalid id")
        await need_store().delete(kind_of(g, kind), entity_id, owner(g, group))
        return {"deleted": True}

    async def memory(method: str, g: dict, group: str, path: str, body: Any = None) -> Any:
        if not memory_url:
            raise HTTPException(503, "no memory configured")
        if group and group not in g.get("g", []):
            raise HTTPException(403, "not a member of this group")
        name = memory_name(g["s"], g["u"], group)
        async with httpx.AsyncClient(timeout=30, headers=auth_headers(memory_token)) as client:
            r = await client.request(method, f"{memory_url.rstrip('/')}/memories/{name}{path}", json=body)
        if r.status_code >= 400:
            raise HTTPException(r.status_code if r.status_code < 500 else 502, "memory error")
        return r.json()

    @api.post("/memory/search")
    async def memory_search(request: Request, group: str = ""):
        g, body = who(request), await request.json()
        found = await memory("POST", g, group, "/search", {"query": str(body.get("query", ""))[:500],
                                                            "n": max(1, min(int(body.get("n", 5)), 20))})
        return {"results": found.get("results", [])}

    @api.post("/memory/store")
    async def memory_store(request: Request, group: str = ""):
        g, body = who(request), await request.json()
        text = str(body.get("text", "")).strip()[:2000]
        if not text:
            raise HTTPException(400, "empty text")
        return await memory("POST", g, group, "/store", {"text": text, "kind": "fact"})

    @api.get("/memory/items")
    async def memory_items(request: Request, group: str = "", limit: int = 200):
        return await memory("GET", who(request), group, f"/items?limit={max(1, min(limit, 500))}")

    @api.delete("/memory/items/{item_id}")
    async def memory_forget(item_id: str, request: Request, group: str = ""):
        if not ENTITY_ID.fullmatch(item_id):
            raise HTTPException(400, "invalid id")
        return await memory("DELETE", who(request), group, f"/items/{item_id}")

    return api
