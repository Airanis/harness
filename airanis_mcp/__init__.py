"""Airanis MCP: a base class for MCP servers the harness (or any MCP client) can use.

Subclass McpService, mark methods with @tool, run it:

    from typing import Annotated
    from airanis_mcp import McpService, tool

    class Dice(McpService):
        name = "dice"
        instructions = "Dice for board games."
        port = 8401

        @tool
        def roll(self, sides: Annotated[int, "Faces of the die"] = 6) -> str:
            '''Roll one die.'''
            return str(random.randint(1, sides))

    if __name__ == "__main__":
        Dice().run()

Settings come from the class, then from the environment, prefixed by the service name in capitals:
DICE_MCP_HOST, DICE_MCP_PORT, DICE_MCP_TRANSPORT ("sse" or "http") and DICE_MCP_TOKEN (bearer token required from
clients; empty = none, acceptable only when the server listens on 127.0.0.1), DICE_MCP_MAX_MB (largest call accepted).

Every server also answers GET /health.

Files: a tool that makes a file (a map, a chart, an image) returns self.file(data, name, type, title) in its answer;
the harness keeps it in the person's Creations and the apps show it under the answer.

Long jobs: a tool that cannot finish in time starts the work with self.start_job(title, work) and returns what it
gives back at once. The harness then shows the job in the apps' "work in progress" and asks job_status (added to
every server) until it ends:

    @tool
    async def render(self, prompt: str) -> str:
        '''Renders a video (a few minutes).'''
        async def work(report):
            for i in range(10):
                await asyncio.sleep(30)
                report(i / 10, f"step {i + 1}/10")
            return "https://…/video.mp4"
        return self.start_job("Video", work, "Started: the video will be ready in a few minutes.")

Data: a server the harness allows to keep data (`data = true` in [mcp.<name>]) keeps documents and a memory for
the person calling, with no database of its own. A tool with an `airanis_data` parameter receives a grant (the
model never sees it):

    @tool
    def add(self, item: str, airanis_data: str = "") -> str:
        data = Data(airanis_data)
        lst = data.get("list", "main", group="family") or {"items": []}
        lst["items"].append(item)
        data.save("list", "main", lst, group="family")
        data.remember(f"bought {item}")                  # this server's memory of this person
        return "Added."

Widgets: a tool whose result is better seen than read (a table, a chart, a tablature, points on a map) returns
self.widget(type, data, title, text): the apps draw it under the answer and in mini-apps' screens; the model reads
only [text]. Types and their data: airanis_harness/widgets.py.

Commands: people can call a tool themselves with "/" in the apps, without the model. Say what it expects:
@tool(text="instruction", needs=["image"]) puts what they write in `instruction` and gives the latest picture of the
conversation (kinds: image, sound, video, document; takes=[...] for those it can do without). Undeclared, it is guessed from
the parameters.

Device: a tool that needs a picture, a barcode or the phone's position returns self.ask("barcode", "the product"); the app opens the
scanner after the answer and sends the code in the next message.
"""
from __future__ import annotations

import asyncio
import functools
import hmac
import io
import json
import logging
import os
import re
import time
import uuid
from typing import Awaitable, Callable

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

from airanis_harness.schema import marked_tools, tool

__all__ = ["Data", "McpService", "tool"]
logger = logging.getLogger("airanis.mcp")


def _threaded(method: Callable) -> Callable:
    """A plain (not async) tool runs in a thread: a slow download or computation does not block the other calls."""
    if asyncio.iscoroutinefunction(method):
        return method

    @functools.wraps(method)
    async def run(*args, **kwargs):
        return await asyncio.to_thread(method, *args, **kwargs)
    return run


class Data:
    """Documents and memory of this server for the person calling, through the harness (its /mcp-data routes).
    [grant]: the tool's `airanis_data` argument. group="family": the data of one of the person's groups instead of
    theirs (the harness checks they belong to it). Blocking calls: use them in plain (threaded) tools."""

    def __init__(self, grant: str, timeout: float = 20):
        import base64
        self.grant, self.timeout, self.info = grant or "", timeout, {}
        if self.grant:
            body = self.grant.partition(".")[0]
            try:
                self.info = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            except ValueError:
                self.info = {}
        self.url = (os.environ.get("AIRANIS_DATA_URL") or self.info.get("h", "")).rstrip("/")

    @property
    def available(self) -> bool:
        """False when the harness gave no grant (server not allowed to keep data, nobody signed in, another client)."""
        return bool(self.grant and self.url)

    @property
    def groups(self) -> list[str]:
        """The person's groups (family…), as the harness signed them."""
        return list(self.info.get("g") or [])

    @property
    def profile(self) -> str:
        return self.info.get("p", "user")

    def _call(self, method: str, path: str, group: str = "", body=None):
        import httpx
        if not self.available:
            raise PermissionError("no data grant: this server may not keep data for this caller")
        r = httpx.request(method, f"{self.url}/mcp-data{path}", params={"group": group} if group else None, json=body,
                          headers={"Authorization": f"Bearer {self.grant}"}, timeout=self.timeout)
        if r.status_code >= 400:
            raise PermissionError(f"data refused ({r.status_code})") if r.status_code in (401, 403) \
                else RuntimeError(f"data error ({r.status_code})")
        return r.json()

    # Documents of a kind of this server ("list", "product"…), as JSON objects.
    def list(self, kind: str, group: str = "") -> list[dict]:
        return [d for d in self._call("GET", f"/entities/{kind}", group).get("items", []) if isinstance(d, dict)]

    def get(self, kind: str, doc_id: str, group: str = "") -> dict | None:
        return next((d for d in self.list(kind, group) if d.get("id") == doc_id), None)

    def save(self, kind: str, doc_id: str, doc: dict, group: str = "") -> None:
        self._call("PUT", f"/entities/{kind}/{doc_id}", group, {**doc, "updatedAt": int(time.time() * 1000)})

    def delete(self, kind: str, doc_id: str, group: str = "") -> None:
        self._call("DELETE", f"/entities/{kind}/{doc_id}", group)

    # This server's memory of the person (or group), searched by meaning.
    def remember(self, text: str, group: str = "") -> None:
        self._call("POST", "/memory/store", group, {"text": text})

    def recall(self, query: str, n: int = 5, group: str = "") -> list[str]:
        return [str(t) for t in self._call("POST", "/memory/search", group, {"query": query, "n": n}).get("results", [])]

    def memories(self, group: str = "") -> list[dict]:
        return self._call("GET", "/memory/items", group).get("items", [])

    def forget(self, item_id: str, group: str = "") -> None:
        self._call("DELETE", f"/memory/items/{item_id}", group)


class McpService:
    name: str = ""
    instructions: str = ""
    host: str = "127.0.0.1"
    port: int = 8000
    transport: str = "sse"           # "sse" (path /sse) or "http" (streamable HTTP, path /mcp)
    # Largest call accepted, in MB. The files of a call travel in it, in base64 (a picture twice: images_base64 and files);
    # the MCP library stops at 4 MB by itself, and an SSE caller then waits until its timeout.
    max_mb: int = 160

    def __init__(self, *, host: str | None = None, port: int | None = None, transport: str | None = None,
                 token: str | None = None):
        if not self.name:
            raise ValueError(f"{type(self).__name__}: name is required")
        prefix = re.sub(r"\W", "_", self.name).upper() + "_MCP_"
        env = os.environ
        self.host = host or env.get(prefix + "HOST") or type(self).host
        self.port = int(port or env.get(prefix + "PORT") or type(self).port)
        self.transport = transport or env.get(prefix + "TRANSPORT") or type(self).transport
        self.token = token if token is not None else env.get(prefix + "TOKEN", "")
        if self.transport not in ("sse", "http"):
            raise ValueError(f"unknown transport {self.transport!r}")
        self.mcp = FastMCP(self.name, instructions=self.instructions or None, host=self.host, port=self.port,
                           max_request_body_size=int(env.get(prefix + "MAX_MB") or type(self).max_mb) * 1024 * 1024)
        self.jobs: dict[str, dict] = {}
        for tool_name, (method, schema) in marked_tools(self).items():
            hints = schema.get("annotations")
            self.mcp.add_tool(_threaded(method), name=tool_name, description=schema["description"],
                              annotations=ToolAnnotations(**hints) if hints else None,
                              meta={"airanis/input": schema["input"]} if schema.get("input") else None)
        self.mcp.add_tool(self.job_status, name="job_status",
                          description="State of a long job started by this server (used by the harness).")
        self.setup()

    # Files -------------------------------------------------------------------------------------------------------

    @staticmethod
    def file(data: bytes, name: str, content_type: str, title: str = "", series: dict | None = None,
             again: dict | None = None) -> str:
        """A file the tool gives the person (a map, a chart, an image…): put it in the tool's answer. The harness keeps
        it in the person's Creations, shows it under the answer and gives the model a short line instead. [series]: {"id", "name", "label"} for files that differ by one setting only
        (same id, the setting's name, its value here): the apps show their pictures as one, with a slider.
        [again]: {"args", "said"}, what asks for this file alone when one call makes several: "Redo" uses it."""
        import base64
        return "[AIRANIS_FILE]" + json.dumps({"name": name, "type": content_type, "title": title,
                                              "data": base64.b64encode(data).decode(), **({"series": series} if series else {}),
                                              **({"again": again} if again else {})})

    @staticmethod
    def widget(kind: str, data: dict, title: str = "", text: str = "") -> str:
        """A result the apps draw (a table, a chart, a tablature…, see airanis_harness/widgets.py for the types): put
        it in the tool's answer. The model reads [text] (a short summary: write what it needs to answer), the person
        sees the widget under the answer, or in a mini-app's screen."""
        return "[AIRANIS_WIDGET]" + json.dumps({"type": kind, "title": title, "data": data, "text": text},
                                               ensure_ascii=False)

    @staticmethod
    def mosaic(frames: list[dict], title: str = "", text: str = "", columns: int = 0) -> str:
        """A "mosaic" widget: pictures of a video at their times, in a grid (see airanis_harness/widgets.py). Each frame
        is {"image": JPEG bytes or a URL, "t": seconds, "label": str, "url": str, "prompt": str}; bytes are sent inside
        the widget, made smaller (then fewer) until it fits."""
        import base64
        frames = [f for f in frames if f.get("image")]
        for width, quality in ((320, 72), (240, 65), (180, 60), (180, 50)):
            items = [MCPMosaic.item(f, width, quality) for f in frames]
            data = {"frames": items, **({"columns": int(columns)} if columns else {})}
            if len(json.dumps(data)) <= MCPMosaic.LIMIT:
                return McpService.widget("mosaic", data, title, text)
        while frames and len(json.dumps({"frames": items})) > MCPMosaic.LIMIT:
            frames = frames[::2]
            items = [MCPMosaic.item(f, 180, 50) for f in frames]
        return McpService.widget("mosaic", {"frames": items, **({"columns": int(columns)} if columns else {})}, title, text)

    @staticmethod
    def ask(kind: str, prompt: str = "", text: str = "") -> str:
        """The tool's answer when it needs something from the person's device: kind "photo", "barcode" or "location".
        The app opens the camera or the scanner, or reads the phone's position, after the answer and sends the result
        in the next message ([text]: what the model should know meanwhile)."""
        return json.dumps({"airanis_ask": {"kind": kind, "prompt": prompt}, "text": text}, ensure_ascii=False)

    # Long jobs ---------------------------------------------------------------------------------------------------

    def start_job(self, title: str, work: Callable[[Callable[[float | None, str], None]], Awaitable[str]],
                  answer: str = "", hours: float = 0) -> str:
        """Runs work(report) in the background; report(fraction, message) tells its progress, its return value is
        the result. Returns the tool's answer, with the line the harness follows."""
        job_id = uuid.uuid4().hex[:12]
        job = self.jobs[job_id] = {"status": "running", "progress": None, "message": "", "result": "",
                                   "started": time.time()}

        def report(fraction: float | None = None, message: str = "") -> None:
            if fraction is not None:
                job["progress"] = max(0.0, min(1.0, float(fraction)))
            if message:
                job["message"] = message[:300]

        async def run() -> None:
            try:
                job.update(status="done", result=str(await work(report) or ""), progress=1.0)
            except Exception as exc:
                logger.warning("%s: job %s failed: %s", self.name, job_id, exc)
                job.update(status="failed", message=str(exc)[:300] or type(exc).__name__)
            job["ended"] = time.time()

        job["task"] = asyncio.get_running_loop().create_task(run())
        for k in [k for k, j in self.jobs.items() if j.get("ended") and time.time() - j["ended"] > 86400]:
            self.jobs.pop(k, None)
        mark = "[AIRANIS_JOB]" + json.dumps({"id": job_id, "title": title, **({"hours": hours} if hours else {})},
                                            ensure_ascii=False)
        return f"{answer}\n{mark}" if answer else mark

    def job_status(self, job: str) -> str:
        """State of a long job: {"status": running|done|failed|unknown, "progress", "message", "result"}."""
        found = self.jobs.get(job)
        if found is None:
            return json.dumps({"status": "unknown", "message": "no such job (server restarted?)"})
        return json.dumps({k: found[k] for k in ("status", "progress", "message", "result")}, ensure_ascii=False)

    def setup(self) -> None:
        """Open databases, read files… Called once, at construction."""

    def health(self) -> dict:
        """Returned by GET /health; override to report more."""
        return {"ok": True, "name": self.name}

    def asgi(self):
        app = self.mcp.sse_app() if self.transport == "sse" else self.mcp.streamable_http_app()

        async def health(_: Request):
            return JSONResponse(self.health())
        app.add_route("/health", health, methods=["GET"])
        if not self.token:
            return app
        expected = f"Bearer {self.token}".encode()

        async def guarded(scope, receive, send):
            if scope["type"] == "http" and scope.get("path") != "/health":
                auth = dict(scope.get("headers") or []).get(b"authorization", b"")
                if not hmac.compare_digest(auth, expected):
                    return await JSONResponse({"detail": "token required"}, status_code=401)(scope, receive, send)
            await app(scope, receive, send)
        return guarded

    def run(self) -> None:
        import uvicorn
        if not self.token and self.host not in ("127.0.0.1", "localhost", "::1"):
            logger.warning("%s listens on %s without a token: anyone on the network can call its tools",
                           self.name, self.host)
        uvicorn.run(self.asgi(), host=self.host, port=self.port, log_level="warning")


class MCPMosaic:
    """The frames of McpService.mosaic, as the widget carries them."""
    LIMIT = 240 * 1024     # under the harness' 256 KB for a widget

    @staticmethod
    def item(frame: dict, width: int, quality: int) -> dict:
        import base64
        out = {k: frame[k] for k in ("t", "label", "url", "prompt") if frame.get(k) not in (None, "")}
        image = frame["image"]
        if isinstance(image, (bytes, bytearray)):
            try:
                from PIL import Image
                img = Image.open(io.BytesIO(image)).convert("RGB")
                if img.width > width:
                    img = img.resize((width, max(1, round(img.height * width / img.width))), Image.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=quality, optimize=True)
                image = buf.getvalue()
            except Exception:  # noqa: BLE001  no Pillow, or not a picture Pillow reads: sent as it is
                pass
            image = "data:image/jpeg;base64," + base64.b64encode(bytes(image)).decode()
        out["image"] = image
        return out
