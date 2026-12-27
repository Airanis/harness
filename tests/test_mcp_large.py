"""A call with large files reaches its tool, over the network: the MCP library refuses more than 4 MB by itself."""
import asyncio
import socket

import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from airanis_mcp import McpService, tool


class Scale(McpService):
    name = "scale"

    @tool
    def weigh(self, files: list | None = None) -> str:
        """Size of the files."""
        return str(sum(len(f["data"]) for f in files or []))


@pytest.mark.parametrize("transport", ["sse", "http"])
def test_large_files(transport):
    async def run():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        service = Scale(port=port, transport=transport)
        server = uvicorn.Server(uvicorn.Config(service.asgi(), host="127.0.0.1", port=port, log_level="warning"))
        task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.05)
        client = sse_client(f"http://127.0.0.1:{port}/sse") if transport == "sse" else streamable_http_client(f"http://127.0.0.1:{port}/mcp")
        async with client as streams, ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            got = await asyncio.wait_for(session.call_tool("weigh", {"files": [{"data": "x" * 6_000_000}] * 2}), 20)
            assert got.content[0].text == "12000000"
        server.should_exit = True
        await asyncio.wait_for(task, 10)
    asyncio.run(run())


def test_limit_from_the_environment(monkeypatch):
    monkeypatch.setenv("SCALE_MCP_MAX_MB", "2")
    assert Scale().mcp.settings.max_request_body_size == 2 * 1024 * 1024
