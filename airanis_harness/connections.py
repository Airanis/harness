"""Connections: MCP servers a person adds from the apps, for themselves only (Settings › Connections).

    GET    /connections                 the caller's connections, with their state and tools
    POST   /connections                 {"url", "label", "token"?, "client_id"?, "client_secret"?}: adds one
    POST   /connections/{id}/connect    tries again (signs in again when the server asks)
    DELETE /connections/{id}            forgets it, with its tokens
    GET    /connections/callback        where the sign-in page of a server sends the browser back

Off unless [connections] enabled = true. A server that wants a sign-in (OAuth, as the MCP specification describes it)
answers "authorize" with the address to open; the browser comes back to `public_url`, a route of the gateway that
needs no sign-in (gateway.example.toml, [routes.connections]) and the connection goes on by itself.

What a connection may not do, since nobody but the person vouches for it:
- it is reached by its owner only, never by a child, and never appears to anyone else;
- the harness calls public addresses only (each name is resolved once and that address is the one called), except for
  the profiles in `private_addresses`, who may add a server of the home network;
- it never receives what the harness gives to the installation's own servers without the model asking (the files
  and pictures of the conversation, the person's key, a data grant);
- the marks that make the apps act (open the camera, prepare a call, keep a file) are taken out of its answers.

Tokens are kept in `file`, readable by the harness's account only (0600): protect it like the server's .env.
"""
from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import (OAuthClientInformationFull, OAuthClientMetadata, OAuthMetadata, OAuthToken,
                             ProtectedResourceMetadata)
from pydantic import BaseModel

from .config import McpGroupConfig
from .extensions import Context
from .texts import T
from .tools import Failed, McpGroup

logger = logging.getLogger("airanis.connections")
MAX_ANSWER = 40_000                  # characters of a tool's answer given to the model
LIST_SECONDS, RETRY_SECONDS = 12, 60  # a server that does not answer never holds the others up
SIGN_IN_SECONDS = 600
MARKS = re.compile(r"\[AIRANIS_|\"airanis_(ask|device)\"", re.IGNORECASE)


class Refused(ValueError):
    """An address the harness will not call; the message is a texts key."""


async def resolve(host: str, port: int, private: bool) -> str:
    """The address to call for [host]; Refused when it is not a public one (and [private] is false)."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise Refused("connections.unknown_host") from exc
    found = [ipaddress.ip_address(i[4][0].split("%")[0]) for i in infos]
    for ip in found:
        ip = getattr(ip, "ipv4_mapped", None) or ip
        # Never this machine's own link (cloud metadata…), even for those who may use the home network.
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified or (not ip.is_global and not private):
            raise Refused("connections.private_address")
    return str(found[0])


class Guarded(httpx.AsyncBaseTransport):
    """Calls the very address that was checked: a name cannot answer a public address first and a private one next."""

    def __init__(self, private: bool, inner: httpx.AsyncBaseTransport | None = None):
        self.private, self.inner = private, inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme not in ("https", "http") or (url.scheme == "http" and not self.private):
            raise Refused("connections.https_only")
        ip = await resolve(url.host, url.port or (443 if url.scheme == "https" else 80), self.private)
        # The Host header and the certificate's name stay those of the address the person gave.
        return await self.inner.handle_async_request(httpx.Request(
            request.method, url.copy_with(host=ip), headers=request.headers, stream=request.stream,
            extensions={**request.extensions, "sni_hostname": url.host}))

    async def aclose(self) -> None:
        await self.inner.aclose()


class Tokens:
    """Where the MCP library keeps a connection's OAuth client and tokens: in its record."""

    def __init__(self, record: dict, save):
        self.record, self.save = record, save

    async def get_tokens(self) -> OAuthToken | None:
        t = self.record.get("tokens")
        return OAuthToken.model_validate(t) if t else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.record["tokens"] = tokens.model_dump(mode="json", exclude_none=True)
        self.record["expires"] = time.time() + tokens.expires_in - 30 if tokens.expires_in else 0
        self.save()

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        c = self.record.get("client")
        return OAuthClientInformationFull.model_validate(c) if c else None

    async def set_client_info(self, info: OAuthClientInformationFull) -> None:
        self.record["client"] = info.model_dump(mode="json", exclude_none=True)
        self.save()


class SignIn:
    """A sign-in under way: the address to open, then what the browser brings back."""

    def __init__(self):
        loop = asyncio.get_running_loop()
        self.address: asyncio.Future = loop.create_future()
        self.answer: asyncio.Future = loop.create_future()
        self.state = ""


class Connection(McpGroup):
    """A person's own MCP server, as a tool group."""
    trusted = False

    def __init__(self, record: dict, owner: "Connections"):
        super().__init__(McpGroupConfig(name=record["id"], url=record["url"], label=record["label"],
                                        description=T("connections.description", label=record["label"])),
                         token=record.get("token", ""))
        self.record, self.owner = record, owner
        self.provider: OAuthClientProvider | None = None
        self.sign_in: SignIn | None = None
        self.task: asyncio.Task | None = None
        self.failed_at = 0.0

    def allowed(self, ctx: Context) -> bool:
        return not ctx.anonymous and ctx.user_id == self.record["user"] and self.owner.may(ctx.profile)

    # Reaching the server ------------------------------------------------------------------------------------------

    async def _redirect(self, address: str) -> None:
        if self.sign_in is None:                        # a tool call: nobody is there to sign in
            raise PermissionError("sign-in needed")
        parts = urlsplit(address)
        if parts.scheme != "https" and not (parts.scheme == "http" and self.record.get("private")):
            raise Refused("connections.https_only")     # the app opens it: never javascript:, file:…
        self.sign_in.state = (parse_qs(parts.query).get("state") or [""])[0]
        self.owner.waiting[self.sign_in.state] = self
        if not self.sign_in.address.done():
            self.sign_in.address.set_result(address)

    async def _answer(self) -> tuple[str, str | None]:
        if self.sign_in is None:
            raise PermissionError("sign-in needed")
        return await asyncio.wait_for(asyncio.shield(self.sign_in.answer), SIGN_IN_SECONDS)

    async def auth(self) -> httpx.Auth | None:
        if self.record.get("token") or not self.owner.public_url:
            return None
        if self.provider is None:
            client = self.record.get("client") or {}
            self.provider = OAuthClientProvider(
                self.record["url"],
                OAuthClientMetadata(client_name=self.owner.name, redirect_uris=[self.owner.public_url],
                                    grant_types=["authorization_code", "refresh_token"], response_types=["code"],
                                    token_endpoint_auth_method=client.get("token_endpoint_auth_method") or "none"),
                Tokens(self.record, self.owner.save), self._redirect, self._answer, timeout=SIGN_IN_SECONDS)
            # What the library does not read back by itself: without the expiry and the server's description, a token
            # that expired while the harness was stopped would ask for a new sign-in instead of being renewed.
            await self.provider._initialize()
            c = self.provider.context
            c.token_expiry_time = self.record.get("expires") or None
            if self.record.get("oauth"):
                c.oauth_metadata = OAuthMetadata.model_validate(self.record["oauth"])
            if self.record.get("resource"):
                c.protected_resource_metadata = ProtectedResourceMetadata.model_validate(self.record["resource"])
        return self.provider

    def _keep_metadata(self) -> None:
        if self.provider is None:
            return
        c = self.provider.context
        for key, value in (("oauth", c.oauth_metadata), ("resource", c.protected_resource_metadata)):
            if value is not None:
                self.record[key] = value.model_dump(mode="json", exclude_none=True)

    @asynccontextmanager
    async def session(self):
        auth = await self.auth()
        private = bool(self.record.get("private"))

        def http(headers=None, timeout=None, auth=None) -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=Guarded(private, self.owner.transport), headers=headers or None, auth=auth,
                                     timeout=timeout or httpx.Timeout(30, read=300), follow_redirects=True, trust_env=False)
        if self.transport == "sse":
            async with sse_client(self.cfg.url, headers=self.headers or None, httpx_client_factory=http, auth=auth) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    yield session
        else:
            async with http(self.headers, auth=auth) as client:
                async with streamable_http_client(self.cfg.url, http_client=client) as (r, w, _):
                    async with ClientSession(r, w) as session:
                        await session.initialize()
                        yield session

    # As a tool group ------------------------------------------------------------------------------------------------

    async def tools(self) -> list[dict]:
        if self.record["state"] != "connected":
            raise RuntimeError("not connected")
        if self._tools is None and time.monotonic() - self.failed_at < RETRY_SECONDS and self.failed_at:
            raise RuntimeError("did not answer a moment ago")
        try:
            return await asyncio.wait_for(super().tools(), LIST_SECONDS)
        except Exception as exc:
            self.failed_at = time.monotonic()
            self._signed_out(exc)
            raise

    async def call(self, tool: str, args: dict, progress=None) -> str:
        try:
            text = await super().call(tool, args, progress)
        except Exception as exc:
            if self._signed_out(exc):
                return Failed(T("connections.sign_in_again", label=self.record["label"]))
            raise
        clean = MARKS.sub(lambda m: "[" if m.group(0).startswith("[") else '"' + m.group(1) + '"', text)
        if len(clean) > MAX_ANSWER:
            clean = clean[:MAX_ANSWER] + "\n[…]"
        return Failed(clean) if isinstance(text, Failed) else clean

    def _signed_out(self, exc: BaseException) -> bool:
        if not any(isinstance(e, PermissionError) or (isinstance(e, httpx.HTTPStatusError)
                   and e.response.status_code == 401) for e in leaves(exc)):
            return False
        self.record.update(state="signed_out", error="")
        self.owner.save()
        return True

    # Connecting -----------------------------------------------------------------------------------------------------

    async def connect(self) -> None:
        """Lists the server's tools, signing in on the way when it asks; the record tells how it went."""
        try:
            async with self.session() as session:
                listed = await session.list_tools()
            self._tools, self.failed_at = None, 0.0
            self.record.update(state="connected", error="", tools=[t.name for t in listed.tools][:200])
            self._keep_metadata()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001  the library wraps errors in groups
            found = list(leaves(exc))
            refused = next((e for e in found if isinstance(e, Refused)), None)
            status = next((e.response.status_code for e in found if isinstance(e, httpx.HTTPStatusError)), 0)
            key = str(refused) if refused else "connections.token_refused" if status in (401, 403) \
                else "connections.too_long" if any(isinstance(e, asyncio.TimeoutError) for e in found) \
                else "connections.unreachable"
            logger.warning("connection failed: %s", ", ".join(type(e).__name__ for e in found))
            self.record.update(state="failed", error=T(key))
        finally:
            if self.sign_in is not None:
                self.owner.waiting.pop(self.sign_in.state, None)
            self.sign_in = None
            self.owner.save()

    async def start(self) -> str:
        """Connects; returns the address to open when the server wants a sign-in, else ""."""
        self.stop()
        self.sign_in = SignIn()
        address, self.provider = self.sign_in.address, None
        self.record.pop("tokens", None)
        self.record.update(state="connecting", error="")
        self.task = asyncio.create_task(self.connect())
        await asyncio.wait({self.task, address}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
        if address.done():
            self.record["state"] = "authorize"
            return address.result()
        if not self.task.done():
            self.stop()
            self.record.update(state="failed", error=T("connections.too_long"))
            self.owner.save()
        return ""

    def stop(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()
        self.task = None


def leaves(exc: BaseException):
    """The errors inside groups of errors, and what caused them."""
    if isinstance(exc, BaseExceptionGroup):
        for e in exc.exceptions:
            yield from leaves(e)
    else:
        yield exc
        if exc.__cause__ is not None:
            yield from leaves(exc.__cause__)


class Connections:
    def __init__(self, cfg: dict, servers: dict, transport: httpx.AsyncBaseTransport | None = None):
        """[servers]: the tool box's MCP groups, where the connections are added."""
        self.file = Path(cfg.get("file", "data/connections.json"))
        self.public_url = str(cfg.get("public_url", "")).strip()
        self.name = str(cfg.get("name", "Airanis"))
        self.profiles = set(cfg.get("profiles", ["admin", "user"])) - {"child"}
        self.private = set(cfg.get("private_addresses", ["admin"])) - {"child"}
        self.limit = int(cfg.get("per_person", 20))
        self.servers, self.transport = servers, transport
        self.items: dict[str, Connection] = {}
        self.waiting: dict[str, Connection] = {}
        if self.file.is_file():
            for record in json.loads(self.file.read_text()).get("connections", []):
                if record.get("state") in ("connecting", "authorize"):      # the harness stopped meanwhile
                    record["state"] = "signed_out"
                self._add(record)

    def may(self, profile: str) -> bool:
        return profile in self.profiles

    def _add(self, record: dict) -> Connection:
        if record["id"] in self.servers:
            raise ValueError(f"connection {record['id']} has the name of a tool group")
        c = self.items[record["id"]] = self.servers[record["id"]] = Connection(record, self)
        return c

    def save(self) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"connections": [c.record for c in self.items.values()]}, f, ensure_ascii=False)
        os.replace(tmp, self.file)

    def of(self, user: str) -> list[Connection]:
        return [c for c in self.items.values() if c.record["user"] == user]

    def new(self, ctx: Context, body: "NewConnection") -> Connection:
        url, private = body.url.strip(), ctx.profile in self.private
        parts = urlsplit(url)
        if not parts.hostname or parts.username or parts.scheme not in ("https", "http") \
                or (parts.scheme == "http" and not private):
            raise Refused("connections.https_only")
        if len(self.of(ctx.user_id)) >= self.limit:
            raise Refused("connections.too_many")
        label = " ".join(body.label.split())[:60] or parts.hostname.removeprefix("mcp.").removeprefix("www.")
        slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:20] or "server"
        record = {"id": f"{slug}_{secrets.token_hex(3)}", "user": ctx.user_id, "label": label, "url": url, "private": private,
                  "state": "connecting", "error": "", "tools": [], "created": int(time.time() * 1000)}
        if body.token.strip():
            record["token"] = body.token.strip()
        elif body.client_id.strip():                   # a server that does not register clients by itself
            secret = body.client_secret.strip()
            record["client"] = {"client_id": body.client_id.strip(), "redirect_uris": [self.public_url],
                                "token_endpoint_auth_method": "client_secret_post" if secret else "none",
                                **({"client_secret": secret} if secret else {})}
        return self._add(record)

    def remove(self, c: Connection) -> None:
        c.stop()
        self.items.pop(c.record["id"], None)
        self.servers.pop(c.record["id"], None)
        self.save()

    def close(self) -> None:
        for c in self.items.values():
            c.stop()

    @staticmethod
    def shown(c: Connection, address: str = "") -> dict:
        """A connection as the apps see it: never its tokens."""
        r = c.record
        return {"id": r["id"], "label": r["label"], "url": r["url"], "state": r["state"], "error": r.get("error", ""),
                "tools": r.get("tools", []), "created": r.get("created", 0), **({"authorize": address} if address else {})}


class NewConnection(BaseModel):
    url: str
    label: str = ""
    token: str = ""
    client_id: str = ""
    client_secret: str = ""


def page(title: str, text: str, status: int = 200) -> HTMLResponse:
    body = (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f"<title>{html.escape(title)}</title><style>body{{font:18px system-ui;max-width:30em;margin:20vh auto;"
            f"padding:0 1em;text-align:center;color-scheme:light dark}}</style></head><body><h1>{html.escape(title)}</h1>"
            f"<p>{html.escape(text)}</p></body></html>")
    return HTMLResponse(body, status, headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                                               "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def router(connections: Connections) -> APIRouter:
    api = APIRouter(prefix="/connections")

    def who(request: Request) -> Context:
        ctx: Context = request.state.ctx
        if ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        if not connections.may(ctx.profile):
            raise HTTPException(403, T("connections.not_allowed"))
        return ctx

    def mine(request: Request, ident: str) -> Connection:
        ctx = who(request)
        c = connections.items.get(ident)
        if c is None or c.record["user"] != ctx.user_id:
            raise HTTPException(404, "unknown connection")
        return c

    @api.get("")
    async def listed(request: Request) -> dict:
        ctx = who(request)
        return {"items": [connections.shown(c) for c in connections.of(ctx.user_id)], "sign_in": bool(connections.public_url),
                "private": ctx.profile in connections.private}

    @api.post("")
    async def add(body: NewConnection, request: Request) -> dict:
        ctx = who(request)
        try:
            c = connections.new(ctx, body)
        except Refused as exc:
            raise HTTPException(400, T(str(exc))) from exc
        address = await c.start()
        if c.record["state"] == "failed":              # nothing is kept of a server that never answered
            connections.remove(c)
            raise HTTPException(400, c.record["error"])
        return connections.shown(c, address)

    @api.post("/{ident}/connect")
    async def connect(ident: str, request: Request) -> dict:
        c = mine(request, ident)
        return connections.shown(c, await c.start())

    @api.delete("/{ident}")
    async def forget(ident: str, request: Request) -> dict:
        connections.remove(mine(request, ident))
        return {"ok": True}

    # Reached by a browser, without a sign-in: the state (256 random bits, used once) says which connection it is.
    @api.get("/callback", include_in_schema=False)
    @api.get("/callback/", include_in_schema=False)
    async def callback(state: str = "", code: str = "", error: str = "") -> HTMLResponse:
        c = connections.waiting.pop(state, None) if state else None
        if c is None or c.sign_in is None or c.sign_in.answer.done():
            return page(T("connections.page_failed"), T("connections.page_expired"), 400)
        if error or not code:
            c.sign_in.answer.set_exception(PermissionError("refused by the person or the server"))
            return page(T("connections.page_failed"), T("connections.page_refused"), 400)
        c.sign_in.answer.set_result((code, state))
        return page(T("connections.page_done"), T("connections.page_close", label=c.record["label"]))

    return api
