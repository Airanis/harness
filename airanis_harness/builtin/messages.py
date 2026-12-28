"""Messages between the people of the household, from the chat: "tell Mum I'll be late", "any message for me?".

The store carries them (/messages…, see airanis_store/messages.py) and applies who may write to whom; this extension
only gives the assistant the tools. Sending holds in action mode until the person confirms.
"""
from __future__ import annotations

import base64
import json
import time
import unicodedata
import uuid
from typing import Annotated

from ..entities import StoreError, entities_for
from ..extensions import Context, Extension, Host, tool
from ..mentions import slug
from ..texts import T


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", (text or "").replace("_", " ")).encode("ascii", "ignore").decode().lower()
    return " ".join(text.split())


def _out(value) -> str:
    return json.dumps(value, ensure_ascii=False)


class Messages(Extension):
    group = "messages"
    category = "communication"
    label = "Messages"
    description = "Messages to and from the other people of the household (family…)."
    hint = ("To write to someone of the household, use messages_send (find the person with messages_contacts); to "
            "know what others wrote, messages_read. Never claim a message is sent without calling the tool.")
    profiles = frozenset({"user", "child"})

    def setup(self, host: Host) -> None:
        self.store = entities_for(host)

    def mention_words(self) -> list[str]:
        return [T("messages.word")]

    async def mention_items(self, word: str, ctx: Context) -> dict:
        """The people and groups the caller may write to: "#contact:" in a message."""
        if self._ready():
            return {"items": []}
        got = await self.store.call("GET", "/messages/contacts", ctx.user_id)
        if not got.get("can_send"):
            return {"items": []}
        return {"items": [{"text": slug(c["name"]), "title": c["name"]} for c in got["contacts"]]
                + [{"text": slug(g["name"]), "title": g["name"], "detail": T("messages.group")} for g in got["groups"]]}

    async def _attached(self, ctx: Context) -> list[str]:
        """The last picture or file of the conversation, kept in the sender's attachments: its id, for the store to copy."""
        if ctx.files:
            f = ctx.files[-1]
            name, kind, data = f.get("name") or "file", f.get("type") or "", base64.b64decode(f.get("data") or "")
        elif ctx.images:
            name, kind, data = "image.jpg", "image/jpeg", base64.b64decode(ctx.images[-1])
        else:
            return []
        if not data or not hasattr(self.store, "attach"):
            return []
        fid = uuid.uuid4().hex
        await self.store.attach(ctx.user_id, fid, data, name, kind)
        return [fid]

    def _ready(self) -> str:
        return "" if self.store is not None and hasattr(self.store, "call") else T("messages.no_store")

    @tool(readonly=True)
    async def messages_contacts(self, ctx: Context) -> str:
        """The people and groups the user may write to."""
        if self._ready():
            return self._ready()
        got = await self.store.call("GET", "/messages/contacts", ctx.user_id)
        if not got.get("can_send"):
            return T("messages.may_not_send")
        return _out({"people": [c["name"] for c in got["contacts"]], "groups": [g["name"] for g in got["groups"]]})

    @tool(confirm=True)
    async def messages_send(self, ctx: Context, to: Annotated[list[str], "Names of the people or groups (see messages_contacts)"],
                            text: Annotated[str, "The message, as the user wants it said"] = "",
                            attach: Annotated[bool, "Also send the last picture or file of the conversation"] = False) -> str:
        """Sends a message to people or groups of the household, with the last picture or file of the conversation if asked."""
        if self._ready():
            return self._ready()
        got = await self.store.call("GET", "/messages/contacts", ctx.user_id)
        if not got.get("can_send"):
            return T("messages.may_not_send")
        known = {_norm(c["name"]): c["id"] for c in got["contacts"]} | {_norm(g["name"]): g["id"] for g in got["groups"]}
        known |= {_norm(c["id"].split(":")[-1]): c["id"] for c in got["contacts"]}
        targets, unknown = [], []
        for name in to or []:
            n = _norm(name)
            hit = known.get(n) or next((v for k, v in known.items() if n and (k.startswith(n) or n in k.split())), None)
            (targets.append(hit) if hit else unknown.append(name))
        if unknown or not targets:
            return T("messages.unknown", names=", ".join(unknown) or "?",
                     contacts=", ".join([c["name"] for c in got["contacts"]] + [g["name"] for g in got["groups"]]) or "-")
        files = await self._attached(ctx) if attach else []
        if attach and not files:
            return T("messages.no_file")
        try:
            sent = await self.store.call("POST", "/messages", ctx.user_id, {"to": targets, "text": text, **({"files": files} if files else {})})
        except StoreError as exc:
            return T("messages.refused", reason=exc.detail)
        return _out({"sent": True, "recipients": sent.get("recipients", len(targets)), **({"files": len(files)} if files else {})})

    @tool(readonly=True)
    async def messages_read(self, ctx: Context, unread_only: Annotated[bool, "Only the messages not read yet"] = True,
                            limit: Annotated[int, "How many, the most recent first"] = 10) -> str:
        """Messages the user received (the most recent first); marks them read."""
        if self._ready():
            return self._ready()
        items = [m for m in await self.store.list("message", ctx.user_id) if not m.get("outgoing")]
        items.sort(key=lambda m: -int(m.get("at") or 0))
        if unread_only:
            items = [m for m in items if not m.get("read")]
        shown = items[:max(1, min(limit, 50))]
        for m in shown:
            if not m.get("read"):
                await self.store.save("message", m["id"], {**m, "read": True, "updatedAt": int(m.get("updatedAt") or 0) + 1},
                                      ctx.user_id)
        return _out({"messages": [{"from": m.get("fromName") or m.get("from"), "text": m.get("text", ""),
                                   "files": [f.get("name") for f in m.get("files") or []],
                                   "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(int(m.get("at") or 0) / 1000))}
                                  for m in shown], "unread_left": max(0, len(items) - len(shown)) if unread_only else None})


EXTENSION = Messages()
