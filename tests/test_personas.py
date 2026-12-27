import asyncio

from airanis_harness.extensions import Context, Registry
from airanis_harness.loop import ChatLoop, ChatRequest
from airanis_harness.personas import Personas
from airanis_harness.texts import T
from airanis_harness.tools import ToolBox


def test_the_most_precise_rule_wins(tmp_path):
    p = Personas(str(tmp_path / "a.json"))
    p.set({"name": "Nova", "prompt": "Be kind.", "voice": "v1"}, [
        {"label": "Children", "profiles": ["child"], "name": "Iris", "prompt": "Simple words."},
        {"label": "Family", "groups": ["family"], "prompt": "We are the Martins."},
        {"label": "Sam", "users": ["authelia:sam"], "voice": "v2"},
    ])
    child = Context(user_id="authelia:sam", profile="child", groups=("family",), anonymous=False)
    assert p.for_ctx(child) == {"name": "Nova", "prompt": "Be kind.", "voice": "v2", "rule": "Sam"}
    other_child = Context(user_id="authelia:lea", profile="child", groups=("family",), anonymous=False)
    assert p.for_ctx(other_child)["prompt"] == "We are the Martins."
    assert p.for_ctx(Context(user_id="authelia:zoe", profile="child"))["name"] == "Iris"
    assert p.for_ctx(Context(user_id="authelia:bob"))["rule"] == ""
    again = Personas(str(tmp_path / "a.json"))          # kept on disk
    assert [r["label"] for r in again.rules] == ["Children", "Family", "Sam"]


def test_the_chat_carries_the_persona(tmp_path):
    T.configure("en")
    p = Personas(str(tmp_path / "a.json"))
    p.set({}, [{"users": ["alice"], "name": "Iris", "prompt": "Call her Ali."}])
    loop = ChatLoop(None, ToolBox({}, Registry()), personas=p)
    req = ChatRequest(messages=[{"role": "user", "content": "hi"}])
    messages, _ = asyncio.run(loop.prepare(req, Context(user_id="alice", anonymous=False)))
    assert "Iris" in messages[0]["content"] and "Call her Ali." in messages[0]["content"]
    messages, _ = asyncio.run(loop.prepare(req, Context(user_id="bob", anonymous=False)))
    assert "Iris" not in (messages[0]["content"] if messages[0]["role"] == "system" else "")


def test_quick_capture_adds_its_hint_and_presets_are_served(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from airanis_harness.personas import router
    T.configure("fr")
    loop = ChatLoop(None, ToolBox({}, Registry()), personas=Personas(str(tmp_path / "a.json")))
    req = ChatRequest(messages=[{"role": "user", "content": "acheter du pain demain"}], capture=True)
    messages, _ = asyncio.run(loop.prepare(req, Context(user_id="alice", anonymous=False)))
    assert "Capture rapide" in messages[0]["content"]
    app = FastAPI()
    app.include_router(router(Personas(str(tmp_path / "b.json"))))
    presets = TestClient(app).get("/assistant/presets").json()["presets"]
    assert [p["id"] for p in presets] == ["personal", "family", "homework", "meals", "travel", "writing", "study"] and presets[1]["label"] == "Famille"
    T.configure("en")


def test_files_from_tools_become_creations():
    from airanis_harness import creations
    from airanis_mcp import McpService
    T.configure("en")

    class Store:
        def __init__(self):
            self.saved, self.files = {}, {}

        async def attach(self, owner, ident, data, name, kind):
            self.files[ident] = (owner, data, name, kind)

        async def save(self, kind, ident, doc, owner):
            self.saved[ident] = (kind, owner, doc)

    store = Store()
    text = "Here is the map. " + McpService.file(b"PNG", "map.png", "image/png", "Map") + " Enjoy."
    out, docs = asyncio.run(creations.extract(text, store, Context(user_id="alice", anonymous=False, conversation="c1"), "map"))
    assert "AIRANIS_FILE" not in out and "map.png" in out and out.endswith(" Enjoy.")
    assert docs[0]["filename"] == "map.png" and docs[0]["source"] == "map" and docs[0]["conversationId"] == "c1"
    assert store.files[docs[0]["attachment"]] == ("alice", b"PNG", "map.png", "image/png")
    out, docs = asyncio.run(creations.extract(text, store, Context(), "map"))
    assert docs == [] and "could not" in out


def test_images_parameter_is_hidden_from_the_model_and_filled():
    from airanis_harness.tools import ToolBox as TB, _model_params
    params = {"type": "object", "properties": {"zone": {"type": "array"}, "images_base64": {"type": "array"},
                                               "files": {"type": "array"}}, "required": ["images_base64"]}
    assert _model_params(params) == {"type": "object", "properties": {"zone": {"type": "array"}}, "required": []}

    class Group:
        cfg = None
        sent = None

        def allowed(self, ctx):
            return True

        async def tools(self):
            return [{"name": "crop", "description": "", "parameters": params}]

        async def call(self, tool, args, progress=None):
            Group.sent = args
            return "ok"

    box = TB({"img": Group()}, Registry())
    doc = {"name": "a.docx", "type": "x", "data": "CCC"}
    ctx = Context(user_id="a", anonymous=False, images=["AAA", "BBB"], files=[doc])
    asyncio.run(box.call("img__crop", {"zone": [0, 0, 50, 50]}, ctx, {"img"}))
    assert Group.sent == {"zone": [0, 0, 50, 50], "images_base64": ["AAA", "BBB"], "files": [doc]}
