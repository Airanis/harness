"""Connectors: where the assistant (or the apps) can send something: a printer, another Airanis app (a phone, a
tablet used as a shared screen, a TV), or your own (an audio interface, a looper pedal, a label printer…).

Two families, one list:

- **Server connectors**, here: the network printer (printer.py, `printer = true`), and any of yours: subclass
  Connector, then `register(MyConnector())` in an extension module listed in [extensions] enabled.
- **Device connectors**: each Airanis app declares itself (a "device" document of the account: id, name, its own
  connectors, e.g. a USB pedal plugged into that phone). Sending to a device writes a "delivery" document for it;
  the store pushes a silent sync ([push] sync_kinds), the app shows it, reads it aloud, or hands it to its connector.

Tools: connectors_list, send_to. Routes for the apps' "Send to…": GET /connectors, POST /connectors/send.

Settings ([extensions.connectors]): printer = true, printer_url = "ipp://…", printer_name = "Smart Tank",
device_days = 60 (devices not seen for longer are left out).
"""
from __future__ import annotations

import base64
import json
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request

from ..entities import entities_for
from ..extensions import Context, Extension, Host, tool
from ..texts import T
from .printer import Printer

DEVICE, DELIVERY = "device", "delivery"
DEVICE_ACTIONS = ("notify", "show", "speak")


@dataclass
class Item:
    title: str = ""
    text: str = ""
    files: list[dict] = field(default_factory=list)      # {name, type, data (bytes)}
    action: str = ""                                     # for devices: notify, show, speak


class Connector:
    """A destination on the server. id: stable, short; accepts: "text", "image", "file"."""
    id = ""
    label = ""
    accepts: tuple[str, ...] = ("text", "image", "file")

    def available(self, ctx: Context) -> bool:
        return True

    async def send(self, ctx: Context, item: Item) -> str:
        raise NotImplementedError


_registered: dict[str, Connector] = {}


def register(connector: Connector) -> None:
    """Adds a server connector (call it when your extension module is imported)."""
    if not connector.id:
        raise ValueError("a connector needs an id")
    _registered[connector.id] = connector


class PrinterConnector(Connector):
    id, accepts = "printer", ("text", "image", "file")

    def __init__(self, printer: Printer):
        self.printer = printer
        self.label = T("connectors.printer")

    async def send(self, ctx: Context, item: Item) -> str:
        return T("connectors.printed", report=await self.printer.print(item.title, item.text, item.files))


def _norm(s: str) -> str:
    return " ".join(unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower().split())


def _ms() -> int:
    return int(time.time() * 1000)


class Connectors(Extension):
    group = "connectors"
    category = "communication"
    label = "Connectors"
    description = "Send a text, a picture or a file to the printer, another device of the account, a shared screen…"
    hint = ("connectors_list gives the destinations; send_to sends there. For a picture or a file of the conversation, "
            "set attach to true. Say what was sent where; never claim it was sent without calling send_to.")
    profiles = frozenset({"user", "child"})

    def __init__(self, **overrides):
        super().__init__(**overrides)
        self.store = None
        self.server: dict[str, Connector] = {}
        self.device_days = 60
        self.router = APIRouter()
        self.router.add_api_route("/connectors", self._route_list, methods=["GET"])
        self.router.add_api_route("/connectors/send", self._route_send, methods=["POST"])

    def setup(self, host: Host) -> None:
        config = host.config.get("connectors") if isinstance(host.config.get("connectors"), dict) else host.config
        self.store = entities_for(host)
        self.device_days = int(config.get("device_days", 60))
        if config.get("printer") or config.get("printer_url"):
            register(PrinterConnector(Printer(config.get("printer_url", ""), config.get("printer_name", ""))))
        self.server = _registered

    # Destinations --------------------------------------------------------------------------------------------

    async def targets(self, ctx: Context) -> list[dict]:
        out = [{"target": c.id, "label": c.label or c.id, "accepts": list(c.accepts), "where": "server"}
               for c in self.server.values() if c.available(ctx)]
        if self.store is not None and ctx.user_id and not ctx.anonymous:
            recent = _ms() - self.device_days * 86_400_000
            for d in await self.store.list(DEVICE, ctx.user_id):
                if not d.get("id") or int(d.get("seenAt") or d.get("updatedAt") or 0) < recent:
                    continue
                name = str(d.get("name") or d["id"])[:60]
                out.append({"target": f"device:{d['id']}", "label": name, "accepts": ["text", "image", "file"],
                            "where": "device", "actions": list(DEVICE_ACTIONS), "screen": bool(d.get("screen"))})
                for c in d.get("connectors") or []:
                    if isinstance(c, dict) and c.get("id"):
                        out.append({"target": f"device:{d['id']}/{c['id']}", "label": f"{c.get('label') or c['id']} ({name})",
                                    "accepts": list(c.get("accepts") or ["text"]), "where": "device"})
        return out

    async def find(self, ctx: Context, wanted: str) -> dict | None:
        targets = await self.targets(ctx)
        key = _norm(wanted)
        return next((t for t in targets if t["target"] == wanted), None) \
            or next((t for t in targets if _norm(t["label"]) == key), None) \
            or next((t for t in targets if key and key in _norm(t["label"])), None)

    async def deliver(self, ctx: Context, target: dict, item: Item) -> str:
        if target["where"] == "server":
            return await self.server[target["target"]].send(ctx, item)
        device, _, connector = target["target"][len("device:"):].partition("/")
        files = []
        for f in item.files[:5]:
            fid = uuid.uuid4().hex
            if not hasattr(self.store, "attach"):
                raise RuntimeError(T("connectors.no_files"))
            await self.store.attach(ctx.user_id, fid, f["data"], f.get("name") or "file", f.get("type") or "")
            files.append({"attachment": fid, "name": f.get("name") or "file", "type": f.get("type") or ""})
        doc = {"id": uuid.uuid4().hex, "to": device, "connector": connector,
               "action": item.action if item.action in DEVICE_ACTIONS else "notify", "title": item.title[:200],
               "text": item.text[:20000], "files": files, "from": T("connectors.from_assistant"),
               "createdAt": _ms(), "updatedAt": _ms(), "done": False}
        await self.store.save(DELIVERY, doc["id"], doc, ctx.user_id)
        return T("connectors.sent", target=target["label"])

    # Tools ---------------------------------------------------------------------------------------------------

    @tool(readonly=True)
    async def connectors_list(self, ctx: Context) -> str:
        """Where things can be sent: printer, the person's other devices and their connectors, a shared screen…"""
        return json.dumps(await self.targets(ctx), ensure_ascii=False) or "[]"

    @tool
    async def send_to(self, ctx: Context,
                      target: Annotated[str, "The destination, by its target id or its name (connectors_list)"],
                      text: Annotated[str, "Text to send (a list, a recipe, a message to show or read aloud)"] = "",
                      title: Annotated[str, "Short title"] = "",
                      attach: Annotated[bool, "Also send the last picture or file of the conversation"] = False,
                      action: Annotated[str, "For a device: notify (default), show (full screen), speak (read aloud)"] = "") -> str:
        """Send something to a printer, a device, a screen or another connector."""
        found = await self.find(ctx, target)
        if found is None:
            return T("connectors.unknown", target=target)
        files: list[dict] = []
        if attach:
            if ctx.files:
                f = ctx.files[-1]
                files.append({"name": f.get("name") or "file", "type": f.get("type") or "",
                              "data": base64.b64decode(f.get("data") or "")})
            elif ctx.images:
                files.append({"name": "image.jpg", "type": "image/jpeg", "data": base64.b64decode(ctx.images[-1])})
        if not text.strip() and not files:
            return T("connectors.nothing")
        try:
            return await self.deliver(ctx, found, Item(title, text, files, action))
        except Exception as exc:
            return T("connectors.failed", target=found["label"], error=str(exc) or type(exc).__name__)

    # Routes for the apps -------------------------------------------------------------------------------------

    def _caller(self, request: Request) -> Context:
        ctx = request.state.ctx
        if ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        if not self.allowed(ctx):
            raise HTTPException(403, "not allowed")
        return ctx

    async def _route_list(self, request: Request):
        return {"items": await self.targets(self._caller(request))}

    async def _route_send(self, request: Request):
        ctx = self._caller(request)
        body: dict[str, Any] = await request.json()
        found = await self.find(ctx, str(body.get("target", "")))
        if found is None:
            raise HTTPException(404, "unknown destination")
        files = [{"name": str(f.get("name") or "file")[:120], "type": str(f.get("type") or ""),
                  "data": base64.b64decode(f.get("data") or "")} for f in (body.get("files") or [])[:5] if isinstance(f, dict)]
        try:
            text = await self.deliver(ctx, found, Item(str(body.get("title", ""))[:200], str(body.get("text", ""))[:20000],
                                                       files, str(body.get("action", ""))))
        except Exception as exc:
            raise HTTPException(502, str(exc) or type(exc).__name__)
        return {"ok": True, "text": text}


EXTENSION = Connectors()
