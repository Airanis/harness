"""Collections of pictures of a tool server (collections.py): who reaches them, what comes back, what the model never sees."""
import asyncio
import base64
import json
from types import SimpleNamespace as NS

from fastapi import FastAPI
from fastapi.testclient import TestClient

from airanis_harness import collections
from airanis_harness.config import McpGroupConfig
from airanis_harness.extensions import Context
from airanis_harness.tools import Failed, McpGroup


class Server(McpGroup):
    def __init__(self, answers, **cfg):
        super().__init__(McpGroupConfig(name="frames", url="http://x/sse", profiles=["admin"], **cfg))
        self.answers, self.asked = answers, []

    async def call(self, tool, args, progress=None):
        self.asked.append((tool, args))
        a = self.answers[tool]
        return a if isinstance(a, str) else json.dumps(a)


def client(server, profile="admin", user="u"):
    app = FastAPI()

    @app.middleware("http")
    async def who(request, call_next):
        request.state.ctx = Context(user_id=user, profile=profile, anonymous=not user)
        return await call_next(request)
    app.include_router(collections.router(NS(mcp={"frames": server, "other": Server({})}, timeout=5)))
    return TestClient(app)


def test_only_declared_servers_for_those_who_may():
    s = Server({}, collections="Albums")
    assert client(s).get("/collections").json() == {"items": [{"group": "frames", "label": "Albums", "fixed": False}]}
    assert client(s, profile="user").get("/collections").json() == {"items": []}
    assert client(s, profile="user").get("/collections/frames").status_code == 404
    assert client(s).get("/collections/other").status_code == 404
    assert client(s, user="").get("/collections").status_code == 401


def test_a_picture_goes_in_and_comes_out():
    s = Server({"collection_add": {"name": "sea", "count": 1}, "collection_file": {"type": "image/png", "data": base64.b64encode(b"png").decode()}}, collections="Albums")
    c = client(s)
    assert c.post("/collections/frames/add", files={"file": ("a.png", b"png", "image/png")}, data={"name": "sea", "create": "true"}).json()["count"] == 1
    tool, args = s.asked[0]
    assert tool == "collection_add" and args["create"] is True and args["files"] == [{"name": "a.png", "type": "image/png", "data": "cG5n"}]
    r = c.get("/collections/frames/file", params={"name": "sea", "id": "a.png", "small": 1})
    assert r.content == b"png" and r.headers["content-type"] == "image/png" and s.asked[1][1]["small"] is True


def test_what_is_not_a_picture_is_not_served():
    s = Server({"collection_file": {"type": "text/html", "data": ""}}, collections="Albums")
    assert client(s).get("/collections/frames/file", params={"name": "sea", "id": "x"}).status_code == 502


def test_a_refusal_is_told_and_a_failure_too():
    s = Server({"collection_action": {"error": "Already running"}, "collection_list": Failed("boom"), "collection_show": "not json"}, collections="Albums")
    c = client(s)
    r = c.post("/collections/frames/action", json={"name": "sea", "action": "go", "values": {"n": 1}})
    assert r.status_code == 400 and r.json()["detail"] == "Already running"
    assert s.asked[0] == ("collection_action", {"name": "sea", "action": "go", "values": {"n": 1}})
    assert c.get("/collections/frames").status_code == 502
    assert c.get("/collections/frames/show", params={"name": "sea"}).status_code == 502


def test_fixed_ones_are_only_looked_at():
    s = Server({"collection_about": {"title": "A"}, "collection_show": {"items": []}}, collections="Models", collections_fixed=True)
    c = client(s)
    assert c.get("/collections").json()["items"][0]["fixed"] is True
    assert c.get("/collections/frames/about", params={"name": "sea", "id": "x"}).json() == {"title": "A"}
    assert c.get("/collections/frames/show", params={"name": "sea"}).status_code == 200
    asked = len(s.asked)
    assert c.post("/collections/frames/add", files={"file": ("a.png", b"png", "image/png")}, data={"name": "sea"}).status_code == 405
    for what, body in (("caption", {"name": "sea", "id": "x"}), ("describe", {"name": "sea", "id": "x"}), ("remove", {"name": "sea", "ids": ["x"]})):
        assert c.post(f"/collections/frames/{what}", json=body).status_code == 405
    assert len(s.asked) == asked


def test_the_model_never_sees_these_tools(monkeypatch):
    def tools(**cfg):
        from contextlib import asynccontextmanager
        s = Server({}, **cfg)

        @asynccontextmanager
        async def session():
            async def list_tools():
                return NS(tools=[NS(name=n, description="", inputSchema=None) for n in ("learn", "collection_add")])
            yield NS(list_tools=list_tools)
        s.session = session
        return [t["name"] for t in asyncio.run(s.tools())]
    assert tools(collections="Albums") == ["learn"]
    assert tools() == ["learn", "collection_add"]            # another server's own tool of that name stays


def test_what_a_message_may_name():
    s = Server({"collection_mentions": {"items": [{"text": "sea:0.8"}]}}, collections="Albums", collections_mention="album")
    c = client(s)
    assert c.get("/collections").json()["items"][0]["mention"] == "album"
    assert c.get("/collections/frames/mentions").json() == {"items": [{"text": "sea:0.8"}]} and s.asked == [("collection_mentions", {})]
    assert client(s, profile="user").get("/collections/frames/mentions").status_code == 404


def test_what_was_made_with_it():
    def doc(i, args=None, said="", kind="image/png", **more):
        return {"id": i, "type": kind, "createdAt": more.pop("at", 1), "recipe": {"args": args or {}, "said": said}, **more}
    docs = [doc("alone", {"lora": "lamp:0.8"}), doc("among", {"lora": "sea:0.5 + lamp:0.6"}, at=9), doc("path", {"lora": "a/b/lamp.safetensors"}),
            doc("said", said="A room with #lora:lamp:0.7"), doc("words", said="with the LoRA lamp please"), doc("clip", {"lora": "Lamp"}, kind="video/mp4"),
            doc("other", {"lora": "lamp_v2:0.8"}), doc("longer", {"lora": "old-lamp"}), doc("subject", said="a picture of a lamp"),
            doc("chosen", {"lora": "sea"}, said="with #lora:lamp"), doc("without", {"lora": ""}, said="[#lora:lamp, none]", series={"id": "s"}),
            doc("sound", {"lora": "lamp"}, kind="audio/wav"), {"id": "bare", "type": "image/png"}]
    assert [d["id"] for d in collections.made_with(docs, ["lora"], ["lamp"])] == ["among", "alone", "path", "said", "words", "clip"]
    assert collections.made_with(docs, ["lora"], []) == [] and len(collections.made_with(docs * 90, ["lora"], ["lamp"])) == collections.MADE_MAX


def test_a_page_shows_the_callers_own_creations():
    class Store:
        async def list(self, kind, owner):
            assert kind == "creation"
            if owner == "broken":
                raise OSError
            return [{"id": owner, "type": "image/png", "recipe": {"args": {"lora": "lamp"}}}]
    s = Server({"collection_about": {"title": "Lamp", "made": {"label": "With it", "empty": "None yet", "args": ["lora"], "names": ["lamp"]}}}, collections="Models", collections_fixed=True)

    def page(user, store):
        app = FastAPI()

        @app.middleware("http")
        async def who(request, call_next):
            request.state.ctx = Context(user_id=user, profile="admin", anonymous=False)
            return await call_next(request)
        app.include_router(collections.router(NS(mcp={"frames": s}, timeout=5), store))
        return TestClient(app).get("/collections/frames/about", params={"name": "all", "id": "lamp"}).json()
    got = page("ana", Store())["made"]
    assert (got["label"], got["empty"], [i["id"] for i in got["items"]]) == ("With it", "None yet", ["ana"])
    assert page("broken", Store()) == {"title": "Lamp"} == page("ana", None)
