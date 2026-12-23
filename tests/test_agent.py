import asyncio
import json
from types import SimpleNamespace

from conftest import FakeProvider
from test_schedule import Store

from airanis_harness.builtin.agent import needs_confirmation, parse_steps
from airanis_harness.extensions import Context, Extension, Host, Registry, tool
from airanis_harness.help import Help
from airanis_harness.jobs import Jobs
from airanis_harness.loop import ChatLoop
from airanis_harness.texts import T
from airanis_harness.tools import ToolBox


class Mail(Extension):
    group = "mail"
    label = "Mail"
    description = "The person's mailbox."
    examples = ["Any mail from Bob?"]

    def __init__(self):
        super().__init__()
        self.sent = []

    @tool(readonly=True)
    def mail_inbox(self) -> str:
        """The unread mails."""
        return "Bob: can you send me the report?"

    @tool
    def mail_send(self, to: str, text: str) -> str:
        """Send a mail."""
        self.sent.append((to, text))
        return "sent"


def req(ctx):
    return SimpleNamespace(state=SimpleNamespace(ctx=ctx))


def calls(name, **args):
    return [{"type": "tool_calls", "calls": [{"name": name, "arguments": args}]}]


def test_confirmation_rules_and_plans():
    assert needs_confirmation("mail", "mail_send", {}, set(), set())
    assert needs_confirmation("x", "supprimer_fichier", {}, set(), set())
    assert not needs_confirmation("mail", "mail_inbox", {}, set(), set())
    assert not needs_confirmation("mail", "mail_send", {"readOnlyHint": True}, set(), set())
    assert needs_confirmation("files", "rename", {"destructiveHint": True}, set(), set())
    assert not needs_confirmation("mail", "mail_send", {}, set(), {"mail"})
    assert needs_confirmation("web", "fetch", {}, {"web__fetch"}, set())
    assert parse_steps('Sure: ["Read", "Reply"]', 8) == ["Read", "Reply"]
    assert parse_steps('{"steps": [{"title": "A"}]}', 8) == ["A"]
    assert parse_steps("1. One\n2. Two\n3. Three", 2) == ["One", "Two"]


def test_task_waits_for_the_send_then_finishes():
    T.configure("en")
    store, jobs, mail = Store(), Jobs(""), Mail()

    async def main():
        reg = Registry()
        reg.register(mail)
        reg.load(["airanis_harness.builtin.agent"])
        llm = FakeProvider([
            [{"type": "content", "text": '["Read the inbox", "Reply to Bob"]'}],        # plan
            calls("mail__mail_inbox"), [{"type": "content", "text": "Bob wants the report."}],
            calls("mail__mail_send", to="bob", text="Here it is"),
            [{"type": "content", "text": "I wanted to send Bob the report."}],
            [{"type": "content", "text": "Bob got the report."}],                         # report
        ])
        loop = ChatLoop(llm, ToolBox({}, reg, jobs=jobs))
        await reg.start(lambda e: Host(config={}, store=store, jobs=jobs, loop=loop, llm=llm))
        agent = reg["agent"]
        assert "agent" not in loop.toolbox.groups(Context(user_id="alice", anonymous=False))   # no tools: no group
        alice = Context(user_id="alice", anonymous=False)
        task = await agent._route_new(SimpleNamespace(objective="Answer Bob"), req(alice))
        await agent._running[f"alice/{task['id']}"]
        task = await agent._route_get(task["id"], req(alice))
        assert task["status"] == "waiting" and task["waiting"]["tool"] == "mail_send" and mail.sent == []
        assert [s["state"] for s in task["steps"]] == ["done", "running"]
        job = jobs.items[task["jobId"]]
        assert job["status"] == "running" and "Waiting" in job["message"] and job["progress"] == 0.5
        task = await agent._route_confirm(task["id"], SimpleNamespace(approve=True), req(alice))
        await agent._running[f"alice/{task['id']}"]
        task = await agent._route_get(task["id"], req(alice))
        assert mail.sent == [("bob", "Here it is")] and task["status"] == "done"
        assert task["result"] == "Bob got the report." and jobs.items[task["jobId"]]["status"] == "done"
        conv = store.data[("conversation", "alice", task["conversationId"])]
        assert conv["origin"] == "agent" and conv["messages"][-1]["content"] == "Bob got the report."

    asyncio.run(main())


def test_help_lists_groups_and_writes_missing_examples(tmp_path):
    T.configure("en")

    class Notes(Extension):
        group = "memos"
        label = "Notes"
        description = "Short notes."

        @tool
        def memos_add(self, text: str) -> str:
            """Add a note."""
            return "ok"

    async def main():
        reg = Registry()
        reg.register(Mail())
        reg.register(Notes())
        llm = FakeProvider([[{"type": "content", "text": '["Note that the boiler was serviced", "Add a note: call mum"]'}]])
        help_ = Help(ToolBox({}, reg), llm, str(tmp_path / "help.json"))
        ctx = Context(user_id="alice", anonymous=False)
        groups, pending = await help_.groups(ctx)
        by_id = {g["id"]: g for g in groups}
        assert by_id["mail"]["examples"] == ["Any mail from Bob?"] and pending == 1 and by_id["memos"]["examples"] == []
        for _ in range(20):
            await asyncio.sleep(0)
        groups, pending = await help_.groups(ctx)
        assert pending == 0 and {g["id"]: g for g in groups}["memos"]["examples"][1] == "Add a note: call mum"
        again = Help(ToolBox({}, reg), FakeProvider([]), str(tmp_path / "help.json"))   # kept on disk
        assert (await again.groups(ctx))[1] == 0

    asyncio.run(main())


def test_a_confirmed_action_is_never_done_twice():
    T.configure("en")
    store, jobs, mail = Store(), Jobs(""), Mail()

    async def main():
        reg = Registry()
        reg.register(mail)
        reg.load(["airanis_harness.builtin.agent"])
        llm = FakeProvider([
            [{"type": "content", "text": '["Send the report to Bob", "Make sure Bob got it"]'}],
            calls("mail__mail_send", to="bob", text="Report"), [{"type": "content", "text": "Wanted to send."}],
            calls("mail__mail_send", to="bob", text="Report"), [{"type": "content", "text": "It was sent already."}],
            [{"type": "content", "text": "Sent once."}],
        ])
        loop = ChatLoop(llm, ToolBox({}, reg, jobs=jobs))
        await reg.start(lambda e: Host(config={}, store=store, jobs=jobs, loop=loop, llm=llm))
        agent, alice = reg["agent"], Context(user_id="alice", anonymous=False)
        task = await agent._route_new(SimpleNamespace(objective="Send Bob the report"), req(alice))
        await agent._running[f"alice/{task['id']}"]
        await agent._route_confirm(task["id"], SimpleNamespace(approve=True), req(alice))
        await agent._running[f"alice/{task['id']}"]
        task = await agent._route_get(task["id"], req(alice))
        assert task["status"] == "done" and mail.sent == [("bob", "Report")]
        tool_answer = [m for m in llm.seen[4]["messages"] if m["role"] == "tool"][-1]["content"]
        assert "Already done" in tool_answer and any(l["text"].startswith("Tool:") for l in task["log"])

    asyncio.run(main())


def test_tasks_have_a_category_and_a_description():
    from airanis_harness.builtin.tasks import Tasks
    T.configure("en")
    store = Store()
    tasks = Tasks()
    tasks.store = store
    alice = Context(user_id="alice", anonymous=False)

    async def main():
        await tasks.tasks_add(alice, ["Buy bread"], category="Courses", details="Whole wheat")
        await tasks.tasks_add(alice, ["Milk", "Eggs"], category="courses")            # same category, other case
        await tasks.tasks_add(alice, ["Call Bob"])
        listed = json.loads(await tasks.tasks_list(alice))
        assert listed["categories"] == ["Courses"]
        assert {t["title"]: t["category"] for t in listed["tasks"]} == {"Buy bread": "Courses", "Milk": "Courses",
                                                                         "Eggs": "Courses", "Call Bob": ""}
        assert next(t for t in listed["tasks"] if t["title"] == "Buy bread")["description"] == "Whole wheat"
        await tasks.tasks_edit(alice, "Call Bob", category="Work", details="About the report")
        only = json.loads(await tasks.tasks_list(alice, category="work"))["tasks"]
        assert only == [{"id": only[0]["id"], "title": "Call Bob", "category": "Work", "description": "About the report",
                         "done": False}]

    asyncio.run(main())


def test_messages_tools_find_people_by_name():
    from airanis_harness.builtin.messages import Messages
    T.configure("en")

    class Store:
        sent = []

        async def call(self, method, path, owner, body=None):
            if path == "/messages/contacts":
                return {"can_send": True, "contacts": [{"id": "authelia:helene", "name": "Hélène"}],
                        "groups": [{"id": "group:family", "name": "Family"}]}
            self.sent.append(body)
            return {"recipients": 1}

        async def list(self, kind, owner):
            return [{"id": "m1", "from": "authelia:helene", "fromName": "Hélène", "text": "Bread?", "at": 0, "read": False}]

        async def save(self, kind, entity_id, data, owner):
            self.saved = data

    ext = Messages()
    ext.store = Store()
    alice = Context(user_id="alice", anonymous=False)
    out = json.loads(asyncio.run(ext.messages_send(alice, ["helene"], "Late tonight")))
    assert out["sent"] and ext.store.sent == [{"to": ["authelia:helene"], "text": "Late tonight"}]
    assert "cannot find" in asyncio.run(ext.messages_send(alice, ["Bob"], "x"))
    read = json.loads(asyncio.run(ext.messages_read(alice)))
    assert read["messages"][0]["text"] == "Bread?" and ext.store.saved["read"] is True
