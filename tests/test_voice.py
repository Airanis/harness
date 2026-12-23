import httpx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from airanis_harness import voice
from airanis_harness.extensions import Context


def app_with(cfg, monkeypatch, seen):
    real = httpx.AsyncClient

    def handler(request: httpx.Request):
        seen.append(request)
        if request.url.path.endswith("/transcriptions"):
            return httpx.Response(200, json={"text": " bonjour "})
        return httpx.Response(200, content=b"ID3audio", headers={"content-type": "audio/mpeg"})

    monkeypatch.setattr(voice.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    app = FastAPI()

    @app.middleware("http")
    async def ctx(request: Request, call_next):
        user = request.headers.get("x-user", "")
        request.state.ctx = Context(user_id=user, anonymous=not user)
        return await call_next(request)

    app.include_router(voice.router(cfg))
    return TestClient(app)


def test_voice_routes(monkeypatch):
    seen = []
    cfg = {"stt_url": "http://stt", "tts_url": "http://tts", "stt_language": "fr",
           "voices": [{"id": "ff_siwis", "label": "Siwis", "lang": "fr"}]}
    client = app_with(cfg, monkeypatch, seen)
    me = {"x-user": "alice"}
    assert client.get("/voice").status_code == 401
    offer = client.get("/voice", headers=me).json()
    assert offer == {"stt": True, "tts": True, "voices": cfg["voices"], "default_voice": "ff_siwis",
                     "speaker": False}
    r = client.post("/voice/transcribe", headers=me, files={"file": ("a.m4a", b"xxxx", "audio/mp4")})
    assert r.json() == {"text": "bonjour"} and b'name="language"' in seen[0].content
    r = client.post("/voice/speak", headers=me, json={"text": "Salut", "voice": "unknown"})
    assert r.content == b"ID3audio" and r.headers["content-type"] == "audio/mpeg"
    import json
    assert json.loads(seen[1].content)["voice"] == "ff_siwis"          # unknown voice: the default one


def test_voice_of_another_service(monkeypatch):
    """A voice with its own url is spoken there; the apps never see the url, only its group."""
    import json
    seen = []
    cfg = {"tts_url": "http://tts", "voices": [{"id": "ff_siwis", "label": "Siwis"},
                                                {"id": "teller", "label": "Teller", "group": "Mine", "url": "http://mine/"}]}
    client = app_with(cfg, monkeypatch, seen)
    me = {"x-user": "alice"}
    assert client.get("/voice", headers=me).json()["voices"][1] == {"id": "teller", "label": "Teller", "group": "Mine"}
    client.post("/voice/speak", headers=me, json={"text": "Il était une fois", "voice": "teller"})
    client.post("/voice/speak", headers=me, json={"text": "Salut", "voice": "ff_siwis"})
    assert [str(r.url) for r in seen] == ["http://mine/v1/audio/speech", "http://tts/v1/audio/speech"]
    assert json.loads(seen[0].content)["voice"] == "teller"


def test_no_server_speech(monkeypatch):
    client = app_with({}, monkeypatch, [])
    me = {"x-user": "alice"}
    assert client.get("/voice", headers=me).json()["stt"] is False
    assert client.post("/voice/speak", headers=me, json={"text": "x"}).status_code == 404


def test_wakes_then_retries(monkeypatch):
    """A sleeping speech service: one POST to wake_url, then the call goes through once it answers."""
    import httpx
    from airanis_harness import voice

    calls = {"wake": 0, "speech": 0}

    async def fake_post(self, url, **kw):
        if url.endswith("/wake"):
            calls["wake"] += 1
            return httpx.Response(200, request=httpx.Request("POST", url))
        calls["speech"] += 1
        if calls["speech"] < 3:
            raise httpx.ConnectError("down")
        return httpx.Response(200, content=b"ID3", headers={"content-type": "audio/mpeg"}, request=httpx.Request("POST", url))

    async def no_sleep(_):
        return None

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(voice.asyncio, "sleep", no_sleep)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace

    app = FastAPI()

    @app.middleware("http")
    async def ctx(request, call_next):
        request.state.ctx = SimpleNamespace(anonymous=False, user_id="u1")
        return await call_next(request)

    app.include_router(voice.router({"tts_url": "http://tts", "wake_url": "http://power/wake", "wait_seconds": 60}))
    r = TestClient(app).post("/voice/speak", json={"text": "bonjour"})
    assert r.status_code == 200 and r.content == b"ID3"
    assert calls == {"wake": 1, "speech": 3}


def test_who_speaks(monkeypatch):
    """The voice is recognised while it is transcribed, said to the model with that message, and learned from it."""
    import asyncio
    seen = []
    real = httpx.AsyncClient

    def handler(request: httpx.Request):
        seen.append(request)
        if request.url.path.endswith("/transcriptions"):
            return httpx.Response(200, json={"text": "Quel temps fait-il ?"})
        if request.url.path == "/voice/identify":
            return httpx.Response(200, json={"name": "Lina", "similarity": 0.8})
        if request.url.path == "/voice/enroll":
            return httpx.Response(200, json={"ok": True, "samples": 2})
        if request.url.path == "/voices":
            return httpx.Response(200, json={"voices": [{"name": "Lina", "samples": 2}]})
        return httpx.Response(404)

    monkeypatch.setattr(voice.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    app = FastAPI()

    @app.middleware("http")
    async def ctx(request: Request, call_next):
        request.state.ctx = Context(user_id=request.headers.get("x-user", ""), anonymous=False)
        return await call_next(request)

    app.include_router(voice.router({"stt_url": "http://stt", "speaker_url": "http://who",
                                     "speaker_user_header": "X-Base", "speaker_household": "authelia:bastien"}))
    client = TestClient(app)
    assert client.get("/voice", headers={"x-user": "lina"}).json()["speaker"] is True
    r = client.post("/voice/transcribe", headers={"x-user": "lina"}, files={"file": ("a.m4a", b"xxxx", "audio/mp4")})
    assert r.json() == {"text": "Quel temps fait-il ?", "speaker": "Lina"}
    identify = next(q for q in seen if q.url.path == "/voice/identify")
    assert identify.headers["x-base"] == "authelia:bastien"                    # the household's base, not lina's
    s = voice.SPEAKERS
    assert s.speaker_of("lina", "quel temps fait il") == "Lina"
    assert s.speaker_of("lina", "Autre chose") == "" and s.speaker_of("bastien", "Quel temps fait-il ?") == ""
    assert not s.may_change("lina", "user") and s.may_change("bastien", "admin")

    from airanis_harness.builtin.speakers import EXTENSION as ext
    child = Context(user_id="lina", profile="user", anonymous=False)
    assert "parents" in asyncio.run(ext.call("learn_voice", {"name": "Lina"}, child))
    s.heard["bastien"] = s.heard["lina"]
    admin = Context(user_id="bastien", profile="admin", anonymous=False)
    assert "Lina" in asyncio.run(ext.call("learn_voice", {"name": "Lina"}, admin))
    assert "Lina (2)" in asyncio.run(ext.call("known_voices", {}, admin))
    assert "heard nothing" in asyncio.run(ext.call("learn_voice", {"name": "Lina"}, Context(user_id="x", profile="admin")))
