import json

import pytest
from conftest import FakeProvider
from fastapi.testclient import TestClient

from airanis_harness.app import create_app
from airanis_harness.config import Config, MissingToken
from airanis_harness.extensions import Extension, Registry


def client(turns=(), token="s3cret"):
    async def call(tool, args, ctx):
        return f"private for {ctx.user_id}"
    reg = Registry()
    reg.register(Extension(group="private", tools=[{"name": "read", "description": "", "parameters": {}}], call=call))
    cfg = Config(token=token, extensions=["clock_extension"])
    return TestClient(create_app(cfg, FakeProvider(turns), reg))


AUTH = {"Authorization": "Bearer s3cret", "X-Airanis-User": "alice"}


def test_tools_depend_on_identity():
    with client() as c:
        assert c.get("/health").json()["ok"]
        assert set(c.get("/tools").json()) == {"clock"}                         # anonymous
        assert set(c.get("/tools", headers=AUTH).json()) == {"clock", "private"}
        groups = c.get("/tools", headers=AUTH).json()
        assert (groups["clock"]["category"], groups["private"]["category"]) == ("general", "other")   # filed by the apps
        assert set(c.get("/tools", headers={**AUTH, "X-Airanis-Profile": "child"}).json()) == {"clock"}
        # Identity headers without the token are ignored.
        assert set(c.get("/tools", headers={"X-Airanis-User": "alice"}).json()) == {"clock"}


def test_no_start_without_token():
    for token in ("", "  "):
        with pytest.raises(MissingToken):
            client(token=token)


def test_no_child_with_a_third_party_model():
    with client([[{"type": "content", "text": "Hi"}]]) as c:
        child, body = {**AUTH, "X-Airanis-Profile": "child"}, {"messages": [{"role": "user", "content": "hello"}]}
        c.app.state.llm.local = False
        for r in (c.get("/tools", headers=child), c.post("/chat", json=body, headers=child),
                  c.post("/ask", json={"prompt": "x"}, headers=child),
                  c.post("/tool_call", json={"group": "clock", "tool": "now"}, headers=child)):
            assert r.status_code == 403 and "third-party" in r.json()["detail"]
        assert c.get("/health", headers=child).status_code == 200
        assert not c.app.state.llm.seen
        assert "Hi" in c.post("/chat", json=body, headers=AUTH).text                # grown-ups: as before
        c.app.state.llm.local = True
        assert c.get("/tools", headers=child).status_code == 200                    # a local model: open again


def test_tool_call_needs_token():
    with client() as c:
        assert c.post("/tool_call", json={"group": "private", "tool": "read"}).status_code == 401
        r = c.post("/tool_call", json={"group": "private", "tool": "read"}, headers=AUTH)
        assert r.json() == {"text": "private for alice", "widgets": []}
        assert c.post("/tool_call", json={"group": "nope", "tool": "x"}, headers=AUTH).status_code == 404


def test_chat_streams_ndjson():
    with client([[{"type": "content", "text": "Hi"}]]) as c:
        r = c.post("/chat", json={"messages": [{"role": "user", "content": "hello"}]}, headers=AUTH)
        lines = [json.loads(line) for line in r.text.splitlines()]
        assert lines[0] == {"message": {"content": "Hi"}, "done": False}
        assert lines[-1]["done"] is True


def test_ask_gives_the_widget_asked():
    with client([[{"type": "content", "text": '{"items": [{"title": "Une", "url": "https://x"}]}'}]]) as c:
        assert c.post("/ask", json={"prompt": "news"}).status_code == 401
        r = c.post("/ask", json={"prompt": "news", "widget": "list", "title": "À la une"}, headers=AUTH).json()
        assert r["widgets"][0]["type"] == "list" and r["widgets"][0]["title"] == "À la une"
        assert r["widgets"][0]["data"]["items"][0]["title"] == "Une"


def test_ask_falls_back_to_text():
    with client([[{"type": "content", "text": "Pas de JSON, désolé."}]]) as c:
        r = c.post("/ask", json={"prompt": "x", "widget": "chart"}, headers=AUTH).json()
        assert r["widgets"][0]["type"] == "markdown" and "désolé" in r["widgets"][0]["data"]["text"]
