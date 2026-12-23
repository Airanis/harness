"""Documents kept in memory: "keep this plan", "show me my diving licence".

A photo (or a PDF) the person sends is read by the model (a vision model for a photo, the text for a PDF), then
kept in their memory by the memory service as a "document" item: the file itself, its title, a few sentences found
later by meaning, and the fields read on it (number, level, dates…). Showing one draws a gallery widget whose images
are loaded by the app through the gateway, which scopes the memory to the person: only its owner can open it.

Kept in the first memory of the chat request (the project's, else the person's own); searched in all of them.
Settings ([extensions.documents]): model = "" (the default model; it must read images), file_url =
"/api/memory/memories/{memory}/items/{id}/file" (the gateway path of a document's file, {memory} without the
gateway's per-user prefix), store_side = 2560, vision_side = 1536 (pixels).
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
from typing import Annotated, Literal

from ..extensions import Context, Extension, Host, tool
from ..texts import T

logger = logging.getLogger("airanis.documents")

SCOPED = re.compile(r"^u[0-9a-f]{10}_(.+)$")       # the gateway's per-user prefix (gateway memory_scope)
WIDGET = "[AIRANIS_WIDGET]"


def _prepare(image_b64: str, store_side: int, vision_side: int) -> tuple[str, str]:
    """(image kept, as JPEG base64; smaller image for the model)."""
    from PIL import Image, ImageOps
    image = ImageOps.exif_transpose(Image.open(io.BytesIO(base64.b64decode(image_b64.split(",", 1)[-1]))))
    image = image.convert("RGB") if image.mode not in ("RGB", "L") else image

    def encode(side: int) -> str:
        img = image.copy()
        img.thumbnail((side, side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        return base64.b64encode(buf.getvalue()).decode()

    return encode(store_side), encode(vision_side)


def _pdf_text(data_b64: str) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(base64.b64decode(data_b64.split(",", 1)[-1])))
    return "\n".join((page.extract_text() or "") for page in reader.pages[:20])[:12000]


def _first_json(text: str) -> dict:
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch == "{":
            try:
                found, _ = decoder.raw_decode(text[i:])
            except ValueError:
                continue
            if isinstance(found, dict):
                return found
    return {}


class Documents(Extension):
    group = "documents"
    category = "organisation"
    label = "Documents"
    description = "Keep a photo or a PDF of a document in memory (plan, licence, manual, invoice…) and show it again later."
    hint = ("Documents in memory: keep_document keeps the photo or the PDF just sent when the person asks to keep it; "
            "show_document finds one and shows it. Never say a document is kept without the tool saying so.")
    profiles = frozenset({"user"})

    def __init__(self, **overrides):
        super().__init__(**overrides)
        self.memory = self.llm = None
        self.model = ""
        self.file_url = "/api/memory/memories/{memory}/items/{id}/file"
        self.store_side, self.vision_side = 2560, 1536
        self.target = "documents"     # the memory kept documents go to when the request names it, else the first

    def setup(self, host: Host) -> None:
        self.memory, self.llm = host.memory, host.llm
        cfg = host.config or {}
        self.model = str(cfg.get("model") or "")
        self.file_url = str(cfg.get("file_url") or self.file_url)
        self.store_side = int(cfg.get("store_side") or 2560)
        self.vision_side = int(cfg.get("vision_side") or 1536)
        self.target = str(cfg.get("memory") or self.target)

    def _target(self, ctx: Context) -> str:
        """The documents memory among the request's ("documents", or "u…_documents" from the gateway), else the first."""
        for name in ctx.memories:
            m = SCOPED.match(name)
            if (m.group(1) if m else name) == self.target:
                return name
        return ctx.memories[0]

    def allowed(self, ctx: Context) -> bool:
        return super().allowed(ctx) and self.memory is not None and bool(ctx.memories)

    def _url(self, memory: str, item_id: str) -> str:
        m = SCOPED.match(memory)
        return self.file_url.format(memory=m.group(1) if m else memory, id=item_id)

    async def _read(self, prompt: str, image: str | None = None) -> dict:
        """The model's reading: {type, title, description, fields}."""
        message = {"role": "user", "content": prompt, **({"images": [image]} if image else {})}
        out = []
        async for event in self.llm.stream([message], model=self.model or None, temperature=0.1, max_tokens=900):
            if event.get("type") == "content":
                out.append(event["text"])
        data = _first_json("".join(out))
        fields = data.get("fields") if isinstance(data.get("fields"), dict) else {}
        return {"type": str(data.get("type") or "").strip()[:40], "title": str(data.get("title") or "").strip()[:120],
                "description": str(data.get("description") or "").strip()[:1500],
                "fields": {str(k)[:60]: str(v)[:300] for k, v in fields.items() if str(v).strip()}}

    def _gallery(self, docs: list[dict], title: str) -> str:
        items = []
        for d in docs:
            url = self._url(d["memory"], d["id"])
            pdf = d.get("file_mime") == "application/pdf"
            items.append({"title": d.get("title") or T("documents.untitled"), "subtitle": "PDF" if pdf else "",
                          **({} if pdf else {"image": url}), "url": url})
        return WIDGET + json.dumps({"type": "gallery", "title": title, "data": {"items": items}}, ensure_ascii=False)

    @tool
    async def keep_document(self, ctx: Context,
                            title: Annotated[str, "A short title if the person gives one"] = "",
                            notes: Annotated[str, "What the person says about it (whose, what for)"] = "",
                            source: Annotated[Literal["photo", "pdf"], "photo: the last picture sent; pdf: the last PDF sent"] = "photo") -> str:
        """Keeps the photo or the PDF just sent (plan, licence, card, manual, invoice, contract…) to find and show it
        later. Only when the person asks to keep, remember or file it. The file is read by itself: copy nothing."""
        target = self._target(ctx)
        pdf = next((f for f in reversed(ctx.files) if str(f.get("type", "")).endswith("pdf")
                    or str(f.get("name", "")).lower().endswith(".pdf")), None)
        extra = "".join([T("documents.given_title", title=title) if title.strip() else "",
                         T("documents.given_notes", notes=notes) if notes.strip() else ""])
        try:
            if pdf is not None and (source == "pdf" or not ctx.images):
                name = str(pdf.get("name") or "document.pdf")
                text = await asyncio.to_thread(_pdf_text, str(pdf.get("data") or ""))
                doc = await self._read(T("documents.read_pdf", name=name, text=text) + extra)
                data, mime, file_name = str(pdf.get("data") or "").split(",", 1)[-1], "application/pdf", name
            elif ctx.images:
                kept, seen = await asyncio.to_thread(_prepare, ctx.images[-1], self.store_side, self.vision_side)
                doc = await self._read(T("documents.read_image") + extra, seen)
                data, mime = kept, "image/jpeg"
                file_name = (re.sub(r"[^\w.-]+", "-", (title or doc["title"] or "document").lower()).strip("-")[:60] or "document") + ".jpg"
            else:
                return T("documents.nothing_sent")
        except Exception as exc:
            logger.warning("document reading failed: %s", type(exc).__name__)
            return T("documents.unreadable")
        doc["title"] = title.strip()[:120] or doc["title"] or T("documents.untitled")
        if not doc["description"]:
            return T("documents.unreadable")
        sentence = f"{doc['title']} ({doc['type'] or 'document'}). {doc['description']}"
        try:
            item_id = await self.memory.store_document(target, text=sentence, data_b64=data, mime=mime, title=doc["title"],
                                                       file_name=file_name, fields={"type": doc["type"], **doc["fields"]},
                                                       conversation=ctx.conversation)
        except Exception as exc:
            logger.warning("document storing failed: %s", type(exc).__name__)
            return T("documents.not_kept")
        fields = "; ".join(f"{k}: {v}" for k, v in doc["fields"].items())
        shown = {"id": item_id, "memory": target, "title": doc["title"], "file_mime": mime}
        return "\n".join(x for x in [T("documents.kept", title=doc["title"]), doc["description"], fields,
                                     self._gallery([shown], doc["title"])] if x)

    @tool(readonly=True)
    async def show_document(self, ctx: Context, query: Annotated[str, "What the person is looking for, in a few words"],
                            count: Annotated[int, "How many to show (1 to 4)"] = 1) -> str:
        """Finds documents kept in memory and shows them ("my diving licence", "the garage plan")."""
        docs = [m for m in await self.memory.matches(ctx.memories, query) if m.get("kind") == "document"]
        docs = docs[:max(1, min(4, int(count or 1)))]
        if not docs:
            return T("documents.none_found", query=query)
        lines = []
        for d in docs:
            fields = "; ".join(f"{k}: {v}" for k, v in (d.get("fields") or {}).items() if k != "type")
            lines.append(f"- {d.get('title') or T('documents.untitled')} (id {d['id']}): {d.get('text', '')}" + (f" — {fields}" if fields else ""))
        return "\n".join(lines) + "\n" + self._gallery(docs, query)

    @tool(readonly=True)
    async def list_documents(self, ctx: Context) -> str:
        """Lists the documents kept in memory (title, date, id)."""
        docs = sorted((i for i in await self.memory.items(ctx.memories) if i.get("kind") == "document"),
                      key=lambda i: str(i.get("timestamp") or ""), reverse=True)
        if not docs:
            return T("documents.none")
        return "\n".join(f"- {d.get('title') or d.get('text', '')[:60]} — {str(d.get('timestamp') or '')[:10]} (id {d['id']})"
                         for d in docs)

    @tool(confirm=True)
    async def forget_document(self, ctx: Context, id: Annotated[str, "The document's id (list_documents, show_document)"]) -> str:
        """Deletes a kept document (its file and what was read), only when the person asks."""
        for d in await self.memory.items(ctx.memories):
            if d.get("id") == id.strip() and d.get("kind") == "document":
                await self.memory.delete(d["memory"], d["id"])
                return T("documents.forgotten", title=d.get("title") or id)
        return T("documents.no_such", id=id)


EXTENSION = Documents()
