import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "examples")]

from airanis_harness.llm import Provider  # noqa: E402


class FakeProvider(Provider):
    """Replays scripted turns: each turn is a list of events."""
    name = "fake"

    def __init__(self, turns):
        super().__init__("http://fake", "fake-model")
        self.turns = list(turns)
        self.seen = []

    async def stream(self, messages, tools=None, **kw):
        self.seen.append({"messages": [dict(m) for m in messages], "tools": tools})
        for event in (self.turns.pop(0) if self.turns else [{"type": "content", "text": "(end)"}]):
            yield event
        yield {"type": "done", "prompt_tokens": 1, "output_tokens": 1}
