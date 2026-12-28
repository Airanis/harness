"""Tools called with "/", without the model (commands.py)."""
import asyncio
import json

import pytest
from conftest import FakeProvider

from airanis_harness import commands
from airanis_harness.commands import Commands, Misused, expects
from airanis_harness.extensions import Context, Extension, Registry
from airanis_harness.loop import ChatLoop, ChatRequest
from airanis_harness.schema import tool
from airanis_harness.tools import ToolBox

PNG = "iVBORw0KGgo="


class Studio(Extension):
    group, label = "studio", "Studio"
    calls = []

    @tool(text="instruction", needs=["image"])
    async def edit_image(self, ctx, instruction: str, strength: int = 5, images_base64: list | None = None) -> str:
        """Changes a picture. Long explanations for the model."""
        self.calls.append((instruction, strength, list(ctx.images), ctx.said))
        return "Changed.\n[AIRANIS_FILE]" + json.dumps({"name": "a.png", "type": "image/png", "data": PNG})

    @tool
    async def info(self, city: str, days: int = 3) -> str:
        """The weather."""
        return json.dumps({"city": city, "days": days})


class Store:
    async def list(self, kind, owner): return [{"id": "c1", "type": "image/png", "attachment": "x", "size": 3}] if owner == "alice" else []
    async def read_attachment(self, owner, attachment): return b"old", "image/png"
    async def attach(self, *a): pass
    async def save(self, *a): pass


def setup(**config):
    Studio.calls.clear()
    registry = Registry()
    ext = Studio()
    registry.items[ext.group] = ext
    llm = FakeProvider([])
    loop = ChatLoop(llm, ToolBox({}, registry))
    loop.store, loop.commands = Store(), Commands(loop.toolbox, config)
    return loop, llm


def say(loop, text, command="studio.edit_image", user="alice", profile="user", **kw):
    ctx = Context(user_id=user, profile=profile, anonymous=False, images=list(kw.get("images", [])), files=list(kw.get("files", [])), said=text)

    async def go():
        return [e async for e in loop.run(ChatRequest(messages=[{"role": "user", "content": text}], command=command, **kw), ctx)]
    events = asyncio.run(go())
    return events, "".join(e["message"]["content"] for e in events if "message" in e)


def test_runs_at_once_with_the_text_the_options_and_the_picture():
    loop, llm = setup()
    events, text = say(loop, "/edit-image remove the pole strength=8", images=[PNG])
    assert Studio.calls[0][:3] == ("remove the pole", 8, [PNG]) and Studio.calls[0][3] == "remove the pole"
    assert text == "Changed." and any("creation" in e for e in events) and any("tool_call" in e for e in events)
    assert events[-1]["done"] and llm.seen == []                       # the model was never asked


def test_an_earlier_creation_of_the_person_only():
    loop, _ = setup()
    say(loop, "/edit-image snow", creations=["c1"])
    assert Studio.calls[0][2] == ["b2xk"]
    _, text = say(loop, "/edit-image snow", creations=["c1"], user="bob")      # not theirs: nothing to work on
    assert len(Studio.calls) == 1 and "needs" in text


def test_says_what_is_missing_or_wrong():
    loop, _ = setup()
    assert "instruction" in say(loop, "/edit-image", images=[PNG])[1].lower()
    assert "a picture" in say(loop, "/edit-image snow")[1]
    assert "whole number" in say(loop, "/edit-image snow strength=lots", images=[PNG])[1]
    assert Studio.calls == []


def test_undeclared_tools_work_and_json_is_shown_as_such():
    loop, _ = setup()
    _, text = say(loop, '/info Le Mans days=2', command="studio.info")
    assert text.startswith("```json") and '"Le Mans"' in text and '"days": 2' in text


def test_only_for_the_profiles_and_tools_allowed():
    loop, _ = setup(hidden=["studio.info"])
    assert "not available" in say(loop, "/info Paris", command="studio.info")[1]
    assert "not available" in say(loop, "/edit-image x", images=[PNG], profile="child")[1]
    assert "not available" in say(loop, "/x", command="nothing.here")[1]
    assert Studio.calls == []
    listed = asyncio.run(loop.commands.list(Context(user_id="a", profile="user", anonymous=False)))
    assert [c["name"] for c in listed] == ["edit-image"]
    c = listed[0]
    assert c["title"] == "Changes a picture" and c["needs"] == ["image"] and c["text"]["name"] == "instruction"
    assert [o["name"] for o in c["options"]] == ["strength", ]
    assert asyncio.run(loop.commands.list(Context(user_id="a", profile="child", anonymous=False))) == []
    assert asyncio.run(loop.commands.list(Context())) == []


def test_what_a_server_declares_is_checked():
    params = {"type": "object", "properties": {"prompt": {"type": "string"}, "files": {}, "images_base64": {}}, "required": ["prompt"]}
    assert expects({"parameters": params})["takes"] == list(commands.KINDS)
    e = expects({"parameters": params, "input": {"text": "nope", "needs": ["sound", "rocket"]}})
    assert e["text"] == "prompt" and e["needs"] == ["sound"] and e["takes"] == ["sound"]
    untrusted = expects({"parameters": params, "input": {"needs": ["image"]}}, trusted=False)
    assert untrusted["takes"] == untrusted["needs"] == []              # a person's own server never gets files


def test_arguments():
    c = Commands(ToolBox({}, Registry()))
    c.toolbox.trusted = lambda g: True
    t = {"name": "x", "parameters": {"properties": {"q": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}},
                                                    "size": {"type": "string", "enum": ["Big", "small"]}, "n": {"anyOf": [{"type": "integer"}, {"type": "null"}]}}, "required": ["q"]}}
    assert c.arguments("g", t, '/x see http://a.b/?n=3 tags="a, b" size=big n=4', set())[0] == \
        {"q": "see http://a.b/?n=3", "tags": ["a", "b"], "size": "Big", "n": 4}
    with pytest.raises(Misused):
        c.arguments("g", t, "/x hello size=huge", set())


def test_attached_text_is_not_an_instruction_unless_it_is_the_text():
    loop, _ = setup()
    doc = '\n\n<document name="notes.txt">\nLyon\n</document>'
    say(loop, "/edit-image snow" + doc, images=[PNG])
    assert Studio.calls[0][0] == "snow"
    assert '"Lyon"' in say(loop, "/info" + doc, command="studio.info")[1]          # nothing written: the document is the text
    assert '"Paris"' in say(loop, "/info Paris" + doc, command="studio.info")[1]


class Brush(Studio):
    zones = []

    @tool(text="instruction", needs=["image"])
    async def paint(self, ctx, instruction: str, images_base64: list | None = None, zone_base64: str = "") -> str:
        """Changes a part of a picture."""
        self.zones.append(ctx.zone)
        return "Done.\n[AIRANIS_FILE]" + json.dumps({"name": "a.png", "type": "image/png", "data": PNG})


def test_a_highlighted_part_reaches_the_tools_that_take_it_and_the_model_sees_where():
    from airanis_harness.tools import FILLED, ZONE, takes_zone
    loop, llm = setup()
    brush = Brush()
    loop.toolbox.extensions.items["studio"] = brush
    ctx = Context(user_id="alice", anonymous=False, images=[PNG], zone="mask")
    listed = {c["id"]: c for c in asyncio.run(loop.commands.list(ctx))}
    assert listed["studio.paint"]["zone"] is True and listed["studio.edit_image"]["zone"] is False
    assert "zone_base64" not in [o["name"] for o in listed["studio.paint"]["options"]]
    assert FILLED[ZONE](ctx) == "mask" and takes_zone({"properties": {"zone_base64": {}}}) and not takes_zone(None)

    async def go(command="", **kw):
        req = ChatRequest(messages=[{"role": "user", "content": "/paint red" if command else "Paint it red"}], images=[PNG], zone={"mask": "mask", "view": "coloured"}, command=command, **kw)
        ctx.zone, ctx.images = "mask", [PNG]
        if command:
            return [e async for e in loop.run(req, ctx)]
        return await loop.prepare(req, ctx)
    asyncio.run(go("studio.paint"))
    assert brush.zones == ["mask"] and ctx.zone == "" and len(ctx.images) == 2          # not for the picture made since
    messages, _ = asyncio.run(go())
    assert messages[-1]["images"] == [PNG, "coloured"] and "highlighted" in messages[0]["content"]
    messages, _ = asyncio.run(go(cloud=True))
    assert messages[-1]["images"] == [PNG]


def test_a_picture_cited_by_its_code():
    loop, _ = setup()
    Store.list, before = (lambda self, kind, owner: _docs()), Store.list
    try:
        say(loop, "/edit-image add the hat from #img-hat-c1a2", images=[PNG], implied=True)
        assert Studio.calls[-1][0] == "add the hat from image 2" and Studio.calls[-1][2] == ["b2xk", PNG]
        say(loop, "/edit-image #img-hat-c1a2 in blue", images=[PNG], implied=True)
        assert Studio.calls[-1][0] == "in blue" and Studio.calls[-1][2] == ["b2xk"]
        count = len(Studio.calls)
        _, text = say(loop, "/edit-image the hat from #img-hat-ffff", images=[PNG])
        assert len(Studio.calls) == count and "ffff" in text           # never done without what was named
    finally:
        Store.list = before


async def _docs():
    return [{"id": "c1a2b3", "type": "image/png", "attachment": "x", "size": 3, "title": "hat"}]
