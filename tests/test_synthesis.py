import asyncio
import itertools

from conftest import FakeProvider
from airanis_harness.builtin.synthesis import Synthesis, gateway_scope, parse_facts, remembered
from airanis_harness.extensions import Host

U = "authelia:alice"
counter = itertools.count()


def run(coro):
    return asyncio.run(coro)


class Store:
    def __init__(self, projects):
        self.projects = projects

    async def list(self, kind, user):
        return list(self.projects) if kind == "project" else []

    async def users(self):
        return [{"id": U, "profile": "admin"}, {"id": "authelia:kid", "profile": "child"}]


class Memory:
    def __init__(self, data):
        self.data = data          # name -> list of items

    async def all_items(self, name, kinds=""):
        wanted = set(kinds.split(",")) if kinds else None
        return [i for i in self.data.get(name, []) if wanted is None or i.get("kind") in wanted]

    async def delete(self, name, item_id):
        self.data[name] = [i for i in self.data[name] if i["id"] != item_id]

    async def store_meta(self, name, text, kind, meta):
        self.data.setdefault(name, []).append({"id": f"s{next(counter)}", "text": text, "kind": kind, **meta})


def item(text, kind="llm", **kw):
    return {"id": f"i{next(counter)}", "text": text, "kind": kind, "timestamp": "2026-10-09", **kw}


def test_gateway_scope_matches_the_gateway():
    assert gateway_scope("authelia:alice") == "udd05decd4b"


def test_remembered_leaves_document_passages_out():
    items = [item("[Maison — État et acquis] Maison à Meylan", "explicit"),
             item("[contrat.pdf] page 1", "explicit"), item("[LM.docx] Madame", "explicit"),
             *[item(f"[Livre (2] partie {n}", "explicit") for n in range(4)],
             item("passage", "explicit", groupe="doc-1"), item("Aime la course", "llm"),
             item("ancien", "synthesis")]
    assert [i["text"] for i in remembered(items)] == ["[Maison — État et acquis] Maison à Meylan", "Aime la course"]


def test_parse_facts():
    assert parse_facts('Voici : {"facts": ["A", " B  c ", ""]} fin', 8) == ["A", "B c"]
    assert parse_facts("rien", 8) is None


def synthesis(projects, data, answers, tmp_path):
    s = Synthesis()
    llm = FakeProvider([[{"type": "content", "text": a}] for a in answers])
    s.setup(Host(config={"main": "chat", "file": str(tmp_path / "s.json")}, memory=Memory(data), llm=llm,
                 store=Store(projects)))
    return s, llm


def test_run_replaces_a_projects_facts_and_skips_unchanged(tmp_path):
    p = gateway_scope(U)
    main, home = f"{p}_chat", f"{p}_chat-project-1"
    data = {main: [item("Le Quatuor Sax répète lundi"), item("vieux fait", "synthesis", project=home)],
            home: [item("[Maison et jardin Meylan — État et acquis] Maison de 1970 à Meylan", "explicit"),
                   item("Combles isolés en 2025"), *[item(f"[plan.pdf] {n}", "explicit") for n in range(3)]],
            f"{p}_chat-project-2": [item("[Notice.pdf] x", "explicit")]}
    projects = [{"id": "1", "name": "Maison", "memory": "chat-project-1", "synthesis": True},
                {"id": "2", "name": "Docs", "memory": "chat-project-2", "synthesis": True},
                {"id": "3", "name": "Vieux", "memory": "chat-project-3", "archived": True, "synthesis": True},
                {"id": "4", "name": "Privé", "memory": "chat-project-4"}]
    s, llm = synthesis(projects, data, ['{"facts": ["L\'utilisateur vit dans une maison de 1970 à Meylan."]}'], tmp_path)
    out = run(s.run(U))
    assert out == {"projects": 2, "changed": 2, "facts": 1}
    prompt = llm.seen[0]["messages"][0]["content"]
    assert "Combles isolés" in prompt and "plan.pdf" not in prompt and "vieux fait" in prompt and "Quatuor" in prompt
    synth = [i for i in data[main] if i["kind"] == "synthesis"]
    assert [i["text"] for i in synth] == ["L'utilisateur vit dans une maison de 1970 à Meylan."]
    assert synth[0]["project"] == home and len(llm.seen) == 1          # the documents-only project asks nothing
    assert run(s.run(U)) == {"projects": 2, "changed": 0, "facts": 1} and len(llm.seen) == 1   # nothing new


def test_unreadable_answer_keeps_the_old_facts(tmp_path):
    p = gateway_scope(U)
    main, home = f"{p}_chat", f"{p}_chat-project-1"
    data = {main: [item("ancien fait", "synthesis", project=home)], home: [item("nouveau")]}
    s, _ = synthesis([{"id": "1", "name": "Maison", "memory": "chat-project-1", "synthesis": True}], data, ["je ne sais pas"], tmp_path)
    assert run(s.run(U))["changed"] == 0
    assert [i["text"] for i in data[main]] == ["ancien fait"]


def test_deleted_project_facts_go_away_and_no_remote_model(tmp_path):
    p = gateway_scope(U)
    main = f"{p}_chat"
    data = {main: [item("fait d'un projet supprimé", "synthesis", project=f"{p}_chat-project-9")]}
    s, llm = synthesis([], data, [], tmp_path)
    assert run(s.run(U))["facts"] == 0 and data[main] == []
    llm.local = False
    assert not s.available() and run(s.run(U)) == {}


def test_kept_documents_go_to_the_documents_memory():
    from airanis_harness.builtin.documents import Documents
    from airanis_harness.extensions import Context
    d = Documents()
    d.setup(Host(config={}))
    assert d._target(Context(user_id=U, memories=["udd05decd4b_chat", "udd05decd4b_documents"])) == "udd05decd4b_documents"
    assert d._target(Context(user_id=U, memories=["udd05decd4b_chat"])) == "udd05decd4b_chat"


def test_a_project_not_shared_is_never_read_and_its_facts_go_away(tmp_path):
    p = gateway_scope(U)
    main, home = f"{p}_chat", f"{p}_chat-project-1"
    data = {main: [item("fait remonté avant", "synthesis", project=home)], home: [item("secret du projet")]}
    s, llm = synthesis([{"id": "1", "name": "Maison", "memory": "chat-project-1"}], data, [], tmp_path)
    assert run(s.run(U)) == {"projects": 0, "changed": 0, "facts": 0}
    assert data[main] == [] and llm.seen == []


def test_facts_deleted_by_hand_come_back_at_the_next_run(tmp_path):
    p = gateway_scope(U)
    main, home = f"{p}_chat", f"{p}_chat-project-1"
    data = {main: [], home: [item("Maison à Meylan")]}
    s, llm = synthesis([{"id": "1", "name": "Maison", "memory": "chat-project-1", "synthesis": True}], data,
                       ['{"facts": ["A"]}', '{"facts": ["A"]}'], tmp_path)
    assert run(s.run(U))["facts"] == 1
    data[main] = []                                    # removed in the app
    assert run(s.run(U))["facts"] == 1 and len(llm.seen) == 2
