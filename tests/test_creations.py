"""Creations keep how they were made (recipe), so the apps can redo them."""
import asyncio
import base64
import json

from airanis_harness import creations
from airanis_harness.extensions import Context


class FakeStore:
    def __init__(self):
        self.docs, self.files = {}, {}

    async def attach(self, owner, key, data, name, kind):
        self.files[key] = data

    async def save(self, kind, ident, doc, owner):
        self.docs[ident] = doc


def test_recipe_drops_what_the_harness_fills_and_long_values():
    ctx = Context(user_id="u", anonymous=False, said="Fais un chat roux", images=["abc"])
    r = creations.recipe("creation", "image", {"prompt": "un chat roux", "images_base64": ["x"], "airanis_said": "…",
                                               "texte": "y" * 5000, "largeur": 1024}, ctx)
    assert r == {"group": "creation", "tool": "image", "args": {"prompt": "un chat roux", "largeur": 1024},
                 "said": "Fais un chat roux", "files": True}


def test_extract_keeps_the_recipe_with_the_creation():
    store = FakeStore()
    ctx = Context(user_id="u", anonymous=False, said="Dessine")
    mark = creations.FILE_MARK + json.dumps({"name": "a.png", "type": "image/png", "data": base64.b64encode(b"png").decode()})
    text, made = asyncio.run(creations.extract("ok " + mark, store, ctx, "creation", creations.recipe("creation", "image", {"prompt": "p"}, ctx)))
    doc = next(iter(store.docs.values()))
    assert doc["recipe"] == {"group": "creation", "tool": "image", "args": {"prompt": "p"}, "said": "Dessine"}
    assert made and made[0]["recipe"]["tool"] == "image"


def test_media_tags_dropped_from_the_answer():
    def run(pieces):
        m = creations.MediaTags()
        return "".join(m.feed(p) for p in pieces) + m.flush()
    assert run(['Voilà ! <audio controls src="yoda_2.mp3"></audio>']) == "Voilà ! "
    assert run(["Voilà <au", "dio con", 'trols src="y.mp3"></au', "dio> fin"]) == "Voilà  fin"
    assert run(['<img src="x.png"/> ok <video>v</video>']) == " ok v"
    m = creations.MediaTags()
    assert m.feed('<audio src="a.mp3"></audio>') == "" and m.dropped == 2
    kept = 'a < b, <b>gras</b> <a href="x">l</a> 3<4 <imgx> <'
    assert run([kept]) == kept


def test_creation_codes_are_cited_back():
    import asyncio
    import base64
    from airanis_harness import creations
    from airanis_harness.extensions import Context

    docs = [{"id": "4f2a00aa11bb22cc", "title": "Voix de C3PO", "filename": "c3po.mp3", "type": "audio/mpeg",
             "size": 3, "attachment": "creation-4f2a00aa11bb22cc"},
            {"id": "9b1c00aa11bb22cc", "title": "Le chat", "filename": "chat.png", "type": "image/png",
             "size": 3, "attachment": "creation-9b1c00aa11bb22cc"}]
    assert creations.code_of(docs[0]) == "#audio-voix-4f2a"
    assert creations.code_of(docs[1]) == "#img-chat-9b1c"

    class Store:
        async def list(self, kind, owner):
            return docs

        async def read_attachment(self, owner, attachment):
            return b"abc", "application/octet-stream"

    ctx = Context(user_id="u1", anonymous=False)
    images, files, lines, missing = asyncio.run(creations.cited(
        "Ajoute la voix depuis #audio-c3po-4f2a et mets-la sur #img-chat-9B1C, puis #video-x-0000", Store(), ctx))
    assert images == [base64.b64encode(b"abc").decode()]
    assert files == [{"name": "c3po.mp3", "type": "audio/mpeg", "data": base64.b64encode(b"abc").decode()}]
    assert len(lines) == 2 and lines[0].startswith("#audio-voix-4f2a")
    assert missing == ["#video-…-0000"]
    assert asyncio.run(creations.cited("#audio-voix-4f2a", Store(), Context(user_id="u1", anonymous=True))) == ([], [], [], [])


def test_discreet_groups_are_named_for_the_apps():
    from types import SimpleNamespace as NS

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from airanis_harness.config import McpGroupConfig
    servers = {n: NS(cfg=McpGroupConfig(name=n, url="http://x/sse", discreet=d)) for n, d in (("studio", True), ("maps", False))}
    app = FastAPI()
    app.include_router(creations.router(None, NS(mcp=servers)))
    with TestClient(app) as c:
        assert c.get("/creations/discreet").json() == {"groups": ["studio"]}


def test_a_series_stays_with_its_files():
    from airanis_mcp import McpService
    store = FakeStore()
    ctx = Context(user_id="u", anonymous=False)
    given = [McpService.file(b"png", "a.png", "image/png", "A", {"id": "s1", "name": "strength", "label": v}) for v in (0.2, "0.4")]
    given += [McpService.file(b"png", "b.png", "image/png", "B"), McpService.file(b"png", "c.png", "image/png", "C", {"id": "s1", "label": ""})]
    _, made = asyncio.run(creations.extract("\n".join(given), store, ctx, "studio"))
    assert [d.get("series") for d in made] == [{"id": "s1", "name": "strength", "label": "0.2"}, {"id": "s1", "name": "strength", "label": "0.4"}, None, None]
    assert [d.get("series") for d in store.docs.values()] == [d.get("series") for d in made]


def test_each_file_of_a_call_can_be_asked_again_alone():
    from airanis_mcp import McpService
    store, ctx = FakeStore(), Context(user_id="u", anonymous=False)
    whole = {"group": "studio", "tool": "draw", "args": {"prompt": "a lamp", "strength": "0.2-0.4"}, "said": "A lamp, 0.2-0.4"}
    given = [McpService.file(b"png", "a.png", "image/png", again={"args": {"strength": "0.2", "seed": 7}, "said": "A lamp, 0.2"}),
             McpService.file(b"png", "b.png", "image/png"), McpService.file(b"png", "c.png", "image/png", again="nonsense")]
    _, made = asyncio.run(creations.extract("\n".join(given), store, ctx, "studio", whole))
    assert made[0]["recipe"] == {**whole, "args": {"prompt": "a lamp", "strength": "0.2", "seed": 7}, "said": "A lamp, 0.2"}
    assert made[1]["recipe"] == whole == made[2]["recipe"]


def test_the_picture_cited_is_the_one_changed_or_a_model():
    line = lambda c: f"#img-x-{c} = « x » (image/png)"  # noqa: E731
    def go(text, own, codes, **k):
        return creations.arranged(text, own, [c.upper() for c in codes], [line(c) for c in codes], **k)
    a, b = "aaaa", "bbbb"
    # Named as what to change: the latest of the conversation is left out, one that was sent with it is kept.
    assert go("/edit make #img-x-aaaa brighter", ["last"], [a], implied=True) == (["AAAA"], "/edit make  brighter")
    assert go("/edit make #img-x-aaaa brighter", ["sent"], [a]) == (["sent", "AAAA"], "/edit make image 1 brighter")
    # Something is taken from it: the other one is changed.
    for text in ("ajoute le chapeau de #img-x-aaaa", "comme sur l'image #img-x-aaaa", "the hat from #img-x-aaaa", "mit dem Hut von #img-x-aaaa",
                 "ajoute #img-x-aaaa sur la table", "put #img-x-aaaa on the table"):
        images, said = go(text, ["last"], [a], implied=True)
        assert images == ["AAAA", "last"] and "image 2" in said, text
    # Two of them, and nothing else to change.
    assert go("mets #img-x-aaaa sur #img-x-bbbb", ["last"], [a, b], implied=True) == (["AAAA", "BBBB"], "mets image 2 sur image 1")
    assert go("le chapeau de #img-x-aaaa", [], [a]) == (["AAAA"], "le chapeau de ")
    assert go("/describe #img-x-aaaa", ["last"], [a], implied=True) == (["AAAA"], "/describe ")
    assert go("no code", ["last"], []) == (["last"], "no code")
