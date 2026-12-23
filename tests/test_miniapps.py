import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from conftest import FakeProvider
from test_builtin import MemoryStore

from airanis_harness.builtin.miniapps import NIGHT, check_layout, next_night
from airanis_harness.extensions import Context, Host, Registry
from airanis_harness.jobs import Jobs
from airanis_harness.loop import ChatLoop
from airanis_harness.texts import T
from airanis_harness.tools import ToolBox

PARIS = ZoneInfo("Europe/Paris")


class Store(MemoryStore):
    async def users(self):
        return [{"id": "alice", "profile": "user"}, {"id": "space:x"}]


class Req:
    def __init__(self, ctx, body):
        self.state = SimpleNamespace(ctx=ctx)
        self._body = body

    async def json(self):
        return self._body


def setup(tmp_path, turns, config=None):
    T.configure("en")
    store = Store()
    reg = Registry()
    reg.load(["airanis_harness.builtin.miniapps", "clock_extension"])
    llm = FakeProvider(turns)
    jobs = Jobs("")
    loop = ChatLoop(llm, ToolBox({}, reg, jobs=jobs))
    loop.store = store
    conf = {"timezone": "Europe/Paris", "layouts_dir": str(tmp_path / "layouts"), **(config or {})}
    asyncio.run(reg.start(lambda e: Host(config=conf, store=store, jobs=jobs, loop=loop, llm=llm)))
    return reg["miniapps"], store, llm


ALICE = Context(user_id="alice", anonymous=False)


def test_next_night():
    assert next_night(datetime(2026, 12, 22, 3, 0, tzinfo=PARIS), "04:30", PARIS) == datetime(2026, 12, 22, 4, 30, tzinfo=PARIS)
    assert next_night(datetime(2026, 12, 22, 4, 30, tzinfo=PARIS), "04:30", PARIS) == datetime(2026, 12, 23, 4, 30, tzinfo=PARIS)


def test_night_blocks_registered_run_and_returned(tmp_path):
    apps, store, llm = setup(tmp_path, [[{"type": "content", "text": "- The news of the night."}]])
    blocks = [{"id": "sum", "title": "Summary", "ask": "Sum up about {nothing}", "widget": "markdown", "tools": ["clock"]},
              {"id": "who", "tool": "clock.whoami"}, {"id": "bad"}]
    out = asyncio.run(apps._route_night("france2027", Req(ALICE, {"blocks": blocks})))
    assert out["blocks"] == {} and out["next"] > 0
    doc = store.data[(NIGHT, "alice", "france2027")]
    assert [b["id"] for b in doc["blocks"]] == ["sum", "who"]           # the block with neither is left out
    # Not due before the night after it was registered; due after.
    assert asyncio.run(apps.night_tick()) == 0
    doc["createdAt"] = int((datetime.now(PARIS) - timedelta(days=2)).timestamp() * 1000)
    assert asyncio.run(apps.night_tick()) == 1
    assert asyncio.run(apps.night_tick()) == 0                          # once a night
    out = asyncio.run(apps._route_night("france2027", Req(ALICE, {"blocks": blocks})))
    assert out["blocks"]["sum"]["widgets"][0]["data"]["text"] == "- The news of the night."
    assert out["blocks"]["who"]["widgets"][0]["data"]["text"] == "alice"
    assert [t["name"] for t in llm.seen[0]["tools"]] == ["clock__now", "clock__whoami"]
    # A block changed (a setting): its old result is dropped, the other kept.
    blocks[0]["ask"] = "Sum up about something else"
    out = asyncio.run(apps._route_night("france2027", Req(ALICE, {"blocks": blocks})))
    assert set(out["blocks"]) == {"who"}
    # Nothing to do any more: forgotten; and forgotten too when nobody opens it.
    asyncio.run(apps._route_night("france2027", Req(ALICE, {"blocks": []})))
    assert (NIGHT, "alice", "france2027") not in store.data
    asyncio.run(apps._route_night("x", Req(ALICE, {"blocks": blocks})))
    store.data[(NIGHT, "alice", "x")]["seenAt"] = 1
    asyncio.run(apps.night_tick())
    assert (NIGHT, "alice", "x") not in store.data


def test_night_needs_sign_in(tmp_path):
    apps, _, _ = setup(tmp_path, [])
    with pytest.raises(HTTPException):
        asyncio.run(apps._route_night("a", Req(Context(), {"blocks": []})))


CATALOG = {"news": {"headlines": {"type": "object", "properties": {"days": {"type": "integer"}, "files": {}},
                                  "required": ["days"]},
                    "search": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}}


def test_check_layout_keeps_what_can_run():
    raw = {"intro": "News.", "questions": ["What's new?", 3],
           "blocks": [{"id": "Top", "title": "Headlines", "tool": "news.headlines", "args": {"days": 2, "colour": "red"}},
                      {"id": "top", "tool": "news.headlines"},                                     # days missing
                      {"tool": "news.nope"},
                      {"id": "theme", "ask": "What do the papers say about {theme}?", "widget": "pie", "tools": ["news", "x"],
                       "refresh": "weekly"},
                      {"id": "q", "tool": "news.search", "args": {"query": "{city}"}},             # unknown setting
                      {"ask": "x", "tool": "news.search"}]}
    config, problems = check_layout(raw, CATALOG, ["news"], {"theme"})
    assert [b["id"] for b in config["blocks"]] == ["top", "theme"]
    assert config["blocks"][0] == {"id": "top", "title": "Headlines", "tool": "news.headlines", "args": {"days": 2}, "refresh": "hourly"}
    assert config["blocks"][1]["widget"] == "markdown" and config["blocks"][1]["tools"] == ["news"]
    assert config["blocks"][1]["refresh"] == "daily" and config["questions"] == ["What's new?"]
    text = "\n".join(problems)
    for bit in ("no parameter colour", "needs days", "no tool 'news.nope'", "unknown widget", "unknown setting(s) city",
                "either \"tool\" or \"ask\"", "refresh must be"):
        assert bit in text


def test_composed_once_then_kept(tmp_path):
    bad = json.dumps({"blocks": [{"id": "now", "tool": "clock.now", "args": {"zone": "x"}}]})
    good = json.dumps({"intro": "Time.", "blocks": [{"id": "now", "title": "Now", "tool": "clock.now", "args": {"timezone": "{tz}"}}],
                       "questions": ["What time is it in Tokyo?"]})
    apps, _, llm = setup(tmp_path, [[{"type": "content", "text": bad}], [{"type": "content", "text": "Here: " + good}]])
    body = {"app": "clock", "label": "Clock", "prompt": "The time where I want.", "tools": ["clock", "nope"],
            "settings": [{"param": "tz", "label": "Time zone"}]}
    out = asyncio.run(apps._route_layout(Req(ALICE, body)))
    assert out["config"]["blocks"][0]["args"] == {"timezone": "{tz}"} and not out["edited"]
    assert len(llm.seen) == 2 and "no parameter zone" in llm.seen[1]["messages"][-1]["content"]
    assert "clock.now(timezone: string)" in llm.seen[0]["messages"][1]["content"]
    # Kept: no model the second time; regenerating is for administrators.
    assert asyncio.run(apps._route_layout(Req(ALICE, {**body, "regenerate": True}))) == out and len(llm.seen) == 2
    # A description changed: composed again.
    llm.turns.append([{"type": "content", "text": good}])
    asyncio.run(apps._route_layout(Req(ALICE, {**body, "prompt": "Another one."})))
    assert len(llm.seen) == 3
    # Written by hand ("edited"): given as it is, whatever changes.
    path = tmp_path / "layouts" / "clock.json"
    saved = json.loads(path.read_text())
    saved["edited"] = True
    saved["config"]["intro"] = "Mine."
    path.write_text(json.dumps(saved))
    out = asyncio.run(apps._route_layout(Req(ALICE, {**body, "prompt": "Yet another."})))
    assert out["edited"] and out["config"]["intro"] == "Mine." and len(llm.seen) == 3


def test_composition_that_never_fits_fails(tmp_path):
    apps, _, _ = setup(tmp_path, [[{"type": "content", "text": "no json"}], [{"type": "content", "text": "{}"}]])
    with pytest.raises(HTTPException) as e:
        asyncio.run(apps._route_layout(Req(ALICE, {"app": "a", "prompt": "p", "tools": ["clock"]})))
    assert e.value.status_code == 502
