import asyncio

from airanis_harness import compress


class LLM:
    calls = 0

    async def stream(self, messages, tools, **kw):
        LLM.calls += 1
        yield {"type": "content", "text": "- they talked about bread"}


def convo(n, size=400):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i} " + "x" * size} for i in range(n)]


def test_short_conversations_are_untouched():
    c = compress.Compressor(LLM(), 9000, 8)
    msgs = convo(6)
    assert asyncio.run(c.apply(msgs)) == msgs


def test_long_conversation_is_summarised_once_per_step():
    LLM.calls = 0
    c = compress.Compressor(LLM(), 2000, 8)
    msgs = [{"role": "system", "content": "be nice"}] + convo(30)
    out = asyncio.run(c.apply(msgs))
    assert out[0]["content"] == "be nice"
    assert "bread" in out[1]["content"] and out[1]["role"] == "system"
    assert out[2:] == msgs[1 + 20:]                     # 20 summarised (steps of 10), the 10 latest kept
    assert LLM.calls == 1
    more = msgs + convo(2)                              # two more messages: same cut, summary reused
    assert not c.needs_work(more[1:])
    asyncio.run(c.apply(more))
    assert LLM.calls == 1
