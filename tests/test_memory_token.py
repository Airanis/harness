"""The memory service's token goes with every call: from the harness itself, and for the MCP servers' data."""
import asyncio

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from airanis_harness import config
from airanis_harness.mcp_data import Grants, router
from airanis_harness.memory import MemoryClient


@pytest.fixture
def calls(monkeypatch):
    """Answers in place of the memory service, and keeps the requests it got."""
    got, real = [], httpx.AsyncClient

    def answer(request):
        got.append(request)
        return httpx.Response(200, json={"results": [], "matches": [], "items": [], "id": "d1"})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw, transport=httpx.MockTransport(answer)))
    return got


def every_call(m: MemoryClient):
    async def run():
        await m.search(["a"], "q")
        await m.consider("a", "t")
        await m.store("a", "t")
        await m.store_document("a", text="t", data_b64="", mime="image/png", title="", file_name="", fields={})
        await m.matches(["a"], "q")
        await m.items(["a"])
        await m.all_items("a")
        await m.store_meta("a", "t", "k", {})
        await m.delete("a", "i")
    asyncio.run(run())


def test_every_call_carries_the_token(calls):
    every_call(MemoryClient("http://memory", token="secret"))
    assert len(calls) == 9 and {r.headers.get("authorization") for r in calls} == {"Bearer secret"}


def test_without_a_token_nothing_is_sent(calls):
    every_call(MemoryClient("http://memory"))
    assert len(calls) == 9 and not any("authorization" in r.headers for r in calls)


def test_mcp_servers_data_uses_it_too(calls, tmp_path):
    grants, app = Grants(str(tmp_path / "k"), "http://h"), FastAPI()
    app.include_router(router(grants, None, "http://memory", {"shopping"}, "secret"))
    grant = grants.issue("shopping", "alice", "user", [])
    r = TestClient(app).post("/mcp-data/memory/search", headers={"Authorization": f"Bearer {grant}"}, json={"query": "milk"})
    assert r.status_code == 200
    assert calls[0].headers["authorization"] == "Bearer secret"       # the service's token, never the server's grant


def test_configuration(tmp_path):
    f = tmp_path / "harness.toml"
    f.write_text('[memory]\nurl = "http://memory"\n')
    assert config.load(str(f), {"AIRANIS_MEMORY_TOKEN": "t1"}).memory_token == "t1"
    f.write_text('[memory]\nurl = "http://memory"\ntoken_env = "MINE"\n')
    assert config.load(str(f), {"AIRANIS_MEMORY_TOKEN": "t1", "MINE": "t2"}).memory_token == "t2"
