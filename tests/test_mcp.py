import asyncio
import socket
import threading
import time

import httpx
import uvicorn
from dice_mcp import Dice

from airanis_harness.config import McpGroupConfig
from airanis_harness.extensions import Context, Registry
from airanis_harness.tools import McpGroup, ToolBox


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(service):
    server = uvicorn.Server(uvicorn.Config(service.asgi(), host="127.0.0.1", port=service.port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        try:
            httpx.get(f"http://127.0.0.1:{service.port}/health", timeout=1)
            return server
        except httpx.HTTPError:
            time.sleep(0.05)
    raise RuntimeError("MCP server did not start")


def test_dice_over_sse_through_the_toolbox():
    port = free_port()
    server = serve(Dice(port=port, token="t0k"))
    try:
        assert httpx.get(f"http://127.0.0.1:{port}/health").json() == {"ok": True, "name": "dice"}
        assert httpx.get(f"http://127.0.0.1:{port}/sse", timeout=2).status_code == 401
        group = McpGroup(McpGroupConfig(name="dice", url=f"http://127.0.0.1:{port}/sse"), token="t0k")
        box = ToolBox({"dice": group}, Registry())

        async def scenario():
            schemas = await box.schemas(["dice"])
            assert [s["name"] for s in schemas] == ["dice__roll"]
            assert schemas[0]["parameters"]["properties"]["sides"]["default"] == 6
            _, _, text = await box.call("dice__roll", {"sides": 6, "count": 3}, Context(anonymous=False), {"dice"})
            return text
        text = asyncio.run(scenario())
        assert "total" in text
    finally:
        server.should_exit = True


def test_dice_over_streamable_http():
    port = free_port()
    server = serve(Dice(port=port, transport="http", token=""))
    try:
        group = McpGroup(McpGroupConfig(name="dice", url=f"http://127.0.0.1:{port}/mcp"))
        assert group.transport == "http"
        text = asyncio.run(group.call("roll", {"sides": 2}))
        assert text in ("1", "2")
    finally:
        server.should_exit = True
