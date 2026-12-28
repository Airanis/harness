"""Things named in a message (mentions.py): who lists them, what comes back, what the model is told and given."""
import asyncio
import json
from types import SimpleNamespace as NS

from fastapi import FastAPI
from fastapi.testclient import TestClient

from airanis_harness import mentions
from airanis_harness.config import McpGroupConfig
from airanis_harness.extensions import Context, Extension
from airanis_harness.texts import T
from airanis_harness.tools import Failed, McpGroup


class Server(McpGroup):
    def __init__(self, name, answer, profiles=("admin", "user"), **cfg):
        super().__init__(McpGroupConfig(name=name, url="http://x/sse", profiles=list(profiles), **cfg))
        self.answer, self.asked = answer, []

    async def call(self, tool, args, progress=None):
        self.asked.append((tool, args))
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)


class People(Extension):
    group = "people"

    def mention_words(self):
        return ["Contact"]

    async def mention_items(self, word, ctx):
        return {"items": [{"text": "Alice", "title": f"Alice, for {ctx.user_id}"}]}


def box(**more):
    class Ext(dict):
        __iter__ = lambda self: iter(self.values())
    return NS(mcp={"lamps": Server("lamps", {"items": [{"text": "desk", "title": "Desk", "image": "/api/files/1", "first": 1}, {"text": "two words"},
                                                        {"text": "out", "image": "https://elsewhere/x"}], "help": "One line"}, mentions=["lampé"]),
                    "more": Server("more", {"items": [{"text": "hall"}]}, profiles=["admin"], mentions="lampe"),
                    "styles": Server("styles", {"items": [{"text": "sea:0.8"}]}, collections="Styles", collections_mention="style"), **more},
              extensions=Ext(people=People()))


def client(toolbox, profile="admin", user="u"):
    app = FastAPI()

    @app.middleware("http")
    async def who(request, call_next):
        request.state.ctx = Context(user_id=user, profile=profile, anonymous=not user)
        return await call_next(request)
    app.include_router(mentions.router(toolbox))
    return TestClient(app)


def test_the_words_and_their_things_by_person():
    b = box()
    assert [x["word"] for x in client(b).get("/mentions").json()["items"]] == ["lampe", "style", "contact"]
    got = client(b).get("/mentions/lampe").json()
    assert got == {"items": [{"text": "desk", "title": "Desk", "image": "/api/files/1", "first": True}, {"text": "out"}, {"text": "hall"}], "help": "One line"}
    assert b.mcp["lamps"].asked == [("mention_items", {"word": "lampé"})]          # its own spelling
    assert [x["text"] for x in client(b, profile="user").get("/mentions/lampe").json()["items"]] == ["desk", "out"]
    assert client(b).get("/mentions/style").json()["items"] == [{"text": "sea:0.8"}] and b.mcp["styles"].asked == [("collection_mentions", {})]
    assert client(b, profile="user").get("/mentions/contact").json()["items"][0]["title"] == "Alice, for u"
    assert client(b, profile="child").get("/mentions/lampe").status_code == 404 and client(b).get("/mentions/no").status_code == 404
    assert client(b, user="").get("/mentions").status_code == 401


def test_one_down_does_not_hide_the_others():
    b = box()
    b.mcp["lamps"].answer = Failed("no")
    assert client(b).get("/mentions/lampe").json()["items"] == [{"text": "hall"}]
    b.mcp["more"].answer = {"error": "closed"}
    assert client(b).get("/mentions/lampe").status_code == 502


def test_what_a_message_names():
    b, ctx = box(), Context(user_id="u", profile="admin", anonymous=False)
    assert mentions.named(b, "Light #lampe:desk, then #Contact:Alice.", ctx) == (["lamps", "more", "people"], ["#lampe:desk", "#Contact:Alice"])
    assert mentions.named(b, "with #style:sea:0.8", ctx) == ([], []) and mentions.named(b, "a#lampe:desk #img-ab12 #other:x", ctx) == ([], [])
    assert mentions.slug(" Mary  Ann, (x) ") == "Mary_Ann_x"


def test_a_name_given_with_its_word_is_stripped():
    names = ["#voice:old_man", "#tag:red"]
    assert mentions.bare({"voice": "#voice:old_man", "tags": "#tag:red, blue", "to": ["#tag:red"], "n": 2}, names) == {"voice": "old_man", "tags": "red, blue", "to": ["red"], "n": 2}
    said = {"text": "I say #tag:red is nice", "other": "#lamp:desk"}
    assert mentions.bare(said, names) == said


def test_the_tool_is_not_offered_to_the_model():
    s = McpGroup(McpGroupConfig(name="lamps", url="http://x/sse", mentions=["lamp"]))

    class Session:
        async def list_tools(self):
            return NS(tools=[NS(name=n, description="", inputSchema=None) for n in ("light", "mention_items")])

    class Open:
        async def __aenter__(self): return Session()
        async def __aexit__(self, *a): return False
    s.session = lambda: Open()
    assert [t["name"] for t in asyncio.run(s.tools())] == ["light"]


def test_a_message_goes_with_the_last_file():
    from airanis_harness.builtin.messages import Messages
    T.configure("en")

    class Store:
        kept, sent = [], []

        async def call(self, method, path, owner, body=None):
            if path == "/messages/contacts":
                return {"can_send": True, "contacts": [{"id": "x:ma", "name": "Mary Ann"}], "groups": [{"id": "group:home", "name": "Home"}]}
            self.sent.append(body)
            return {"recipients": 1}

        async def attach(self, owner, fid, data, name, kind):
            self.kept.append((owner, fid, data, name, kind))
    ext = Messages()
    ext.store = Store()
    ctx = Context(user_id="u", anonymous=False, files=[{"name": "a.png", "type": "image/png", "data": "YWJj"}])
    word, = ext.mention_words()
    items = asyncio.run(ext.mention_items(word, ctx))["items"]
    assert items == [{"text": "Mary_Ann", "title": "Mary Ann"}, {"text": "Home", "title": "Home", "detail": "Group"}]
    assert json.loads(asyncio.run(ext.messages_send(ctx, ["Mary_Ann"], "", True)))["files"] == 1
    owner, fid, data, name, kind = ext.store.kept[0]
    assert (owner, data, name, kind) == ("u", b"abc", "a.png", "image/png") and ext.store.sent == [{"to": ["x:ma"], "text": "", "files": [fid]}]
    ctx.files.clear()
    assert "nothing was sent" in asyncio.run(ext.messages_send(ctx, ["Home"], "Look", True)) and len(ext.store.sent) == 1
