"""Anonymizer: the shared corpus (rules and names layers, without a model), the table, the stream, the provider."""
import asyncio
import json

import pytest

from conftest import FakeProvider
from airanis_harness.anonymize import (HERE, Anonymizer, Blocked, Rules, StreamRestorer, Table, corpus, load_names,
                                       parse_items, _chunks)
from airanis_harness.anonymize.eval import score
from airanis_harness.llm import AnonymizedProvider, ProviderError, to_openai


def run(coro):
    return asyncio.run(coro)


NAMES = load_names(HERE / "corpus-names.txt")


@pytest.mark.parametrize("entry", [e for e in corpus() if e["layer"] in ("rules", "names")], ids=lambda e: e["id"])
def test_corpus_without_model(entry):
    anonymizer = Anonymizer(None, names=NAMES)
    masked, table = run(anonymizer.text(entry["text"]))
    leaked, lost = score(entry, masked)
    assert not leaked and not lost, (leaked, lost, masked)
    assert table.restore(masked).casefold() == entry["text"].casefold()


def test_corpus_is_well_formed():
    rules = Rules.load()
    for e in corpus():
        assert e["layer"] in ("rules", "names", "model")
        assert all(h in e["text"] for h in e["hide"] + e["keep"]), e["id"]
    assert all(kind in rules.kinds for kind, _, _ in rules.rules)


def test_names_file():
    assert ("Capucine", "PERSON") in NAMES
    assert ("Saint-Aubin-du-Cormier", "PLACE") in NAMES
    assert ("École des Tilleuls", "ORG") in NAMES


def test_table_same_string_same_token_and_restore():
    t = Table(Rules.load().kinds)
    assert t.add("Hélène", "PERSON") == "PERSON_1"
    assert t.add("hélène", "PERSON") == "PERSON_1"
    assert t.add("Bastien", "PERSON") == "PERSON_2"
    assert t.mask("Hélène et Bastien, Bastiens non") == "PERSON_1 et PERSON_2, Bastiens non"
    assert t.restore("Bonjour [PERSON_2] et PERSON_1, pas PERSON_9.") == "Bonjour Bastien et Hélène, pas PERSON_9."
    assert t.restore_value({"to": ["PERSON_1"], "n": 3}) == {"to": ["Hélène"], "n": 3}


def test_stream_restorer_token_cut_between_chunks():
    t = Table(Rules.load().kinds)
    t.add("Hélène", "PERSON")
    r = StreamRestorer(t)
    out = "".join(r.feed(c) for c in ["Dis à PER", "SON", "_", "1 que OK", " c'est bon"]) + r.flush()
    assert out == "Dis à Hélène que OK c'est bon"


def test_parse_items():
    assert parse_items('Voici : {"items": [{"text": "Marc", "kind": "person"}, {"text": "Quimper", "kind": "place"}]}') == \
        [("Marc", "PERSON"), ("Quimper", "PLACE")]
    assert parse_items('{"items": []}') == []
    with pytest.raises(ValueError):
        parse_items("Je ne peux pas.")


def test_chunks_cut_at_spaces():
    text = ("mot " * 2000).strip()
    parts = _chunks(text, 500)
    assert all(len(p) <= 500 for p in parts) and "".join(parts) == text
    assert all(p.strip().split(" ")[0] == "mot" for p in parts)


def model_answer(items):
    return [[{"type": "content", "text": json.dumps({"items": items})}]]


def test_model_layer_masks_what_it_finds_and_ignores_inventions():
    llm = FakeProvider(model_answer([{"text": "Thibault", "kind": "person"}, {"text": "Quimper", "kind": "place"},
                                     {"text": "Nantes", "kind": "place"}])   # not in the text
                       + model_answer([]))
    a = Anonymizer(llm, names=NAMES)
    masked, table = run(a.text("Mon frère Thibault habite à Quimper avec Capucine."))
    assert masked == "Mon frère PERSON_2 habite à PLACE_1 avec PERSON_1."
    assert "Capucine" not in llm.seen[0]["messages"][0]["content"]      # the model reads the masked text
    assert table.summary() == {"PERSON": 2, "PLACE": 1}


def test_model_failure_blocks():
    llm = FakeProvider([[{"type": "content", "text": "Désolé, je ne peux pas."}]])
    with pytest.raises(Blocked):
        run(Anonymizer(llm).text("Mon frère Thibault."))


def test_model_failure_tolerated_when_not_fail_closed():
    llm = FakeProvider([[{"type": "content", "text": "n'importe quoi"}]])
    masked, _ = run(Anonymizer(llm, fail_closed=False).text("Écris à a.b@c.fr"))
    assert masked == "Écris à EMAIL_1"


def test_cache_avoids_asking_twice():
    llm = FakeProvider(model_answer([{"text": "Marc", "kind": "person"}]) + model_answer([]))
    a = Anonymizer(llm)
    run(a.text("Bonjour Marc"))
    masked, _ = run(a.text("Bonjour Marc"))
    assert masked == "Bonjour PERSON_1" and len(llm.seen) == 2


def test_remote_model_refused_as_anonymizer():
    class Remote(FakeProvider):
        local = False
    with pytest.raises(ValueError):
        Anonymizer(Remote([]))


class Recorder(FakeProvider):
    local = False


class Finder(FakeProvider):
    """A local model that reports the given words when the text it reads holds them."""

    def __init__(self, words):
        super().__init__([])
        self.words = words

    async def stream(self, messages, tools=None, **kw):
        prompt = messages[-1]["content"]
        text = prompt[prompt.rfind("<<<"):]
        items = [{"text": w, "kind": k} for w, k in self.words if w in text]
        yield {"type": "content", "text": json.dumps({"items": items})}
        yield {"type": "done"}


def test_provider_masks_out_restores_in():
    remote = Recorder([
        [{"type": "content", "text": "Je préviens PERS"}, {"type": "content", "text": "ON_1."},
         {"type": "tool_calls", "calls": [{"name": "messages__send", "arguments": {"to": "PERSON_1", "text": "Rdv chez PLACE_1"}}]}],
    ])
    local = Finder([("Quimper", "place")])
    provider = AnonymizedProvider(remote, Anonymizer(local, names=[("Hélène", "PERSON")]))
    msgs = [{"role": "system", "content": "Assistant."},
            {"role": "user", "content": "Dis à Hélène qu'on se voit à Quimper.", "images": ["AAAA"]}]

    async def collect():
        return [e async for e in provider.stream(msgs, None)]
    events = run(collect())
    sent = remote.seen[0]["messages"]
    assert "Hélène" not in json.dumps(sent, ensure_ascii=False) and "Quimper" not in json.dumps(sent, ensure_ascii=False)
    assert "images" not in sent[1] and "image" in sent[1]["content"]
    assert events[0]["type"] == "anonymized" and events[0]["summary"] == {"PERSON": 1, "PLACE": 1}
    assert "".join(e["text"] for e in events if e["type"] == "content") == "Je préviens Hélène."
    calls = next(e for e in events if e["type"] == "tool_calls")["calls"]
    assert calls[0]["arguments"] == {"to": "Hélène", "text": "Rdv chez Quimper"}


def test_provider_masks_tool_results_and_arguments_of_earlier_rounds():
    remote = Recorder([[{"type": "content", "text": "ok"}]])
    local = FakeProvider(model_answer([]) * 10)
    provider = AnonymizedProvider(remote, Anonymizer(local, names=[("Hélène", "PERSON")]))
    msgs = [{"role": "user", "content": "Écris à Hélène"},
            {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "m__s", "arguments": {"to": "Hélène"}}}]},
            {"role": "tool", "tool_name": "m__s", "content": "Envoyé à Hélène (helene@exemple.fr)"}]

    async def collect():
        return [e async for e in provider.stream(msgs, None)]
    run(collect())
    sent = json.dumps(remote.seen[0]["messages"], ensure_ascii=False)
    assert "Hélène" not in sent and "helene@exemple.fr" not in sent and "EMAIL_1" in sent


def test_provider_blocked_is_a_provider_error():
    local = FakeProvider([[{"type": "content", "text": "pas du JSON"}]])
    provider = AnonymizedProvider(Recorder([]), Anonymizer(local))

    async def collect():
        return [e async for e in provider.stream([{"role": "user", "content": "Bonjour Marc"}], None)]
    with pytest.raises(ProviderError) as err:
        run(collect())
    assert err.value.status == 403


def test_to_openai_links_tool_results():
    out = to_openai([{"role": "user", "content": "x"},
                     {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "a__b", "arguments": {"k": 1}}}]},
                     {"role": "tool", "tool_name": "a__b", "content": "r"}])
    assert out[1]["tool_calls"][0]["function"]["arguments"] == '{"k": 1}'
    assert out[2]["tool_call_id"] == out[1]["tool_calls"][0]["id"]


def test_loop_cloud_request():
    from airanis_harness.extensions import Context, Registry
    from airanis_harness.loop import ChatLoop, ChatRequest
    from airanis_harness.tools import ToolBox
    local = FakeProvider([])
    loop = ChatLoop(local, ToolBox({}, Registry()))
    req = ChatRequest(messages=[{"role": "user", "content": "Dis bonjour à Hélène"}], cloud=True)

    async def collect(ctx):
        return [e async for e in loop.run(req, ctx)]
    out = run(collect(Context(user_id="v", anonymous=False)))
    assert out[-1]["done"] and out[-1]["error"]                           # no [cloud]: refused, nothing sent

    remote = Recorder([[{"type": "content", "text": "Bonjour PERSON_1 !"}]])
    loop.cloud = AnonymizedProvider(remote, Anonymizer(Finder([]), names=[("Hélène", "PERSON")]))
    out = run(collect(Context(user_id="v", anonymous=False, profile="child")))
    assert out[-1]["error"] and not remote.seen                          # children: never
    loop.cloud_profiles.add("child")                                     # not even when the configuration says so
    out = run(collect(Context(user_id="v", anonymous=False, profile="child")))
    assert out[-1]["error"] and not remote.seen
    loop.llm.local = False                                               # a third-party main model: same refusal
    out = run(collect(Context(user_id="v", anonymous=False, profile="child")))
    assert out[-1]["error"]
    loop.llm.local = True
    out = run(collect(Context(user_id="v", anonymous=False)))
    assert out[0] == {"anonymized": {"summary": {"PERSON": 1}, "last": "Dis bonjour à PERSON_1"}}
    assert "".join(e["message"]["content"] for e in out if "message" in e) == "Bonjour Hélène !"
    assert not local.seen                                                # the local model only read for the anonymizer


# ---- A third-party API given by the app (Settings: address, model, key) ------------------------------------------

def test_remote_picks_claude_or_openai():
    from airanis_harness.llm import AnthropicProvider, OpenAIProvider, remote
    c = remote("https://api.anthropic.com/v1", "", "k1")
    assert isinstance(c, AnthropicProvider) and c.url == "https://api.anthropic.com" and c.model == "claude-opus-5-5"
    assert c.key == "k1"
    o = remote("https://api.openai.com/v1/chat/completions", "gpt-5", "k2")
    assert isinstance(o, OpenAIProvider) and o.url == "https://api.openai.com/v1" and o.key == "k2"
    for url, model in (("http://api.openai.com/v1", "gpt-5"), ("file:///etc", "x"), ("https://api.openai.com/v1", "")):
        with pytest.raises(ProviderError):
            remote(url, model, "k")


def test_to_anthropic_tool_round():
    from airanis_harness.llm import to_anthropic
    system, msgs = to_anthropic([
        {"role": "system", "content": "Be brief."},
        {"role": "system", "content": "Memory: PERSON_1 likes tea."},
        {"role": "user", "content": "Weather for PLACE_1?"},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "w__now", "arguments": {"city": "PLACE_1"}}},
                                                           {"function": {"name": "w__soon", "arguments": "{\"d\": 1}"}}]},
        {"role": "tool", "content": "12 °C"},
        {"role": "tool", "content": ""},
        {"role": "user", "content": "Thanks"},
    ])
    assert system == "Be brief.\n\nMemory: PERSON_1 likes tea."
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    uses = msgs[1]["content"]
    assert [b["type"] for b in uses] == ["tool_use", "tool_use"] and uses[1]["input"] == {"d": 1}
    results = msgs[2]["content"]
    assert [b.get("tool_use_id") for b in results[:2]] == [uses[0]["id"], uses[1]["id"]]
    assert results[1]["content"] == "(empty)" and results[2] == {"type": "text", "text": "Thanks"}


def test_anthropic_request_shape():
    from airanis_harness.llm import AnthropicProvider
    p = AnthropicProvider("", "", key="k")
    kw = p.request([{"role": "user", "content": "hi"}], [{"name": "g__t", "description": "d", "parameters": {"type": "object"}}],
                   think=True)
    assert kw["model"] == "claude-opus-5-5" and kw["output_config"] == {"effort": "high"} and kw["fallbacks"] == "default"
    assert kw["tools"][0] == {"name": "g__t", "description": "d", "input_schema": {"type": "object"}}
    assert "temperature" not in kw and "thinking" not in kw
    old = AnthropicProvider("", "claude-haiku-4-5", key="k").request([{"role": "user", "content": "hi"}])
    assert "output_config" not in old and "fallbacks" not in old


def test_anthropic_stream(monkeypatch):
    import types
    import anthropic
    from airanis_harness.llm import AnthropicProvider
    sent = {}

    class Stream:
        def __init__(self, kw):
            sent.update(kw)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def __aiter__(self):
            async def gen():
                yield types.SimpleNamespace(type="content_block_start", content_block=types.SimpleNamespace(type="thinking"))
                yield types.SimpleNamespace(type="content_block_delta", delta=types.SimpleNamespace(type="text_delta", text="Hi PERSON_1"))
            return gen()
        async def get_final_message(self):
            return types.SimpleNamespace(stop_reason="tool_use", usage=types.SimpleNamespace(
                input_tokens=10, cache_read_input_tokens=5, cache_creation_input_tokens=None, output_tokens=3),
                content=[types.SimpleNamespace(type="tool_use", name="g__t", input={"who": "PERSON_1"})])

    class Client:
        def __init__(self, api_key=None, base_url=None):
            sent["key"], sent["base"] = api_key, base_url
            self.beta = types.SimpleNamespace(messages=types.SimpleNamespace(stream=lambda **kw: Stream(kw)))
        async def close(self):
            pass
    monkeypatch.setattr(anthropic, "AsyncAnthropic", Client)

    async def go():
        return [e async for e in AnthropicProvider("https://api.anthropic.com", "", key="sk").stream([{"role": "user", "content": "hi"}])]
    out = run(go())
    assert out == [{"type": "thinking"}, {"type": "content", "text": "Hi PERSON_1"},
                   {"type": "tool_calls", "calls": [{"name": "g__t", "arguments": {"who": "PERSON_1"}}]},
                   {"type": "done", "prompt_tokens": 15, "output_tokens": 3}]
    assert sent["key"] == "sk" and sent["base"] == "https://api.anthropic.com" and sent["messages"][0]["role"] == "user"


def test_loop_cloud_api_from_the_app(monkeypatch):
    from airanis_harness import llm as llm_mod
    from airanis_harness.extensions import Context, Registry
    from airanis_harness.loop import ChatLoop, ChatRequest
    from airanis_harness.tools import ToolBox
    loop = ChatLoop(FakeProvider([]), ToolBox({}, Registry()))
    api = {"url": "https://api.anthropic.com", "model": "", "key": "sk-test"}
    req = ChatRequest(messages=[{"role": "user", "content": "Dis bonjour à Hélène"}], cloud=True, cloud_api=api)
    remote = Recorder([[{"type": "content", "text": "Bonjour PERSON_1 !"}]])
    given = []
    monkeypatch.setattr("airanis_harness.loop.llm_remote", lambda url, model, key: given.append((url, model, key)) or remote)

    async def collect(ctx):
        return [e async for e in loop.run(req, ctx)]
    out = run(collect(Context(user_id="v", anonymous=False)))
    assert out[-1]["error"] and not given                                # no anonymizer on this server: refused
    loop.anonymizer = Anonymizer(Finder([]), names=[("Hélène", "PERSON")])
    out = run(collect(Context(user_id="v", anonymous=False, profile="child")))
    assert out[-1]["error"] and not given                                # children: never
    out = run(collect(Context(user_id="v", anonymous=False)))
    assert given[-1] == ("https://api.anthropic.com", "", "sk-test")
    assert out[0]["anonymized"]["last"] == "Dis bonjour à PERSON_1"
    assert "".join(e["message"]["content"] for e in out if "message" in e) == "Bonjour Hélène !"
