import asyncio

from conftest import FakeProvider

from airanis_harness.extensions import Context, Registry
from airanis_harness.loop import ChatLoop, ChatRequest
from airanis_harness.tools import ToolBox


def events(loop, req, ctx):
    async def collect():
        return [e async for e in loop.run(req, ctx)]
    return asyncio.run(collect())


def make(turns, max_rounds=8):
    reg = Registry()
    reg.load(["clock_extension"])
    llm = FakeProvider(turns)
    return ChatLoop(llm, ToolBox({}, reg), system_prompt="Be brief.", max_rounds=max_rounds), llm


def test_tool_round_then_answer():
    loop, llm = make([
        [{"type": "tool_calls", "calls": [{"name": "clock__now", "arguments": {"timezone": "UTC"}}]}],
        [{"type": "content", "text": "It is "}, {"type": "content", "text": "noon."}],
    ])
    out = events(loop, ChatRequest(messages=[{"role": "user", "content": "hello"}], tools=["clock"]), Context())
    assert {"status": "tool", "text": "clock.now"} in out
    call = next(e["tool_call"] for e in out if "tool_call" in e)        # shown under the answer by the apps
    assert (call["group"], call["tool"], call["ok"], call["arguments"]) == ("clock", "now", True, '{"timezone": "UTC"}')
    assert "".join(e["message"]["content"] for e in out if "message" in e) == "It is noon."
    assert out[-1] == {"done": True, "tools_used": ["clock"], "usage": {"prompt": 2, "output": 2},
                       "context": {"tokens": 1, "size": 0, "compress_at": 0, "compressed": 0}}
    first, second = llm.seen
    assert first["messages"][0]["role"] == "system" and "Be brief." in first["messages"][0]["content"]
    assert [t["name"] for t in first["tools"]] == ["clock__now", "clock__whoami"]
    assert second["messages"][-1]["role"] == "tool" and "UTC" in second["messages"][-1]["content"]


def test_group_not_enabled_is_refused_and_autoload_works():
    loop, llm = make([[{"type": "tool_calls", "calls": [{"name": "secret__x", "arguments": {}}]}],
                      [{"type": "content", "text": "ok"}]])
    out = events(loop, ChatRequest(messages=[{"role": "user", "content": "what time is it?"}]), Context())
    assert [t["name"] for t in llm.seen[0]["tools"]] == ["clock__now", "clock__whoami"]   # activated by the words
    assert "Unknown tool" in llm.seen[1]["messages"][-1]["content"]
    assert next(e["tool_call"] for e in out if "tool_call" in e)["ok"] is False            # shown as failed


def test_only_tools_adds_no_group():
    loop, llm = make([[{"type": "content", "text": "ok"}]])
    events(loop, ChatRequest(messages=[{"role": "user", "content": "what time is it?"}], only_tools=True, routing=False), Context())
    assert not llm.seen[0]["tools"]                     # a mini-app's chat: its groups (none here), not the clock


def test_rounds_are_bounded():
    call = [{"type": "tool_calls", "calls": [{"name": "clock__now", "arguments": {}}]}]
    loop, _ = make([call] * 5, max_rounds=3)
    out = events(loop, ChatRequest(messages=[{"role": "user", "content": "x"}], tools=["clock"]), Context())
    assert any("too many tool calls" in e.get("message", {}).get("content", "") for e in out)


def test_usage_is_logged_without_content(tmp_path):
    from airanis_harness.usage import Usage
    loop, _ = make([[{"type": "content", "text": "secret answer"}]])
    loop.usage = Usage(str(tmp_path / "usage.db"))
    events(loop, ChatRequest(messages=[{"role": "user", "content": "secret question"}]), Context(user_id="alice", anonymous=False))
    events(loop, ChatRequest(messages=[{"role": "user", "content": "x"}]), Context(user_id="bob", provenance="scheduler", anonymous=False))
    mine = loop.usage.summary("alice")
    assert mine["total"]["answers"] == 1 and mine["total"]["output_tokens"] == 1 and mine["daily"]
    assert mine["models"][0]["name"] == "fake-model" and "users" not in mine
    assert {p["name"] for p in loop.usage.summary(None)["provenances"]} == {"chat", "scheduler"}
    assert b"secret" not in (tmp_path / "usage.db").read_bytes()


def test_usage_counts_tools_miniapps_and_first_word(tmp_path):
    from airanis_harness.usage import Usage
    loop, _ = make([
        [{"type": "tool_calls", "calls": [{"name": "clock__now", "arguments": {}}]}],
        [{"type": "content", "text": "noon"}],
        [{"type": "content", "text": "ok"}],
    ])
    loop.usage = loop.toolbox.usage = Usage(str(tmp_path / "usage.db"))
    ctx = Context(user_id="alice", anonymous=False, project="p1")
    events(loop, ChatRequest(messages=[{"role": "user", "content": "time?"}], tools=["clock"]), ctx)
    events(loop, ChatRequest(messages=[{"role": "user", "content": "x"}]), Context(user_id="alice", anonymous=False,
                                                                                  provenance="miniapp:garden"))
    s = loop.usage.summary("alice", groups=["clock", "notes"])
    assert s["total"]["tool_calls"] == 1 and s["total"]["avg_ttft_ms"] is not None
    assert (s["tool_stats"][0]["group"], s["tool_stats"][0]["tool"], s["tool_stats"][0]["failed"]) == ("clock", "now", 0)
    assert s["unused_groups"] == ["notes"]
    assert {p["name"] for p in s["projects"]} == {"p1", ""}
    assert s["miniapps"][0]["name"] == "garden" and s["miniapps"][0]["answers"] == 1
    assert "users" in loop.usage.summary(None) and loop.usage.summary(None)["users"][0]["last"] > 0


def test_shared_memories_are_searched_and_written():
    class Mem:
        def __init__(self):
            self.searched, self.stored = [], []

        async def search(self, names, query, n=None):
            self.searched.append(list(names))
            return ["the dog is called Rex"]

        async def store(self, name, text):
            self.stored.append((name, text))
    from airanis_harness.memory import MemoryTools
    mem = Mem()
    loop, llm = make([[{"type": "content", "text": "ok"}]])
    loop.memory = mem
    ctx = Context(user_id="alice", memories=["u1_notes"], shared=["g1_notes"])
    events(loop, ChatRequest(messages=[{"role": "user", "content": "dog?"}]), ctx)
    assert mem.searched == [["u1_notes", "g1_notes"]] and "Rex" in str(llm.seen[0]["messages"])
    tools = MemoryTools(mem)
    asyncio.run(tools.remember(ctx, "we eat at 7", shared=True))
    asyncio.run(tools.remember(ctx, "I like tea"))
    assert mem.stored == [("g1_notes", "we eat at 7"), ("u1_notes", "I like tea")]
    assert "No shared" in asyncio.run(tools.remember(Context(memories=["u1_notes"]), "x", shared=True))


def test_name_and_location_told_to_the_model():
    from airanis_harness.loop import location_text
    from airanis_harness.texts import T
    T.configure("en")
    assert "Lyon (45.76000, 4.84000)" in location_text({"lat": 45.76, "lon": 4.84, "label": "Lyon", "accuracy": 12, "source": "phone"})
    assert "12 m" in location_text({"lat": 45.76, "lon": 4.84, "accuracy": 12})
    assert "usual place" in location_text({"label": "Lyon", "source": "default"})
    assert location_text({}) == "" and location_text({"lat": "x"}) == "" and location_text({"lat": 300, "lon": 0}) == ""


def test_places_never_hold_the_answer_up():
    import asyncio
    from airanis_harness.loop import Places
    p = Places("http://127.0.0.1:9", timeout=0.5)
    assert asyncio.run(p.name(45.0, 4.0)) == ""


REFUSAL = "The tool could not take the voice: it needs a clip of 8 to 12 seconds, give me the exact start and end."


def test_copied_answer_is_held_back_and_asked_again():
    loop, llm = make([
        [{"type": "content", "text": REFUSAL[:30]}, {"type": "content", "text": REFUSAL[30:]}],
        [{"type": "tool_calls", "calls": [{"name": "clock__now", "arguments": {}}]}],
        [{"type": "content", "text": "Done."}],
    ])
    history = [{"role": "user", "content": "add the voice"}, {"role": "assistant", "content": REFUSAL},
               {"role": "user", "content": "add the voice from this sound"}]
    out = events(loop, ChatRequest(messages=history, tools=["clock"]), Context())
    assert "".join(e["message"]["content"] for e in out if "message" in e) == "Done."   # the copy never shows
    assert "copied" in llm.seen[1]["messages"][-1]["content"]
    assert {"status": "tool", "text": "clock.now"} in out


def test_answer_starting_like_an_earlier_one_still_shows():
    loop, _ = make([[{"type": "content", "text": REFUSAL[:30]}, {"type": "content", "text": " but here is another way."}]])
    history = [{"role": "assistant", "content": REFUSAL}, {"role": "user", "content": "and now?"}]
    out = events(loop, ChatRequest(messages=history, tools=["clock"]), Context())
    assert "".join(e["message"]["content"] for e in out if "message" in e) == REFUSAL[:30] + " but here is another way."


def test_copied_twice_is_shown_the_second_time():
    loop, _ = make([[{"type": "content", "text": REFUSAL}], [{"type": "content", "text": REFUSAL}]])
    history = [{"role": "assistant", "content": REFUSAL}, {"role": "user", "content": "again"}]
    out = events(loop, ChatRequest(messages=history, tools=["clock"]), Context())
    assert "".join(e["message"]["content"] for e in out if "message" in e) == REFUSAL


def test_same_words_after_a_tool_ran_are_not_asked_again():
    loop, llm = make([
        [{"type": "tool_calls", "calls": [{"name": "clock__now", "arguments": {}}]}],
        [{"type": "content", "text": REFUSAL}],
    ])
    history = [{"role": "assistant", "content": REFUSAL}, {"role": "user", "content": "again"}]
    out = events(loop, ChatRequest(messages=history, tools=["clock"]), Context())
    assert "".join(e["message"]["content"] for e in out if "message" in e) == REFUSAL
    assert len(llm.seen) == 2                                  # no third call: the tool ran once


CLAIM = "I have started the training of your lamp."


def said(turns, **req):
    loop, _ = make(turns)
    out = events(loop, ChatRequest(messages=[{"role": "user", "content": "train it"}], **req), Context())
    return "".join(e["message"]["content"] for e in out if "message" in e)


def test_work_announced_without_a_tool_is_denied():
    claim, ran = [{"type": "content", "text": CLAIM}], [{"type": "tool_calls", "calls": [{"name": "clock__now", "arguments": {"timezone": "UTC"}}]}]
    # Asked again, once: it calls the tool, or the person is told.
    loop, llm = make([claim, ran, [{"type": "content", "text": "Done."}]])
    out = events(loop, ChatRequest(messages=[{"role": "user", "content": "go"}], tools=["clock"]), Context())
    assert "".join(e["message"]["content"] for e in out if "message" in e) == CLAIM + "\n\nDone." and {"status": "tool", "text": "clock.now"} in out
    assert "called no tool" in llm.seen[1]["messages"][-1]["content"] and llm.seen[1]["messages"][-2]["content"] == CLAIM
    assert "nothing was started" in said([claim, claim], tools=["clock"])
    assert "nothing was started" in said([claim, [{"type": "content", "text": "It is on its way."}]], tools=["clock"])
    assert said([[{"type": "content", "text": CLAIM}]]) == CLAIM                       # no tool offered: a plain chat
    assert said([ran, [{"type": "content", "text": CLAIM}]], tools=["clock"]) == CLAIM
    failed = [{"type": "tool_calls", "calls": [{"name": "video__make", "arguments": {}}]}]
    assert "nothing was started" in said([failed, [{"type": "content", "text": CLAIM}]], tools=["clock"])



def test_work_asked_for_sure_and_no_tool_called(monkeypatch):
    """Whatever the words of the answer: a message that matches groups.<g>.request expects a tool, asked for once more."""
    from airanis_harness import loop as module
    monkeypatch.setattr(module, "mcp_requested", lambda servers, text: ["clock"] if "#clock" in text else [])
    ran = [{"type": "tool_calls", "calls": [{"name": "clock__now", "arguments": {"timezone": "UTC"}}]}]
    words = lambda t: [{"type": "content", "text": t}]

    def go(turns, text="#clock now"):
        loop, llm = make(turns)
        out = events(loop, ChatRequest(messages=[{"role": "user", "content": text}], tools=["clock"]), Context())
        return "".join(e["message"]["content"] for e in out if "message" in e), len(llm.seen)
    assert go([words("A lovely clock."), ran, words("Done.")]) == ("A lovely clock.\n\nDone.", 3)
    assert go([words("A lovely clock."), words("There.")]) == ("A lovely clock.\n\nThere.", 2)       # once only, no warning
    assert "nothing was started" in go([words("A lovely clock."), words(CLAIM)])[0]
    assert go([words("Which town?")]) == ("Which town?", 1)                                         # a question: the person answers
    assert go([words("A lovely clock.")], "hello") == ("A lovely clock.", 1)


class Near:
    """A routing that finds nothing, then names the closest group."""
    def __init__(self, group):
        self.group, self.asked = group, []

    async def route(self, messages, candidates):
        return []

    async def nearest(self, messages, candidates):
        self.asked.append(candidates)
        return self.group if self.group in candidates else ""


def test_work_announced_without_the_right_tool_gets_the_closest_one():
    claim, ran = [{"type": "content", "text": CLAIM}], [{"type": "tool_calls", "calls": [{"name": "clock__now", "arguments": {"timezone": "UTC"}}]}]

    def go(turns, near, **req):
        loop, llm = make(turns)
        loop.router = Near(near)
        out = events(loop, ChatRequest(messages=[{"role": "user", "content": "go"}], **req), Context())
        return "".join(e["message"]["content"] for e in out if "message" in e), llm, out, loop.router
    text, llm, out, _ = go([claim, ran, [{"type": "content", "text": "Done."}]], "clock")
    assert not llm.seen[0]["tools"] and "clock__now" in str(llm.seen[1]["tools"])
    assert text == CLAIM + "\n\nDone." and {"status": "tool", "text": "clock.now"} in out and out[-1]["tools_used"] == ["clock"]
    assert "nothing was started" in go([claim, claim], "clock")[0]
    text, llm, _, _ = go([claim], "")                                    # no tool near: a plain chat
    assert text == CLAIM and len(llm.seen) == 1
    text, llm, _, _ = go([claim], "forbidden")                           # a group this person may not use
    assert text == CLAIM and len(llm.seen) == 1
    text, llm, _, near = go([claim], "clock", routing=False)             # routing turned off by the client
    assert text == CLAIM and len(llm.seen) == 1 and near.asked == []
    assert go([[{"type": "content", "text": "Hello."}]], "clock")[3].asked == []


def test_what_counts_as_announcing_work():
    import re
    from airanis_harness.loop import claims_work
    from airanis_harness.texts import SHIPPED, T
    import tomllib
    assert claims_work(CLAIM) and claims_work("The **video** is now in progress.") and claims_work("Your image is ready!")
    for no in ("Shall I say I have started the training?", "I can start the training.", "`I have started the training`",
               "I have not started the training.", CLAIM + " word" * 400):
        assert not claims_work(no), no
    french = tomllib.loads((SHIPPED / "fr.toml").read_text(encoding="utf-8"))["loop"]["claims"]
    before, T.texts["loop.claims"] = T.texts["loop.claims"], french
    try:
        for yes in ("C'est noté, j'ai lancé l'apprentissage de la lampe (nommé `lampe_512`).", "J’ai bien lancé la génération.",
                    "La vidéo est en cours, environ 5 min.", "Je viens de lancer la recherche.", "L'apprentissage a été lancé.",
                    "Ton image est prête !", "Voilà ! L'image a été générée avec succès.", "Image générée avec le LoRA lampe."):
            assert claims_work(yes), yes
        for no in ("Je n'ai pas lancé l'apprentissage.", "Veux-tu que je lance la vidéo ?", "Je peux lancer la vidéo.",
                   "L'apprentissage n'est pas lancé.", "J'ai lancé la balle au chien.", "La vidéo est jolie.",
                   "Dès que l'image est générée, je te préviens.", "L'image n'a pas été générée.", "La photo a été prise en 1950."):
            assert not claims_work(no), no
    finally:
        T.texts["loop.claims"] = before


def test_live_pictures_stay_with_the_servers_own_model():
    """The camera or the screen shown while talking: the last pictures only, seen by the local model, given to no tool."""
    loop, llm = make([[{"type": "content", "text": "A red screw."}]] * 3)
    ctx = Context(user_id="v", anonymous=False)

    def ask(**kw):
        return ChatRequest(messages=[{"role": "user", "content": "And this one?"}], images=[f"p{i}" for i in range(9)], **kw)
    out = events(loop, ask(live="camera"), ctx)
    assert "".join(e["message"]["content"] for e in out if "message" in e) == "A red screw."
    sent = llm.seen[0]["messages"]
    assert sent[-1]["images"] == ["p3", "p4", "p5", "p6", "p7", "p8"]
    assert "camera" in sent[0]["content"] and "The 6 pictures" in sent[0]["content"]
    events(loop, ask(live="screen"), ctx)
    assert "sharing their screen" in llm.seen[1]["messages"][0]["content"]
    assert events(loop, ask(live="camera", cloud=True), ctx)[-1]["error"]          # a picture cannot be anonymized
    llm.local = False
    assert "cannot be anonymized" in events(loop, ask(live="camera"), ctx)[-1]["error"]
    assert len(llm.seen) == 2
