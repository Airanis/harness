"""A network printer reached with IPP Everywhere / AirPrint, without CUPS nor a driver: found by mDNS
(_ipp._tcp.local) or given by its address. Text is laid out on A4 pages (Pillow); a PDF goes as it is when the
printer takes PDF, pictures become JPEG pages.

Used by the connectors extension (connectors.py): [extensions.connectors] printer = true, printer_url =
"ipp://192.168.1.20/ipp/print" (else the only printer found, or the one whose name holds printer_name).
"""
from __future__ import annotations

import asyncio
import io
import random
import re
import socket
import struct
import time
import unicodedata

import httpx

OP_PRINT_JOB, OP_GET_ATTRIBUTES = 0x0002, 0x000B
TAG_OPERATION, TAG_JOB, TAG_END = 0x01, 0x02, 0x03
T_INTEGER, T_BOOLEAN, T_ENUM = 0x21, 0x22, 0x23
T_NAME, T_KEYWORD, T_URI, T_CHARSET, T_LANG, T_MIME = 0x42, 0x44, 0x45, 0x47, 0x48, 0x49


def attr(tag: int, name: str, *values) -> bytes:
    out = b""
    for i, v in enumerate(values):
        raw = struct.pack(">i", int(v)) if tag in (T_INTEGER, T_ENUM) else (b"\x01" if v else b"\x00") \
            if tag == T_BOOLEAN else str(v).encode()
        n = name.encode() if i == 0 else b""
        out += struct.pack(">bh", tag, len(n)) + n + struct.pack(">h", len(raw)) + raw
    return out


def request(op: int, uri: str, operation: list[bytes] = (), job: list[bytes] = ()) -> bytes:
    body = struct.pack(">bbhi", 2, 0, op, random.randint(1, 2**31 - 1))
    body += bytes([TAG_OPERATION]) + attr(T_CHARSET, "attributes-charset", "utf-8") \
        + attr(T_LANG, "attributes-natural-language", "en") + attr(T_URI, "printer-uri", uri) + b"".join(operation)
    if job:
        body += bytes([TAG_JOB]) + b"".join(job)
    return body + bytes([TAG_END])


def response(data: bytes) -> tuple[int, dict[str, list]]:
    """Status and attributes (members of collections left out)."""
    if len(data) < 8:
        raise ValueError("truncated IPP answer")
    status, attrs, i, name, depth = struct.unpack(">h", data[2:4])[0], {}, 8, "", 0
    while i < len(data):
        tag = data[i]
        i += 1
        if tag == TAG_END:
            break
        if tag < 0x10:
            continue
        ln = struct.unpack(">h", data[i:i + 2])[0]
        n = data[i + 2:i + 2 + ln].decode("utf-8", "replace")
        i += 2 + ln
        lv = struct.unpack(">h", data[i:i + 2])[0]
        raw = data[i + 2:i + 2 + lv]
        i += 2 + lv
        if tag == 0x34:
            depth += 1
            name = n or name
            continue
        if tag == 0x37:
            depth -= 1
            continue
        if depth:
            continue
        value = struct.unpack(">i", raw)[0] if tag in (T_INTEGER, T_ENUM) and lv == 4 else (raw == b"\x01") \
            if tag == T_BOOLEAN else raw.decode("utf-8", "replace") if 0x40 <= tag <= 0x4F else raw
        name = n or name
        if name:
            attrs.setdefault(name, []).append(value)
    return status, attrs


def http_url(uri: str) -> str:
    m = re.match(r"^(ipps?|https?)://([^/:]+)(?::(\d+))?(/.*)?$", uri)
    if not m:
        raise ValueError("invalid printer address")
    scheme = "https" if m.group(1) in ("ipps", "https") else "http"
    return f"{scheme}://{m.group(2)}:{m.group(3) or 631}{m.group(4) or '/ipp/print'}"


async def ipp(uri: str, body: bytes, timeout: float = 60) -> tuple[int, dict[str, list]]:
    async with httpx.AsyncClient(timeout=timeout, verify=False, trust_env=False) as client:
        r = await client.post(http_url(uri), content=body, headers={"Content-Type": "application/ipp"})
        r.raise_for_status()
        return response(r.content)


# mDNS --------------------------------------------------------------------------------------------------------------

def _name(data: bytes, i: int) -> tuple[str, int]:
    parts, end, jumps = [], None, 0
    while True:
        ln = data[i]
        if ln == 0:
            i += 1
            break
        if ln & 0xC0 == 0xC0:
            end = i + 2 if end is None else end
            i = struct.unpack(">H", data[i:i + 2])[0] & 0x3FFF
            jumps += 1
            if jumps > 20:
                raise ValueError("DNS loop")
            continue
        parts.append(data[i + 1:i + 1 + ln].decode("utf-8", "replace"))
        i += 1 + ln
    return ".".join(parts), (end if end is not None else i)


def _records(data: bytes) -> list[tuple[str, int, bytes, int]]:
    _, _, qd, an, ns, ar = struct.unpack(">6H", data[:12])
    i = 12
    for _ in range(qd):
        _, i = _name(data, i)
        i += 4
    out = []
    for _ in range(an + ns + ar):
        name, i = _name(data, i)
        typ, _, _, ln = struct.unpack(">HHIH", data[i:i + 10])
        i += 10
        out.append((name, typ, data[i:i + ln], i))
        i += ln
    return out


def discover(service: str = "_ipp._tcp.local", wait: float = 2.5) -> list[dict]:
    """Printers answering on the local network: [{name, model, uri}]."""
    q = struct.pack(">6H", 0, 0, 1, 0, 0, 0) + b"".join(bytes([len(p)]) + p.encode() for p in service.split(".")) \
        + b"\x00" + struct.pack(">HH", 12, 0x8001)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
    s.settimeout(0.3)
    packets: list[bytes] = []
    try:
        s.bind(("", 0))
        s.sendto(q, ("224.0.0.251", 5353))
        end = time.monotonic() + wait
        while time.monotonic() < end:
            try:
                packets.append(s.recvfrom(9000)[0])
            except socket.timeout:
                continue
    finally:
        s.close()
    instances, srv, txt, addr = set(), {}, {}, {}
    for p in packets:
        try:
            recs = _records(p)
        except Exception:
            continue
        for name, typ, d, start in recs:
            if typ == 12 and name.lower() == service.lower():
                instances.add(_name(p, start)[0])
            elif typ == 33:
                srv[name] = (_name(p, start + 6)[0], struct.unpack(">H", d[4:6])[0])
            elif typ == 16:
                kv, j = {}, 0
                while j < len(d):
                    ln = d[j]
                    k, _, v = d[j + 1:j + 1 + ln].decode("utf-8", "replace").partition("=")
                    kv[k.lower()] = v
                    j += 1 + ln
                txt[name] = kv
            elif typ == 1 and len(d) == 4:
                addr[name.lower()] = socket.inet_ntoa(d)
    found = []
    for inst in instances:
        if inst not in srv:
            continue
        host, port = srv[inst]
        ip = addr.get(host.lower())
        if not ip:
            try:
                ip = socket.gethostbyname(host)
            except OSError:
                continue
        t = txt.get(inst, {})
        found.append({"name": inst.split("._ipp")[0], "model": t.get("ty", ""),
                      "uri": f"ipp://{ip}:{port}/{t.get('rp', 'ipp/print').strip('/')}"})
    return found


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


class Printer:
    def __init__(self, url: str = "", name: str = ""):
        self.url, self.name = url, name
        self._cache: tuple[float, dict | None] = (0.0, None)

    async def find(self) -> dict | None:
        if self.url:
            return {"name": self.name or "printer", "model": "", "uri": self.url}
        at, hit = self._cache
        if hit and time.monotonic() - at < 600:
            return hit
        found = await asyncio.to_thread(discover)
        key = _norm(self.name)
        choice = next((p for p in found if key and key in _norm(p["name"] + " " + p["model"])), None) \
            or (found[0] if len(found) == 1 else None)
        if choice:
            self._cache = (time.monotonic(), choice)
        return choice

    async def formats(self, uri: str) -> list[str]:
        status, attrs = await ipp(uri, request(OP_GET_ATTRIBUTES, uri, [attr(T_KEYWORD, "requested-attributes",
                                                                             "document-format-supported")]), 15)
        return [str(f) for f in attrs.get("document-format-supported", [])] if status < 0x0400 else []

    async def print(self, title: str, text: str, files: list[dict]) -> str:
        """files: [{name, type, data (bytes)}]. Returns a short report; raises on failure."""
        found = await self.find()
        if not found:
            raise RuntimeError("no printer found on the network")
        uri = found["uri"]
        formats = await self.formats(uri)
        jobs: list[tuple[bytes, str]] = []
        for f in files:
            kind = (f.get("type") or "").lower()
            if kind == "application/pdf" and "application/pdf" in formats:
                jobs.append((f["data"], "application/pdf"))
            elif kind.startswith("image/"):
                jobs.append((_jpeg_page(f["data"]), "image/jpeg"))
        if text.strip():
            jobs += [(page, "image/jpeg") for page in _text_pages(title, text)]
        if not jobs:
            raise RuntimeError("nothing printable")
        for data, fmt in jobs:
            if fmt not in formats and "application/octet-stream" not in formats:
                raise RuntimeError(f"the printer does not take {fmt}")
            body = request(OP_PRINT_JOB, uri, [attr(T_NAME, "requesting-user-name", "airanis"),
                                               attr(T_NAME, "job-name", (title or "Airanis")[:60]),
                                               attr(T_MIME, "document-format", fmt)]) + data
            status, _ = await ipp(uri, body)
            if status >= 0x0400:
                raise RuntimeError(f"the printer refused the job (IPP 0x{status:04x})")
        return f"{found['name']}: {len(jobs)}"


# Pages --------------------------------------------------------------------------------------------------------------

A4, MARGIN, DPI = (2480, 3508), 177, 300
FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans.ttf"]


def _font(points: float):
    from PIL import ImageFont
    for path in FONTS:
        try:
            return ImageFont.truetype(path, int(points * DPI / 72))
        except OSError:
            continue
    return ImageFont.load_default(size=int(points * DPI / 72))     # Pillow >= 10.1: scalable


def _jpeg(img) -> bytes:
    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=88, dpi=(DPI, DPI))
    return out.getvalue()


def _jpeg_page(data: bytes) -> bytes:
    from PIL import Image, ImageOps
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    if img.width > img.height:
        img = img.rotate(90, expand=True)
    page = Image.new("RGB", A4, "white")
    fit = ImageOps.contain(img.convert("RGB"), (A4[0] - 2 * MARGIN, A4[1] - 2 * MARGIN))
    page.paste(fit, ((A4[0] - fit.width) // 2, (A4[1] - fit.height) // 2))
    return _jpeg(page)


def _text_pages(title: str, text: str) -> list[bytes]:
    from PIL import Image, ImageDraw
    body, head = _font(11), _font(16)
    text = re.sub(r"[*_`#>]+", "", text)
    width = A4[0] - 2 * MARGIN
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    lines: list[tuple[str, object]] = [(title, head), ("", body)] if title else []
    for para in text.split("\n"):
        words, line = para.split(" "), ""
        for w in words:
            trial = f"{line} {w}".strip()
            if probe.textlength(trial, font=body) <= width:
                line = trial
            else:
                lines.append((line, body))
                line = w
        lines.append((line, body))
    pages, y, page, draw = [], MARGIN, None, None
    for line, font in lines:
        h = int(font.size * 1.35)
        if page is None or y + h > A4[1] - MARGIN:
            if page is not None:
                pages.append(_jpeg(page))
            page = Image.new("RGB", A4, "white")
            draw, y = ImageDraw.Draw(page), MARGIN
        draw.text((MARGIN, y), line, fill="black", font=font)
        y += h
    if page is not None:
        pages.append(_jpeg(page))
    return pages[:30]
