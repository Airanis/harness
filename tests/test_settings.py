"""What administrators set from the apps: models, tool groups, MCP servers for everyone."""
import json
import os
import stat
import sys
import time

import httpx
import pytest
from conftest import FakeProvider
from fastapi.testclient import TestClient
from test_connections import port

from airanis_harness import llm as llm_mod
from airanis_harness.app import create_app
from airanis_harness.config import Config, McpGroupConfig
from airanis_harness.extensions import Extension, Registry


def who(user="root", profile="admin", token="secret"):
    return {"Authorization": f"Bearer {token}", "X-Airanis-User": user, "X-Airanis-Profile": profile}


ROOT, ALICE, KID = who(), who("alice", "user"), who("kid", "child")


class Ollama:
    """The part of Ollama's API the harness uses."""

    def __init__(self):
        self.models = {"qwen3:8b": ["completion", "tools"], "gemma3:latest": ["completion"], "bge-m3:latest": ["embedding"]}
        self.asked, self.steps, self.shown = [], [], 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, body = request.url.path, json.loads(request.content or b"{}")
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": n, "size": 5, "digest": n} for n in self.models] +
                                             [{"name": "big:cloud", "size": 0}, {"name": "far", "remote_host": "https://ollama.com"}]})
        if path == "/api/show":
            self.shown += 1
            return httpx.Response(200, json={"capabilities": self.models[body["model"]]})
        if path == "/api/pull":
            return httpx.Response(200, text="\n".join(json.dumps(s) for s in self.steps))
        self.asked.append(body)
        return httpx.Response(200, text=json.dumps({"message": {"content": "ok"}, "done": True}))


@pytest.fixture
def ollama(monkeypatch):
    server, real = Ollama(), httpx.AsyncClient
    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(server), **kw))
    return server


def config(tmp_path, **kw):
    return Config(**{"token": "secret", "llm_model": "qwen3:8b", "settings": {"file": str(tmp_path / "settings.json")},
                     "assistant": {"file": str(tmp_path / "a.json")}, "jobs": {"file": str(tmp_path / "j.json")},
                     "usage": {"enabled": False}, "help": {"file": str(tmp_path / "h.json")}, **kw})


def test_the_models_are_chosen_from_the_apps(tmp_path, ollama):
    app = create_app(config(tmp_path))
    api = TestClient(app)
    seen = api.get("/admin/models", headers=ROOT).json()
    assert seen["default"] == "qwen3:8b" and seen["context"] == 16384 and not seen["changed"] and seen["can_pull"]
    assert seen["installed"] == [{"name": "qwen3:8b", "size": 5, "tools": True}, {"name": "gemma3:latest", "size": 5, "tools": False}]
    asked = ollama.shown
    api.get("/admin/models", headers=ROOT)
    assert ollama.shown == asked                                           # abilities are asked once
    got = api.put("/admin/models", headers=ROOT, json={"default": "gemma3:latest", "offered": ["qwen3:8b"], "context": 8192}).json()
    assert got["default"] == "gemma3:latest" and got["offered"] == ["gemma3:latest", "qwen3:8b"] and got["changed"]
    assert api.get("/models", headers=ALICE).json()["default"] == "gemma3:latest"
    api.post("/chat", headers=ALICE, json={"messages": [{"role": "user", "content": "hi"}]})
    assert ollama.asked[-1]["model"] == "gemma3:latest" and ollama.asked[-1]["options"]["num_ctx"] == 8192
    assert app.state.loop.compressor.limit == int(.6 * 8192)
    assert api.put("/admin/models", headers=ROOT, json={"default": "nope", "offered": []}).status_code == 400
    assert api.put("/admin/models", headers=ROOT, json={"default": "big:cloud", "offered": []}).status_code == 400
    assert api.put("/admin/models", headers=ROOT, json={"default": "../x y", "offered": []}).status_code == 400
    again = TestClient(create_app(config(tmp_path)))                       # a restart keeps them
    assert again.get("/health").json()["model"] == "gemma3:latest"
    back = again.delete("/admin/models", headers=ROOT).json()
    assert back["default"] == "qwen3:8b" and back["offered"] == ["qwen3:8b"] and back["context"] == 16384 and not back["changed"]


def test_a_model_is_downloaded(tmp_path, ollama):
    ollama.steps = [{"status": "a", "digest": "x", "total": 100, "completed": 40}, {"status": "b", "digest": "y", "total": 50, "completed": 50},
                    {"status": "a", "digest": "x", "total": 100, "completed": 100}, {"status": "success"}]
    with TestClient(create_app(config(tmp_path))) as api:
        def ended():
            for _ in range(100):
                p = api.get("/admin/models", headers=ROOT).json()["pull"]
                if p["state"] != "running": return p
                time.sleep(.02)
        assert api.post("/admin/models/pull", headers=ROOT, json={"name": "llama3.2:3b"}).status_code == 200
        p = ended()
        assert (p["state"], p["done"], p["total"]) == ("done", 150, 150)
        ollama.steps = [{"error": "pull model manifest: file does not exist"}]
        api.post("/admin/models/pull", headers=ROOT, json={"name": "nothing"})
        assert ended()["state"] == "failed" and "does not exist" in ended()["error"]
        assert api.post("/admin/models/pull", headers=ROOT, json={"name": "gpt-oss:120b-cloud"}).status_code == 400
        assert api.delete("/admin/models/pull", headers=ROOT).json() == {"pull": None}


async def said(tool, args, ctx): return "done"


def registry():
    r = Registry()
    r.register(Extension(group="notes", label="Notes", tools=[{"name": "add", "description": "Adds", "parameters": {"type": "object", "properties": {}}}],
                         call=said, profiles={"user"}))
    return r


def test_who_may_use_a_tool_group(tmp_path):
    api = TestClient(create_app(config(tmp_path), FakeProvider([]), registry()))
    call = lambda h: api.post("/tool_call", headers=h, json={"group": "notes", "tool": "add"}).status_code
    assert (call(ROOT), call(ALICE), call(KID)) == (200, 200, 403)
    item = api.get("/admin/tools", headers=ROOT).json()["items"][0]
    assert item["id"] == "notes" and item["profiles"] == ["user"] and item["functions"] == 1 and not item["changed"]
    for profiles, codes in ((["user", "child"], (200, 200, 200)), (["admin"], (200, 403, 403)), ([], (403, 403, 403))):
        assert api.put("/admin/tools/notes", headers=ROOT, json={"profiles": profiles}).status_code == 200
        assert (call(ROOT), call(ALICE), call(KID)) == codes, profiles
    again = TestClient(create_app(config(tmp_path), FakeProvider([]), registry()))
    assert again.get("/tools", headers=ALICE).json() == {} and again.get("/admin/tools", headers=ROOT).json()["items"][0]["changed"]
    again.delete("/admin/tools/notes", headers=ROOT)
    assert "notes" in again.get("/tools", headers=ALICE).json()
    assert json.loads((tmp_path / "settings.json").read_text())["tools"] == {}
    assert again.put("/admin/tools/notes", headers=ROOT, json={"profiles": ["king"]}).status_code == 400
    assert again.put("/admin/tools/none", headers=ROOT, json={"profiles": []}).status_code == 404


@pytest.fixture
def server():
    import subprocess
    p = port()
    code = ("from mcp.server.fastmcp import FastMCP\n"
            f"m = FastMCP('x', host='127.0.0.1', port={p})\n"
            "@m.tool()\ndef hello(name: str) -> str:\n    return 'hello ' + name\n"
            "m.run('streamable-http')\n")
    proc = subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.DEVNULL)
    for _ in range(100):
        try: httpx.get(f"http://127.0.0.1:{p}/"); break
        except httpx.HTTPError: time.sleep(.05)
    yield f"http://127.0.0.1:{p}/mcp"
    proc.kill(); proc.wait()


def test_a_server_for_everyone(tmp_path, server):
    api = TestClient(create_app(config(tmp_path), FakeProvider([]), registry()))
    hello = lambda api, h, g: api.post("/tool_call", headers=h, json={"group": g, "tool": "hello", "arguments": {"name": "Bob"}})
    got = api.post("/admin/tools", headers=ROOT, json={"url": server, "label": "Notes", "token": "t0ken", "profiles": ["user"]})
    assert got.status_code == 200, got.text
    ident = got.json()["id"]
    assert ident == "notes_2"                                              # never the name of a group already there
    assert "t0ken" not in got.text + api.get("/admin/tools", headers=ROOT).text
    assert hello(api, ALICE, ident).json()["text"] == "hello Bob" and hello(api, KID, ident).status_code == 403
    api.put(f"/admin/tools/{ident}", headers=ROOT, json={"profiles": ["user", "child"]})
    assert stat.S_IMODE(os.stat(tmp_path / "settings.json").st_mode) == 0o600
    again = TestClient(create_app(config(tmp_path), FakeProvider([]), registry()))
    assert hello(again, KID, ident).status_code == 200
    # A name harness.toml took meanwhile: the file's group stays.
    taken = config(tmp_path, mcp={ident: McpGroupConfig(ident, "http://127.0.0.1:9/mcp")})
    assert create_app(taken, FakeProvider([]), registry()).state.toolbox.mcp[ident].cfg.url.endswith(":9/mcp")
    again.delete(f"/admin/tools/{ident}", headers=ROOT)
    assert hello(again, ALICE, ident).status_code == 404
    for url in ("ftp://x", "nothing", "http://u:p@x/mcp", f"http://127.0.0.1:{port()}/mcp"):
        assert again.post("/admin/tools", headers=ROOT, json={"url": url}).status_code == 400, url
    assert len(again.get("/admin/tools", headers=ROOT).json()["items"]) == 1


def test_administrators_only(tmp_path):
    api = TestClient(create_app(config(tmp_path), FakeProvider([]), registry()))
    calls = [("GET", "/admin/models", None), ("PUT", "/admin/models", {"default": "a"}), ("DELETE", "/admin/models", None),
             ("POST", "/admin/models/pull", {"name": "a"}), ("DELETE", "/admin/models/pull", None), ("GET", "/admin/tools", None),
             ("POST", "/admin/tools", {"url": "http://x"}), ("PUT", "/admin/tools/notes", {"profiles": []}), ("DELETE", "/admin/tools/notes", None)]
    for method, path, body in calls:
        for headers, code in ((ALICE, 403), (KID, 403), (who(token="wrong"), 401), ({}, 401)):
            assert api.request(method, path, headers=headers, json=body).status_code == code, (method, path, code)
    off = TestClient(create_app(config(tmp_path, settings={"enabled": False}), FakeProvider([]), registry()))
    assert off.get("/admin/models", headers=ROOT).status_code == 404


def test_a_server_someone_added_for_themselves_is_not_listed(tmp_path):
    file = tmp_path / "c.json"
    file.write_text(json.dumps({"connections": [{"id": "work_1", "user": "alice", "label": "Work", "url": "https://x.org/mcp",
                                                 "private": False, "state": "signed_out", "error": "", "tools": []}]}))
    api = TestClient(create_app(config(tmp_path, connections={"enabled": True, "file": str(file)}), FakeProvider([]), registry()))
    assert [i["id"] for i in api.get("/admin/tools", headers=ROOT).json()["items"]] == ["notes"]
    assert api.put("/admin/tools/work_1", headers=ROOT, json={"profiles": ["child"]}).status_code == 404
