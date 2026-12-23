import asyncio

import pytest

from airanis_harness.extensions import Context, Extension, Host, Registry


def run(coro):
    return asyncio.run(coro)


def test_example_clock_loads_and_answers():
    reg = Registry()
    assert reg.load(["clock_extension"]) == ["clock"]
    run(reg.start(lambda ext: Host(config={"timezone": "Europe/Paris"})))
    clock = reg["clock"]
    assert [t["name"] for t in clock.tools] == ["now", "whoami"]
    assert "Europe/Paris" in run(reg.call("clock", "now", {}, Context(anonymous=True)))
    assert "Unknown time zone" in run(reg.call("clock", "now", {"timezone": "Mars/Base"}, Context()))
    assert run(reg.call("clock", "whoami", {}, Context(user_id="alice", anonymous=False))) == "alice"
    assert reg.autoload("What time is it in Tokyo?", Context()) == ["clock"]


def test_permissions_and_plain_construction():
    async def call(tool, args, ctx):
        return f"{tool}:{args.get('x')}"
    reg = Registry()
    reg.register(Extension(group="family", label="Family", tools=[{"name": "t"}], call=call,
                           refusal="Family only."))
    adult = Context(user_id="a", anonymous=False)
    assert run(reg.call("family", "t", {"x": 1}, adult)) == "t:1"
    assert run(reg.call("family", "t", {}, Context(anonymous=True))) == "Family only."
    assert run(reg.call("family", "t", {}, Context(user_id="k", anonymous=False, profile="child"))) == "Family only."
    with pytest.raises(ValueError):
        reg.register(Extension(group="family", tools=[], call=call))
    with pytest.raises(TypeError):
        Extension(group="x", colour="blue")


def test_autoload_can_be_limited_to_some_profiles():
    async def call(tool, args, ctx):
        return ""
    import re
    reg = Registry()
    reg.register(Extension(group="games", tools=[], call=call, profiles={"user", "child"},
                           request_re=re.compile("game"), autoload_profiles={"child"}))
    assert reg.autoload("a game", Context(anonymous=False, profile="child")) == ["games"]
    assert reg.autoload("a game", Context(anonymous=False)) == []
