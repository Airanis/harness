import asyncio

from airanis_harness import research
from airanis_harness.texts import T


def test_parse_results_of_the_web_server():
    text = ("Results for “x”:\n1. Floods in Spain\n   https://example.org/floods\n   Heavy rain hit Valencia\n"
            "2. **Bold title**\n   https://example.com/b\n   ![img](https://i)\n   extract b")
    found = research.parse_results(text)
    assert [r["url"] for r in found] == ["https://example.org/floods", "https://example.com/b"]
    assert found[0]["snippet"] == "Heavy rain hit Valencia" and found[1]["title"] == "Bold title"
    assert found[1]["snippet"] == "extract b"


def test_json_lists_and_relevance():
    assert research.json_list('Sure: {"queries": ["a b", "c"]}', "queries") == ["a b", "c"]
    assert research.json_list("[1, 2]", "sources") == [1, 2]
    assert research.json_list("no json", "x") == []
    assert not research.relevant({"url": "https://site.org/", "title": "floods", "snippet": ""}, "floods spain")
    assert research.relevant({"url": "https://site.org/a", "title": "Floods in Spain", "snippet": ""}, "floods spain")


class LLM:
    async def stream(self, messages, tools, **kw):
        prompt = messages[-1]["content"]
        if '"queries"' in prompt and "Queries already made" not in prompt and "Requêtes déjà" not in prompt:
            text = '{"queries": ["floods valencia"]}'
        elif '"queries"' in prompt:
            text = '{"queries": []}'
        elif '"sources"' in prompt:
            text = '{"sources": [0]}'
        else:
            text = "## Report [[1]](https://example.org/floods)"
        yield {"type": "content", "text": text}


class Box:
    def groups(self, ctx):
        return ["web"]

    async def call(self, name, args, ctx, allowed):
        if name.endswith("search_web"):
            return "web", "search_web", "1. Floods in Valencia\n   https://example.org/floods\n   floods valencia rain"
        return "web", "read_page", "Source: x\n\n" + "The floods in Valencia were severe. " * 20


def test_pipeline():
    T.configure("en")
    r = research.Research(LLM(), Box())
    events = asyncio.run(_collect(r.run([{"role": "user", "content": "What happened in Valencia?"}], None)))
    statuses = [e["text"] for e in events if e.get("status") == "research"]
    assert statuses[0].startswith("Planning") and statuses[-1].startswith("Writing")
    assert "".join(e["message"]["content"] for e in events if "message" in e).startswith("## Report")
    assert events[-1]["sources"] == [{"n": 1, "title": "Floods in Valencia", "url": "https://example.org/floods"}]


async def _collect(gen):
    return [e async for e in gen]


def test_turns_are_kept_after_the_stream():
    from airanis_harness.turns import Turns

    async def events():
        yield {"message": {"content": "Hel"}, "done": False}
        yield {"creation": {"id": "c1"}}
        yield {"message": {"content": "lo"}, "done": False}
        yield {"done": True}

    async def main():
        t = Turns()
        q = t.start("t1", "alice", events())
        await asyncio.sleep(0.05)              # nobody reads the stream (connection lost): the answer still ends
        return t.get("t1", "alice"), t.get("t1", "bob")
    mine, other = asyncio.run(main())
    assert mine["done"] and mine["text"] == "Hello" and mine["creations"] == [{"id": "c1"}]
    assert other is None
