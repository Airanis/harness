import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from conftest import FakeProvider
from test_builtin import MemoryStore

from airanis_harness.builtin.schedule import is_due, next_run
from airanis_harness.extensions import Context, Host, Registry
from airanis_harness.jobs import Jobs
from airanis_harness.loop import ChatLoop, ChatRequest
from airanis_harness.texts import T
from airanis_harness.tools import ToolBox

PARIS = ZoneInfo("Europe/Paris")


class Store(MemoryStore):
    async def users(self):
        return [{"id": "alice", "profile": "user"}, {"id": "kid", "profile": "child"}, {"id": "space:x"}]


def test_next_run_and_due():
    t = {"frequency": "weekly", "weekdays": ["MO", "TH"], "time": "07:30", "enabled": True}
    wed = datetime(2026, 12, 9, 12, 0, tzinfo=PARIS)
    assert next_run(t, wed, PARIS) == datetime(2026, 12, 10, 7, 30, tzinfo=PARIS)
    created = int(datetime(2026, 12, 9, 12, 0, tzinfo=PARIS).timestamp() * 1000)
    assert not is_due({**t, "createdAt": created}, datetime(2026, 12, 10, 7, 0, tzinfo=PARIS), PARIS)
    assert is_due({**t, "createdAt": created}, datetime(2026, 12, 10, 7, 31, tzinfo=PARIS), PARIS)
    ran = int(datetime(2026, 12, 10, 7, 31, tzinfo=PARIS).timestamp() * 1000)
    assert not is_due({**t, "createdAt": created, "lastRunAt": ran}, datetime(2026, 12, 11, 9, 0, tzinfo=PARIS), PARIS)
    once = {"frequency": "once", "date": "2026-12-10", "time": "09:00", "createdAt": created}
    assert is_due(once, datetime(2026, 12, 10, 9, 0, tzinfo=PARIS), PARIS)
    assert not is_due({**once, "lastRunAt": ran}, datetime(2026, 12, 12, tzinfo=PARIS), PARIS)
    assert next_run({**t, "enabled": False}, wed, PARIS) is None


def test_tool_then_run_as_the_owner(tmp_path):
    T.configure("en")
    store = Store()
    reg = Registry()
    reg.load(["airanis_harness.builtin.schedule", "clock_extension"])
    llm = FakeProvider([[{"type": "content", "text": "Here is your summary."}],
                        [{"type": "content", "text": "Kid answer."}]])
    jobs = Jobs("")
    loop = ChatLoop(llm, ToolBox({}, reg, jobs=jobs))
    asyncio.run(reg.start(lambda e: Host(config={"timezone": "Europe/Paris"}, store=store, jobs=jobs, loop=loop)))
    sched = reg["schedule"]
    alice = Context(user_id="alice", anonymous=False)
    out = json.loads(asyncio.run(reg.call("schedule", "schedule_task", {
        "title": "Morning", "prompt": "Summarise the news", "frequency": "daily", "time_of_day": "07:00"}, alice)))
    assert out["scheduled"]["next"].endswith("07:00")
    assert "weekly task needs" in asyncio.run(reg.call("schedule", "schedule_task", {
        "title": "x", "prompt": "y", "frequency": "weekly"}, alice))
    # Make it due, and give the kid one too: each runs with its owner's profile.
    task = next(iter(v for (k, u, _), v in store.data.items() if k == "scheduled_task"))
    task["createdAt"] = int((datetime.now(PARIS) - timedelta(days=2)).timestamp() * 1000)
    store.data[("scheduled_task", "kid", "k1")] = {"id": "k1", "title": "Kid", "prompt": "Story", "frequency": "once",
                                                  "date": "2020-01-01", "time": "08:00", "enabled": True}
    assert asyncio.run(sched.tick()) == 2
    assert asyncio.run(sched.tick()) == 0                       # not twice for the same slot
    convs = [v for (k, u, _), v in store.data.items() if k == "conversation" and u == "alice"]
    assert convs[0]["messages"][-1]["content"] == "Here is your summary." and convs[0]["title"] == "Morning"
    assert any("It is" in m["content"] for m in llm.seen[0]["messages"] if m["role"] == "system")   # run hint
    assert llm.seen[0]["tools"] and all(not t["name"].startswith("schedule__") for t in llm.seen[0]["tools"])
    kid_tools = llm.seen[1]["tools"] or []
    assert [t["name"] for t in kid_tools] == ["clock__now", "clock__whoami"]   # clock allows children
    assert [j["status"] for j in jobs.of("alice")] == ["done"]
    stored = store.data[("scheduled_task", "alice", task["id"])]
    assert stored["lastRunAt"] and stored["conversationId"] == convs[0]["id"] and stored["nextRunAt"]


def test_voice_hint():
    T.configure("fr")
    try:
        reg = Registry()
        llm = FakeProvider([[{"type": "content", "text": "Oui."}]])
        loop = ChatLoop(llm, ToolBox({}, reg))
        asyncio.run(_collect(loop, ChatRequest(messages=[{"role": "user", "content": "salut"}], assistant="Lumi")))
        assert "Tu es Lumi" in llm.seen[0]["messages"][0]["content"]
    finally:
        T.configure("en")


async def _collect(loop, req):
    return [e async for e in loop.run(req, Context(user_id="a", anonymous=False))]
