from airanis_harness import widgets
from airanis_mcp import McpService


def test_widget_taken_out_of_the_model_text():
    answer = "Here.\n" + McpService.widget("chart", {"kind": "bar", "labels": ["a"], "series": [{"name": "x", "values": [1]}]},
                                           "Runs", "1 run")
    text, shown = widgets.extract(answer)
    assert "AIRANIS_WIDGET" not in text and "1 run" in text and "Runs" in text
    assert shown[0]["type"] == "chart" and shown[0]["data"]["labels"] == ["a"] and shown[0]["id"]


def test_chart_views_reach_the_app():
    data = {"kind": "line", "labels": ["Jan"], "series": [{"name": "x", "values": [1]}], "view": "Month",
            "views": [{"label": "Month", "labels": ["Jan"], "series": [{"name": "x", "values": [1]}]},
                      {"label": "Day", "labels": ["1", "2"], "series": [{"name": "x", "values": [1, 2]}]}]}
    _, shown = widgets.extract(McpService.widget("chart", data, "Runs", ""))
    assert shown[0]["data"] == data and '"views"' in widgets.SCHEMAS["chart"]


def test_malformed_widget_dropped():
    text, shown = widgets.extract('a [AIRANIS_WIDGET]{"type": "Bad Type", "data": {}} b [AIRANIS_WIDGET]{nope')
    assert shown == [] and "AIRANIS_WIDGET" not in text.replace("[AIRANIS_WIDGET]{nope", "")


def test_no_widget_untouched():
    assert widgets.extract("plain") == ("plain", [])


def test_interpret_translates_with_the_model():
    import asyncio
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from airanis_harness import interpret

    class Llm:
        async def stream(self, messages, tools=None, **kw):
            assert "anglais" in messages[1]["content"] or "English" in messages[1]["content"]
            yield {"type": "content", "text": "« Hello there »"}

    class Ctx:
        anonymous, user_id = False, "alice"

    app = FastAPI()

    @app.middleware("http")
    async def who(request, call_next):
        request.state.ctx = Ctx()
        return await call_next(request)
    app.include_router(interpret.router(Llm()))
    r = TestClient(app).post("/interpret", json={"text": "Bonjour", "source": "fr", "target": "en",
                                                 "source_name": "French", "target_name": "English"})
    assert r.json() == {"translation": "Hello there"}


def test_help_examples_come_from_routing_sentences(monkeypatch):
    from airanis_harness import help as help_mod

    class Box:
        mcp, extensions = {}, type("E", (), {"items": {}})()
    texts = {"groups.music.routing": "Lance un métronome\nAffiche cette tablature\n"}
    monkeypatch.setattr(help_mod.T, "get", lambda key, default=None: texts.get(key, default))
    assert help_mod.Help(Box(), None, path="").given("music") == ["Lance un métronome", "Affiche cette tablature"]


def test_model_json_becomes_the_asked_widget():
    w = widgets.from_answer("list", 'Voici :\n```json\n{"items": [{"title": "A"}]}\n```', "News")
    assert w["type"] == "list" and w["data"]["items"][0]["title"] == "A" and w["title"] == "News"
    assert widgets.from_answer("chart", '{"type": "chart", "data": {"labels": []}}')["data"] == {"labels": []}
    assert widgets.from_answer("list", "no json here") is None
