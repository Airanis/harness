import asyncio

from airanis_harness import routing


class Box:
    def describe(self, group):
        return group, {"weather": "weather forecast", "tasks": "todo list"}.get(group, "")

    async def tools(self, group):
        return []


class Help:
    cache = {}

    def given(self, group):
        return {"weather": ["rain tomorrow", "temperature today"], "tasks": ["add to my list"]}.get(group, [])

    def key(self, *a):
        return ""


WORDS = ["rain", "temperature", "weather", "list", "todo", "add", "joke", "poem"]


def fake_embed(texts):
    return [[float(w in t.lower()) for w in WORDS] + [0.01] for t in texts]


def make(**settings):
    r = routing.Router(Box(), Help(), {"enabled": True, "threshold": 0.5, "margin": 0.03, **settings})
    async def embed(texts):
        return fake_embed(texts)
    r.embed = embed
    return r


def test_routes_by_meaning(monkeypatch):
    monkeypatch.setattr(routing.T, "get", lambda key, **_: "tell me a joke\nwrite a poem" if key == "routing.none" else None)
    r = make()
    ask = lambda text, prev=None: asyncio.run(r.route(([{"role": "user", "content": prev}] if prev else [])
                                                      + [{"role": "user", "content": text}], ["weather", "tasks"]))
    assert ask("Will it rain tomorrow, what temperature?") == ["weather"]
    assert ask("Tell me a joke") == []
    assert ask("and saturday?", "Will it rain, what temperature?") == ["weather"]      # short follow-up
    assert make(exclude=["weather"]).enabled
    r2 = make(exclude=["weather"])
    assert asyncio.run(r2.route([{"role": "user", "content": "rain temperature"}], ["weather"])) == []


def test_nearest_goes_under_the_threshold_but_not_under_plain_talk(monkeypatch):
    monkeypatch.setattr(routing.T, "get", lambda key, **_: "tell me a joke\nwrite a poem" if key == "routing.none" else None)
    r = make(threshold=0.99)
    near = lambda text: asyncio.run(r.nearest([{"role": "user", "content": text}], ["weather", "tasks"]))
    assert asyncio.run(r.route([{"role": "user", "content": "rain?"}], ["weather", "tasks"])) == []
    assert near("rain?") == "weather" and near("Tell me a joke") == ""


def test_off_or_failing_is_silent():
    r = routing.Router(Box(), Help(), {"enabled": False})
    assert asyncio.run(r.route([{"role": "user", "content": "rain"}], ["weather"])) == []
    r = make()
    async def broken(texts):
        raise OSError("down")
    r.embed = broken
    assert asyncio.run(r.route([{"role": "user", "content": "rain"}], ["weather"])) == []
