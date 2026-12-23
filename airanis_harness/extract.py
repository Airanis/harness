"""Text of a file, for clients that cannot read it themselves (the web app): POST /extract, the file as the body.

PDF (its text layer, with a "<!-- page N -->" mark before each page so the reading tools can cite pages), Word
(.docx), OpenDocument (.odt, .odp, .ods), PowerPoint (.pptx), EPUB, and any text file. A scanned PDF has no text:
the answer says so ("text" empty, "scanned": true) and the client sends the file to the tools instead.
Nothing is kept.
"""
from __future__ import annotations

import html
import io
import re
import zipfile
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Request

MAX_BYTES = 40 * 1024 * 1024
MAX_PAGES = 400
TAG = re.compile(r"<[^>]+>")


def _xml_text(xml: str, paragraph_end: str) -> str:
    return html.unescape(TAG.sub("", xml.replace(paragraph_end, "\n")))


def _zip_text(data: bytes, name: str) -> str | None:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        if name.endswith(".docx"):
            return _xml_text(z.read("word/document.xml").decode("utf-8", "replace"), "</w:p>")
        if name.endswith((".odt", ".odp", ".ods")):
            return _xml_text(z.read("content.xml").decode("utf-8", "replace"), "</text:p>")
        if name.endswith(".pptx"):
            slides = sorted((n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                            key=lambda n: int(re.findall(r"\d+", n)[-1]))
            return "\n\n".join(_xml_text(z.read(n).decode("utf-8", "replace"), "</a:p>") for n in slides)
        if name.endswith(".epub"):
            pages = sorted(n for n in names if n.endswith((".xhtml", ".html", ".htm")))
            return "\n\n".join(_xml_text(z.read(n).decode("utf-8", "replace"), "</p>") for n in pages)
    return None


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    out = []
    for i, page in enumerate(reader.pages[:MAX_PAGES], 1):
        out.append(f"<!-- page {i} -->\n{page.extract_text() or ''}")
    return "\n".join(out)


def extract(name: str, mime: str, data: bytes) -> dict:
    """{"text", "scanned"}: raises ValueError for a file it cannot read."""
    lower = name.lower()
    if mime == "application/pdf" or lower.endswith(".pdf"):
        text = _pdf_text(data)
        letters = sum(c.isalpha() for c in TAG.sub("", text))
        return {"text": text if letters >= 200 else "", "scanned": letters < 200}
    if lower.endswith((".docx", ".odt", ".odp", ".ods", ".pptx", ".epub")):
        try:
            text = _zip_text(data, lower)
        except (zipfile.BadZipFile, KeyError) as exc:
            raise ValueError("unreadable document") from exc
        if text is not None:
            return {"text": text.strip(), "scanned": False}
    if b"\x00" in data[:4096]:
        raise ValueError("binary file")
    return {"text": data.decode("utf-8", "replace"), "scanned": False}


def router() -> APIRouter:
    r = APIRouter()

    @r.post("/extract")
    async def extract_route(request: Request):
        ctx = request.state.ctx
        if ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        data = await request.body()
        if len(data) > MAX_BYTES:
            raise HTTPException(413, "file too large")
        name = unquote(request.headers.get("x-airanis-filename", ""))[:200]
        mime = (request.headers.get("content-type") or "").split(";")[0].strip()
        try:
            out = extract(name, mime, data)
        except ValueError as exc:
            raise HTTPException(415, str(exc)) from exc
        except Exception as exc:  # a broken PDF…
            raise HTTPException(422, f"unreadable: {type(exc).__name__}") from exc
        return {"name": name, "characters": len(out["text"]), **out}

    return r
