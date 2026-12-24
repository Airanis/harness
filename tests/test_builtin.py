import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from airanis_harness.builtin import ical
from airanis_harness.extensions import Context, Host, Registry
from airanis_harness.texts import T

PARIS = ZoneInfo("Europe/Paris")


class MemoryStore:
    def __init__(self):
        self.data = {}

    async def list(self, kind, owner):
        return [dict(v) for (k, o, _), v in self.data.items() if k == kind and o == owner]

    async def save(self, kind, entity_id, data, owner):
        self.data[(kind, owner, entity_id)] = dict(data)

    async def delete(self, kind, entity_id, owner):
        self.data.pop((kind, owner, entity_id), None)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def reg():
    T.configure("en")
    store = MemoryStore()
    r = Registry()
    r.load(["airanis_harness.builtin.tasks", "airanis_harness.builtin.calendar"])
    run(r.start(lambda ext: Host(config={"timezone": "Europe/Paris"}, store=store)))
    r.store = store
    return r


ALICE = Context(user_id="alice", anonymous=False)


def call(reg, group, tool, **args):
    out = run(reg.call(group, tool, args, ALICE))
    try:
        return json.loads(out)
    except ValueError:
        return out


def test_tasks(reg):
    added = call(reg, "tasks", "tasks_add", titles=["Buy bread", "Call the plumber"])["added"]
    assert len(added) == 2
    assert call(reg, "tasks", "tasks_done", task="bread") == {"task": "Buy bread", "done": True}
    listed = call(reg, "tasks", "tasks_list")
    assert [t["title"] for t in listed["tasks"]] == ["Call the plumber"]
    assert len(call(reg, "tasks", "tasks_list", include_done=True)["tasks"]) == 2
    assert "No task" in call(reg, "tasks", "tasks_done", task="nothing like it")
    assert call(reg, "tasks", "tasks_clear_done") == {"deleted": 1}
    other = run(reg.call("tasks", "tasks_list", {}, Context(user_id="bob", anonymous=False)))
    assert json.loads(other)["tasks"] == []


def test_calendar_series_across_dst(reg):
    out = call(reg, "calendar", "calendar_add_event", title="Swimming", start="2026-10-19T18:30",
               end="2026-10-26T19:30", recurrence="weekly", recurrence_weekdays=["monday"], recurrence_count=4,
               person="Sam")
    assert out["added"]["title"] == "[Sam] Swimming"
    assert out["recurrence"] == "FREQ=WEEKLY;BYDAY=MO;COUNT=4"
    ev = call(reg, "calendar", "calendar_events", start="2026-10-19", end="2026-11-30")["events"]
    assert [e["start"][-5:] for e in ev] == ["18:30"] * 4          # same local time after the change of hour
    assert ev[0]["end"].endswith("19:30")                          # first occurrence end kept on its day
    assert call(reg, "calendar", "calendar_person_events", person="sam", days_back=3650)["count"] >= 0
    busy = call(reg, "calendar", "calendar_check_availability", start="2026-11-02T19:00")
    assert busy["free"] is False
    slots = call(reg, "calendar", "calendar_free_slots", day="2026-11-02", from_hour=17, to_hour=21)
    assert slots["free_slots"] == ["17:00 → 18:30", "19:30 → 21:00"]


def test_calendar_all_day_update_delete(reg):
    out = call(reg, "calendar", "calendar_add_event", title="Holidays", start="2026-12-21", end="2026-12-23")
    eid = out["added"]["id"]
    occ = ical.occurrences(run(reg.store.list("event", "alice")), datetime(2026, 12, 1, tzinfo=PARIS),
                           datetime(2027, 1, 1, tzinfo=PARIS), PARIS)
    assert occ[0]["start"].startswith("2026-12-21T00:00") and occ[0]["end"].startswith("2026-12-24T00:00")
    up = call(reg, "calendar", "calendar_update_event", event_id=eid, title="Christmas holidays")
    assert up["updated"]["title"] == "Christmas holidays"
    assert call(reg, "calendar", "calendar_delete_event", event_id=eid)["deleted"]["id"] == eid
    assert "No event" in call(reg, "calendar", "calendar_delete_event", event_id=eid)
    assert "end must be after" in call(reg, "calendar", "calendar_add_event", title="x", start="2026-12-02T10:00",
                                       end="2026-12-02T09:00")


ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:abc
SUMMARY:Dentist
DTSTART;TZID=Europe/Paris:%(day)sT100000
DTEND;TZID=Europe/Paris:%(day)sT110000
END:VEVENT
BEGIN:VEVENT
UID:weekly
SUMMARY:Yoga
DTSTART;TZID=Europe/Paris:%(day)sT080000
DTEND;TZID=Europe/Paris:%(day)sT090000
RRULE:FREQ=WEEKLY;COUNT=3
END:VEVENT
END:VCALENDAR
"""


def test_import_is_read_only_and_idempotent(reg, monkeypatch):
    cal = reg["calendar"]
    day = (datetime.now(PARIS) + timedelta(days=3)).strftime("%Y%m%d")
    body = ICS % {b"day": day.encode()}

    class Resp:
        content = body
        def raise_for_status(self):
            pass

    class Client:
        def __init__(self, **kw):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            pass
        async def get(self, url):
            return Resp()

    import airanis_harness.builtin.calendar as mod
    monkeypatch.setattr(mod.httpx, "AsyncClient", Client)
    feed = {"user": "alice", "name": "proton", "label": "Proton", "url": "https://secret", "every": 15, "proxy": None}
    cal.status["proton"] = {"label": "Proton"}
    state = run(cal.import_feed(feed))
    assert state["events"] == 4 and state["changed"] == 4 and not state["last_error"]
    assert run(cal.import_feed(feed))["changed"] == 0                 # nothing rewritten the second time
    ev = call(reg, "calendar", "calendar_events", start=day[:4] + "-" + day[4:6] + "-" + day[6:])["events"]
    dentist = next(e for e in ev if e["title"] == "Dentist")
    assert dentist["read_only"] == "Proton" and dentist["start"].endswith("10:00")
    assert "read-only" in call(reg, "calendar", "calendar_delete_event", event_id=dentist["id"])


def test_export_contains_own_events_only(reg):
    call(reg, "calendar", "calendar_add_event", title="Mine", start="2026-12-02T10:00", recurrence="daily",
         recurrence_count=2)
    run(reg.store.save("event", "feed-x-1", {"id": "feed-x-1", "title": "Theirs", "start": 1, "end": 2,
                                            "source": "feed:x", "readOnly": True}, "alice"))
    data = ical.to_ics(run(reg.store.list("event", "alice")), "Test", PARIS).decode()
    assert "SUMMARY:Mine" in data and "Theirs" not in data and "RRULE:FREQ=DAILY;COUNT=2" in data


def test_french_day_names():
    T.configure("fr")
    try:
        names = [d for d in T("calendar.weekdays").split(",")]
        assert ical.build_rrule("weekly", weekdays=["lundi", "mer"], local_day_names=names) == "FREQ=WEEKLY;BYDAY=MO,WE"
    finally:
        T.configure("en")


def test_routes(reg, monkeypatch):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    cal = reg["calendar"]
    cal.exports = [{"user": "alice", "token": "t" * 32, "name": "Alice"}]
    call(reg, "calendar", "calendar_add_event", title="Mine", start="2026-12-02T10:00")
    app = FastAPI()

    @app.middleware("http")
    async def ctx(request: Request, call_next):
        user = request.headers.get("x-user", "")
        request.state.ctx = Context(user_id=user, anonymous=not user)
        return await call_next(request)

    app.include_router(cal.router)
    client = TestClient(app)
    r = client.get(f"/calendar/export/{'t' * 32}.ics")
    assert r.status_code == 200 and "SUMMARY:Mine" in r.text
    assert client.get(f"/calendar/export/{'u' * 32}.ics").status_code == 404
    assert client.get("/calendar/occurrences?start=2026-12-01").status_code == 401
    items = client.get("/calendar/occurrences?start=2026-12-01", headers={"x-user": "alice"}).json()["items"]
    assert items[0]["title"] == "Mine" and items[0]["start"] == "2026-12-02T10:00+01:00"


def test_feed_links_are_masked_in_logs(caplog):
    import logging
    from airanis_harness.builtin.calendar import Calendar
    cal = Calendar()
    cal.setup(Host(config={"feeds": [{"user": "a", "name": "p", "url": "https://cal.example/secret/x.ics?k=1"}]},
                   store=MemoryStore()))
    with caplog.at_level(logging.INFO, logger="httpx"):
        logging.getLogger("httpx").info('HTTP Request: GET %s "HTTP/1.1 200 OK"', "https://cal.example/secret/x.ics?k=1")
    assert "secret" not in caplog.text and "<calendar link>" in caplog.text


def test_export_tokens_are_masked_in_access_logs(caplog):
    import logging
    from airanis_harness.builtin.calendar import Calendar
    Calendar().setup(Host(config={"exports": [{"user": "a", "token": "t" * 40}]}, store=MemoryStore()))
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:0", "GET",
                                                 "/calendar/export/" + "t" * 40 + ".ics", "1.1", 200)
    assert "tttt" not in caplog.text and "/calendar/export/<token>.ics" in caplog.text


@pytest.fixture
def rem():
    T.configure("en")
    store = MemoryStore()
    r = Registry()
    r.load(["airanis_harness.builtin.reminders"])
    run(r.start(lambda ext: Host(config={"timezone": "Europe/Paris"}, store=store)))
    r.store = store
    return r


def test_reminders(rem):
    soon = (datetime.now(PARIS) + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    added = call(rem, "reminders", "reminders_add", text="Call the garage", at=soon.strftime("%Y-%m-%dT%H:%M"), alarm=True)["added"]
    assert added["alarm"] and added["at"].startswith(soon.strftime("%Y-%m-%dT08:00"))
    saved = next(iter(rem.store.data.values()))
    assert saved["at"] == int(soon.timestamp() * 1000) and saved["done"] is False
    assert "past" in call(rem, "reminders", "reminders_add", text="x", at="2020-01-01T10:00")
    assert "YYYY" in call(rem, "reminders", "reminders_add", text="x", at="tomorrow")
    assert [r["text"] for r in call(rem, "reminders", "reminders_list")["reminders"]] == ["Call the garage"]
    assert call(rem, "reminders", "reminders_cancel", reminder="garage")["cancelled"]["text"] == "Call the garage"
    assert call(rem, "reminders", "reminders_list")["reminders"] == []


def test_notify_writes_a_notification_document():
    from airanis_harness.entities import notify
    store = MemoryStore()
    run(notify(store, "alice", "Report", "It is   ready", "c1"))
    (kind, owner, _), doc = next(iter(store.data.items()))
    assert (kind, owner, doc["body"], doc["conversationId"]) == ("notification", "alice", "It is ready", "c1")
    run(notify(None, "alice", "x", "y"))                    # no store: nothing, no error


def test_workdoc_sections_versions_and_autoload():
    T.configure("en")
    store = MemoryStore()
    r = Registry()
    r.load(["airanis_harness.builtin.workdoc"])
    run(r.start(lambda ext: Host(config={}, store=store)))
    ctx = Context(user_id="alice", anonymous=False, project="p1")
    assert r.autoload("hello", ctx) == ["workdoc"]
    assert r.autoload("hello", Context(user_id="alice", anonymous=False)) == []
    call = lambda tool, **a: run(r.call("workdoc", tool, a, ctx))
    assert "empty" in call("read")
    call("write_section", title="Plan", content="1. A")
    call("append", text="first idea")
    call("write_section", title="plan", content="1. A\n2. B")
    doc = call("read")
    assert doc.count("## Plan") == 1 and "2. B" in doc and "## Journal" in doc and "first idea" in doc
    assert call("read", section="journal").startswith("## Journal")
    versions = [v for (k, o, _), v in store.data.items() if k == "workdoc_version"]
    assert len(versions) == 2 and all(v["project"] == "p1" for v in versions)


def test_artifacts_versions_widget_and_targeted_edits():
    from airanis_harness import widgets
    T.configure("en")
    store = MemoryStore()
    r = Registry()
    r.load(["airanis_harness.builtin.artifacts"])
    run(r.start(lambda ext: Host(config={}, store=store)))
    ctx = Context(user_id="alice", anonymous=False, conversation="c1")
    assert r.autoload("hello", ctx) == []
    assert r.autoload("make me a quiz", ctx) == ["artifacts"]
    call = lambda tool, **a: run(r.call("artifacts", tool, a, ctx))
    page = "<html><head><title>Quiz</title></head><body>\n  <button>Go</button>\n</body></html>"
    text, shown = widgets.extract(call("create", content=page))
    assert shown[0]["type"] == "artifact" and shown[0]["title"] == "Quiz" and shown[0]["data"]["version"] == 1
    assert "<button>" not in text
    assert r.autoload("make it blue", ctx) == ["artifacts"]          # an artifact here: changes need no keyword
    _, shown = widgets.extract(call("edit", replacements=[{"find": "<button>Go</button>", "replace": "<button>Start</button>"}]))
    assert shown[0]["data"]["version"] == 2
    assert "FAILED" in call("edit", replacements=[{"find": "nowhere", "replace": "x"}])
    assert "Start" in call("read")
    call("restore", version=1)
    a = next(v for (k, o, _), v in store.data.items() if k == "artifact")
    assert [v["n"] for v in a["versions"]] == [1, 2, 3] and "Go</button>" in a["versions"][-1]["content"]
    assert a["conversation"] == "c1"
    other = Context(user_id="alice", anonymous=False, conversation="c2")
    assert "No artifact in this conversation" in run(r.call("artifacts", "read", {}, other))
    assert "Quiz" in run(r.call("artifacts", "read", {"id": "quiz"}, other))


def test_checklist_page_keeps_ids_and_escapes():
    from airanis_harness import widgets
    from airanis_harness.builtin import checklist_page
    T.configure("en")
    store = MemoryStore()
    r = Registry()
    r.load(["airanis_harness.builtin.artifacts"])
    run(r.start(lambda ext: Host(config={}, store=store)))
    ctx = Context(user_id="alice", anonymous=False, conversation="c1")
    call = lambda tool, **a: run(r.call("artifacts", tool, a, ctx))
    items = [{"title": "The Roman bridge", "hint": "over the river", "explanation": "One arch </script><b>", "group": "River"},
             {"title": "The Roman bridge"}, {"hint": "no title"}, "The theatre"]
    text, shown = widgets.extract(call("checklist", title="A <walk>", items=items))
    assert shown[0]["type"] == "artifact" and shown[0]["title"] == "A <walk>" and "arch" not in text
    a = next(v for (k, _, _), v in store.data.items() if k == "artifact")
    page = a["versions"][-1]["content"]
    assert a["conversation"] == "c1" and "A &lt;walk&gt;" in page and "</script><b>" not in page and "@ITEMS@" not in page
    assert [i["id"] for i in checklist_page.items_of(items)] == ["the-roman-bridge", "the-roman-bridge-2", "the-theatre"]
    assert "FAILED" in call("checklist", title="x", items=[])
    T.configure("fr")
    assert r.autoload("transforme cette discussion en mini-appli", ctx) == ["artifacts"]
    T.configure("en")


def test_phone_actions_go_to_the_app_and_children_keep_to_the_phone():
    from airanis_harness.tools import device_action
    T.configure("en")
    r = Registry()
    r.load(["airanis_harness.builtin.phone"])
    run(r.start(lambda ext: Host(config={}, store=None)))
    adult = Context(user_id="a", anonymous=False, provenance="android")
    text, act = device_action(run(r.call("phone", "timer", {"seconds": 600}, adult)))
    assert act == {"type": "timer", "seconds": 600, "label": ""} and "10" in text
    _, act = device_action(run(r.call("phone", "call", {"contact": "Paul"}, adult)))
    assert act["type"] == "call" and act["contact"] == "Paul"
    child = Context(user_id="c", anonymous=False, provenance="voice", profile="child")
    assert device_action(run(r.call("phone", "flashlight", {"on": True}, child)))[1] == {"type": "flashlight", "on": True}
    assert device_action(run(r.call("phone", "call", {"contact": "Paul"}, child)))[1] is None
    web = Context(user_id="a", anonymous=False, provenance="web")
    assert device_action(run(r.call("phone", "timer", {"seconds": 60}, web)))[1] is None


def test_home_widgets_are_checked_and_only_for_phones():
    from airanis_harness.tools import device_action
    T.configure("en")
    r = Registry()
    r.load(["airanis_harness.builtin.phone"])
    run(r.start(lambda ext: Host(config={}, store=None)))

    def make(blocks, title="My day", **ctx):
        c = Context(user_id="a", anonymous=False, **{"provenance": "android", **ctx})
        return device_action(run(r.call("phone", "home_widget", {"title": title, "blocks": blocks}, c)))

    text, act = make([{"type": "tasks", "max": 500, "script": "x"}, {"type": "weather", "place": " Quimper "},
                      {"type": "countdown", "date": "2027-07-01", "label": "Holidays"},
                      {"type": "button", "label": "Shopping", "action": "chat", "prompt": "Add to my list: "}])
    assert act == {"type": "widget", "title": "My day", "blocks": [
        {"type": "tasks", "max": 31}, {"type": "weather", "place": "Quimper"},
        {"type": "countdown", "date": "2027-07-01", "label": "Holidays"},
        {"type": "button", "label": "Shopping", "action": "chat", "prompt": "Add to my list:"}]}
    assert "My day" in text
    for bad in ([], [{"type": "html", "text": "x"}], [{"type": "weather"}], [{"type": "text", "text": "x"}] * 9, ["x"], [{"type": ["text"]}],
                [{"type": "countdown", "date": "soon", "label": "x"}], [{"type": "button", "label": "x", "action": "vault"}],
                [{"type": "tasks", "max": "many"}]):
        text, act = make(bad)
        assert act is None and "not made" in text, bad
    assert make([{"type": "tasks"}], title=" ")[1] is None
    text, act = make([{"type": "tasks"}], provenance="android:ios")
    assert act["title"] == "My day" and "long press" in text
    assert make([{"type": "tasks"}], provenance="web")[1] is None
    assert make([{"type": "tasks"}], profile="child")[1] is None


def test_documents_keep_show_and_forget():
    import base64 as b64
    import io as _io
    from PIL import Image
    from airanis_harness import widgets

    class Memory:
        def __init__(self):
            self.docs = {}

        async def store_document(self, name, **kw):
            self.docs["d1"] = {"id": "d1", "memory": name, "kind": "document", "title": kw["title"], "text": kw["text"],
                               "file_mime": kw["mime"], "fields": kw["fields"]}
            return "d1"

        async def matches(self, names, query, n=12):
            return [dict(d, distance=0.2) for d in self.docs.values() if d["memory"] in names]

        async def items(self, names):
            return [dict(d) for d in self.docs.values() if d["memory"] in names]

        async def delete(self, name, item_id):
            self.docs.pop(item_id, None)

    class Llm:
        seen = None

        async def stream(self, messages, tools=None, **kw):
            Llm.seen = messages[0]
            yield {"type": "content", "text": 'Voici : {"type": "licence", "title": "Carte de bibliothèque", '
                                              '"description": "Niveau 2, n° 42.", "fields": {"numero": "42"}}'}

    T.configure("en")
    memory = Memory()
    r = Registry()
    r.load(["airanis_harness.builtin.documents"])
    run(r.start(lambda ext: Host(config={}, memory=memory, llm=Llm())))
    buf = _io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(buf, format="PNG")
    ctx = Context(user_id="alice", anonymous=False, memories=["u0123456789_chat"],
                  images=[b64.b64encode(buf.getvalue()).decode()])
    out = run(r.call("documents", "keep_document", {}, ctx))
    text, shown = widgets.extract(out)
    assert "Carte de bibliothèque" in text and Llm.seen.get("images")
    assert shown[0]["type"] == "gallery"
    assert shown[0]["data"]["items"][0]["image"] == "/api/memory/memories/chat/items/d1/file"
    assert memory.docs["d1"]["fields"]["numero"] == "42"
    assert "d1" in run(r.call("documents", "list_documents", {}, ctx))
    _, shown = widgets.extract(run(r.call("documents", "show_document", {"query": "licence"}, ctx)))
    assert shown and shown[0]["data"]["items"][0]["title"] == "Carte de bibliothèque"
    run(r.call("documents", "forget_document", {"id": "d1"}, ctx))
    assert not memory.docs
    empty = Context(user_id="alice", anonymous=False, memories=["u0123456789_chat"])
    assert "no photo" in run(r.call("documents", "keep_document", {}, empty))


class SpacesStore(MemoryStore):
    """MemoryStore plus the store routes the shared lists use: /spaces and ?space= (owner "space:<name>")."""

    def __init__(self, spaces):
        super().__init__()
        self.spaces = spaces            # name -> members

    async def call(self, method, path, owner, body=None):
        from urllib.parse import parse_qs, unquote, urlsplit
        url = urlsplit(path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/spaces":
            return {"spaces": [{"name": n, "label": n.capitalize(), "readOnly": False}
                               for n, members in self.spaces.items() if owner in members]}
        space = q.get("space", "")
        assert owner in self.spaces[space]
        parts = [unquote(p) for p in url.path.strip("/").split("/")]
        who = f"space:{space}"
        if method == "GET":
            return {"records": [{"id": d["id"], "data": json.dumps(d), "deleted": False} for d in await self.list(parts[1], who)]}
        if method == "PUT":
            await self.save(parts[1], parts[2], body, who)
        else:
            await self.delete(parts[1], parts[2], who)
        return {"ok": True}


def test_task_checklist_and_shared_list():
    T.configure("en")
    store = SpacesStore({"family": {"alice", "bob"}})
    r = Registry()
    r.load(["airanis_harness.builtin.tasks"])
    run(r.start(lambda ext: Host(config={}, store=store)))
    bob = Context(user_id="bob", anonymous=False)

    added = call(r, "tasks", "tasks_add", titles=["Avignon"], checklist=["- Toothbrush\n- Swimsuit", "Book"], list="family")
    assert added["added"][0]["list"] == "Family" and added["added"][0]["checklist"] == 3
    # Bob sees it and ticks an item; Alice sees the tick.
    assert json.loads(run(r.call("tasks", "tasks_list", {}, bob)))["tasks"][0]["checklist"] == "0/3"
    run(r.call("tasks", "tasks_checklist", {"task": "avignon", "check": ["swim"]}, bob))
    items = call(r, "tasks", "tasks_list", task="Avignon")["task"]["items"]
    assert [i["done"] for i in items] == [False, True, False]

    # A new trip copies the luggage, unticked, without duplicates.
    call(r, "tasks", "tasks_add", titles=["Montpellier"], checklist=["Book"])
    out = call(r, "tasks", "tasks_checklist", task="Montpellier", copy_from="Avignon")
    assert [i["item"] for i in out["checklist"]] == ["Book", "Toothbrush", "Swimsuit"]
    assert not any(i["done"] for i in out["checklist"])
    out = call(r, "tasks", "tasks_checklist", task="Montpellier", check=["*"])
    assert all(i["done"] for i in out["checklist"])
    assert call(r, "tasks", "tasks_checklist", task="Montpellier", remove=["done"])["checklist"] == []

    # Moved to the own list: out of the shared one.
    call(r, "tasks", "tasks_edit", task="Avignon", move_to="mine")
    assert json.loads(run(r.call("tasks", "tasks_list", {}, bob)))["tasks"] == []
    assert "No list" in call(r, "tasks", "tasks_add", titles=["x"], list="neighbours")


def test_notes():
    T.configure("en")
    store = MemoryStore()
    r = Registry()
    r.load(["airanis_harness.builtin.notes"])
    run(r.start(lambda ext: Host(config={}, store=store)))
    added = call(r, "notes", "notes_add", text="Gate: 4521\nBack door: 1234", title="")["added"]
    assert added["title"] == "Gate: 4521"
    call(r, "notes", "notes_add", text="Dune\nFoundation", title="Books to read")
    # A note written by an older app: text only.
    run(store.save("note", "old", {"id": "old", "text": "Boiler serviced in May", "updatedAt": 1}, "alice"))
    listed = call(r, "notes", "notes_list")
    assert [n["title"] for n in listed["notes"]][-1] == "Boiler serviced in May"
    assert [n["title"] for n in call(r, "notes", "notes_list", query="foundation")["notes"]] == ["Books to read"]
    out = call(r, "notes", "notes_edit", note="books", append="Hyperion")
    assert out["note"] == "Books to read"
    assert call(r, "notes", "notes_read", note="Books to read")["note"]["text"] == "Dune\nFoundation\nHyperion"
    assert "No note" in call(r, "notes", "notes_read", note="nothing like it")
    assert call(r, "notes", "notes_delete", note="boiler") == {"deleted": "Boiler serviced in May"}
    other = run(r.call("notes", "notes_list", {}, Context(user_id="bob", anonymous=False)))
    assert json.loads(other)["notes"] == []


def test_extract_reads_office_and_text():
    import io
    import zipfile
    from airanis_harness.extract import extract
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:p><w:t>Bonjour &amp; merci</w:t></w:p><w:p><w:t>Fin</w:t></w:p></w:document>")
    assert extract("a.docx", "", buf.getvalue())["text"] == "Bonjour & merci\nFin"
    assert extract("a.md", "text/markdown", "# Titre".encode())["text"] == "# Titre"
    try:
        extract("a.bin", "", b"\x00\x01")
        raise AssertionError("binary accepted")
    except ValueError:
        pass
