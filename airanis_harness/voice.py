"""Server-side speech for the apps' voice assistant: any OpenAI-compatible STT and TTS service (faster-whisper-server,
Speaches, Kokoro-FastAPI, LocalAI…). The apps can also use the phone's own engines; this is the server choice.

Settings ([voice] in harness.toml), all optional:

    stt_url = "http://127.0.0.1:8105"      # POST <stt_url>/v1/audio/transcriptions (multipart "file")
    stt_model = "whisper-1"
    stt_language = "fr"                    # empty = detected
    stt_token_env = ""                     # environment variable holding a bearer token, if the service wants one
    tts_url = "http://127.0.0.1:7771"      # POST <tts_url>/v1/audio/speech (JSON input, voice, model)
    tts_model = "tts-1"
    tts_format = "mp3"                     # what the service returns: mp3, wav, opus…
    tts_token_env = ""
    default_voice = "ff_siwis"
    voices = [{ id = "ff_siwis", label = "Siwis", lang = "fr" }]
    # A voice may come from another OpenAI-compatible service: url (and model, token_env, format) in its entry, e.g.
    #   { id = "storyteller", label = "Storyteller", lang = "fr", url = "http://127.0.0.1:8432", group = "Mine" }
    # group: a heading the apps show the voice under (optional).
    wake_url = ""                          # POSTed once when a service cannot be reached (a machine that sleeps)
    wait_seconds = 0                       # then retry connecting for up to this long (e.g. 120 while it boots)
    speaker_url = ""                       # who speaks: a voice recognition service (see below); empty = none
    speaker_user_header = "X-Airanis-User" # header that tells that service whose base of voices to use
    speaker_household = ""                 # one base for the whole household (this account's): only admins change it

Who speaks (optional): while the server transcribes, the same audio goes to <speaker_url>/voice/identify (multipart
"audio" → {"name"}). The name found is said to the model with the message that was spoken (prompt text
voice.speaker), and the builtin "voices" group learns a voice from the last thing said (POST /voice/enroll, "name"
and "audio"), lists them (GET /voices → {"voices": [{"name", "samples"}]}) and forgets one (DELETE /voices/<name>).
The recordings are only kept in memory, for VOICE_KEEP seconds, to learn a voice from them.

Routes (signed-in callers): GET /voice (what the server offers), POST /voice/transcribe (audio file → {"text"},
and "speaker" when a voice was recognised),
POST /voice/speak ({"text", "voice", "speed"} → audio).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

logger = logging.getLogger("airanis.voice")
MAX_AUDIO = 25 * 1024 * 1024
MAX_TEXT = 4000
VOICE_KEEP = 600            # seconds a recording stays in memory (to tell who said a message, to learn a voice)
MEDIA = {"mp3": "audio/mpeg", "wav": "audio/wav", "opus": "audio/ogg", "ogg": "audio/ogg", "aac": "audio/aac",
         "flac": "audio/flac"}


class Speak(BaseModel):
    text: str
    voice: str = ""
    speed: float = 1.0
    language: str = ""          # language of the text (fr, en…), for a voice that speaks several (sent along)


def _norm(text: str) -> str:
    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", t))


@dataclass
class Heard:
    text: str               # normalised transcription
    speaker: str            # name recognised, or ""
    audio: bytes
    filename: str
    content_type: str
    at: float


class Speakers:
    """Voices of a household told apart (speaker_url): identify, learn, forget. One per harness (SPEAKERS)."""

    def __init__(self, cfg: dict):
        self.url = (cfg.get("speaker_url") or "").rstrip("/")
        self.header = cfg.get("speaker_user_header") or "X-Airanis-User"
        self.household = cfg.get("speaker_household") or ""
        self.heard: dict[str, Heard] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def base(self, user_id: str) -> str:
        return self.household or user_id

    def may_change(self, user_id: str, profile: str) -> bool:
        return profile == "admin" or (not self.household and bool(user_id))

    def _headers(self, user_id: str) -> dict:
        return {self.header: self.base(user_id)}

    async def identify(self, user_id: str, audio: bytes, filename: str, content_type: str) -> str:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=5)) as c:
                r = await c.post(f"{self.url}/voice/identify", headers=self._headers(user_id),
                                 files={"audio": (filename, audio, content_type)})
            r.raise_for_status()
            return str(r.json().get("name") or "")
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("voice recognition failed: %s", type(exc).__name__)
            return ""

    def keep(self, user_id: str, text: str, speaker: str, audio: bytes, filename: str, content_type: str) -> None:
        now = time.monotonic()
        for k in [k for k, h in self.heard.items() if now - h.at > VOICE_KEEP]:
            del self.heard[k]
        self.heard[user_id] = Heard(_norm(text), speaker, audio, filename, content_type, now)

    def last(self, user_id: str) -> Heard | None:
        h = self.heard.get(user_id)
        return h if h and time.monotonic() - h.at <= VOICE_KEEP else None

    def speaker_of(self, user_id: str, message: str) -> str:
        """Who said this message: the voice recognised in the last recording, when the message is its transcription."""
        h = self.last(user_id)
        return h.speaker if h and h.speaker and h.text and h.text in _norm(message) else ""

    async def enroll(self, user_id: str, name: str) -> int:
        h = self.last(user_id)
        if h is None:
            raise LookupError("nothing heard")
        async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=5)) as c:
            r = await c.post(f"{self.url}/voice/enroll", headers=self._headers(user_id), data={"name": name},
                             files={"audio": (h.filename, h.audio, h.content_type)})
        r.raise_for_status()
        h.speaker = name
        return int(r.json().get("samples") or 1)

    async def voices(self, user_id: str) -> list[dict]:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15, connect=5)) as c:
            r = await c.get(f"{self.url}/voices", headers=self._headers(user_id))
        r.raise_for_status()
        return [v for v in r.json().get("voices") or [] if isinstance(v, dict) and v.get("name")]

    async def forget(self, user_id: str, name: str) -> bool:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15, connect=5)) as c:
            r = await c.delete(f"{self.url}/voices/{quote(name, safe='')}",
                               headers=self._headers(user_id))
        if r.status_code == 404:
            return False
        r.raise_for_status()
        return True


SPEAKERS: Speakers | None = None     # set by router(); read by the chat loop and the builtin "voices" group


def router(cfg: dict) -> APIRouter:
    global SPEAKERS
    SPEAKERS = speakers = Speakers(cfg)
    r = APIRouter()
    stt_url = (cfg.get("stt_url") or "").rstrip("/")
    tts_url = (cfg.get("tts_url") or "").rstrip("/")
    voices = [v for v in cfg.get("voices", []) if isinstance(v, dict) and v.get("id")]
    default_voice = cfg.get("default_voice") or (voices[0]["id"] if voices else "")
    fmt = cfg.get("tts_format", "mp3")

    def auth(name: str) -> dict:
        token = os.environ.get(cfg.get(name, ""), "") if cfg.get(name) else ""
        return {"Authorization": f"Bearer {token}"} if token else {}

    wake_url = cfg.get("wake_url", "")
    wait_seconds = float(cfg.get("wait_seconds", 0) or 0)

    async def post(url: str, read_timeout: float, **kw) -> httpx.Response:
        """POST to a speech service; when it cannot be reached, wakes its machine and retries for wait_seconds."""
        deadline, woke = time.monotonic() + wait_seconds, False
        async with httpx.AsyncClient(timeout=httpx.Timeout(read_timeout, connect=10)) as client:
            while True:
                try:
                    res = await client.post(url, **kw)
                    if res.status_code in (502, 503, 504) and time.monotonic() < deadline:
                        raise httpx.ConnectError("starting")
                    res.raise_for_status()
                    return res
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    if time.monotonic() >= deadline:
                        raise
                    if wake_url and not woke:
                        woke = True
                        try:
                            await client.post(wake_url, timeout=5)
                        except httpx.HTTPError:
                            pass
                    await asyncio.sleep(3)

    def caller(request: Request) -> None:
        ctx = getattr(request.state, "ctx", None)
        if ctx is None or ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")

    @r.get("/voice")
    async def offer(request: Request):
        caller(request)
        shown = [{k: v[k] for k in ("id", "label", "lang", "group") if v.get(k)} for v in voices]   # never the urls
        return {"stt": bool(stt_url), "tts": bool(tts_url or voices), "voices": shown, "default_voice": default_voice,
                "speaker": speakers.enabled}

    @r.post("/voice/transcribe")
    async def transcribe(request: Request, file: UploadFile, language: str = ""):
        caller(request)
        if not stt_url:
            raise HTTPException(404, "no speech recognition on this server")
        audio = await file.read(MAX_AUDIO + 1)
        if not audio or len(audio) > MAX_AUDIO:
            raise HTTPException(413, "audio missing or too long")
        data = {"model": cfg.get("stt_model", "whisper-1")}
        if language or cfg.get("stt_language"):
            data["language"] = language or cfg["stt_language"]
        name, kind = file.filename or "audio.m4a", file.content_type or "application/octet-stream"
        user = request.state.ctx.user_id
        who = asyncio.create_task(speakers.identify(user, audio, name, kind)) if speakers.enabled else None
        try:
            res = await post(f"{stt_url}/v1/audio/transcriptions", 120, headers=auth("stt_token_env"), data=data,
                             files={"file": (name, audio, kind)})
        except httpx.HTTPError as exc:
            if who:
                who.cancel()
            logger.warning("speech recognition failed: %s", type(exc).__name__)
            raise HTTPException(502, "speech recognition unavailable") from exc
        try:
            text = res.json().get("text", "")
        except ValueError:
            text = res.text
        text = str(text).strip()
        if who is None:
            return {"text": text}
        speaker = await who
        speakers.keep(user, text, speaker, audio, name, kind)
        return {"text": text, "speaker": speaker}

    @r.post("/voice/speak")
    async def speak(body: Speak, request: Request):
        caller(request)
        text = body.text.strip()[:MAX_TEXT]
        if not text:
            raise HTTPException(400, "no text")
        voice = body.voice if any(v["id"] == body.voice for v in voices) or not voices else default_voice
        voice = voice or default_voice
        entry = next((v for v in voices if v["id"] == voice), {})
        url = (entry.get("url") or tts_url).rstrip("/")
        if not url:
            raise HTTPException(404, "no speech synthesis on this server")
        payload = {"model": entry.get("model") or cfg.get("tts_model", "tts-1"), "input": text, "voice": voice,
                   "response_format": entry.get("format") or fmt, "speed": max(0.5, min(2.0, body.speed))}
        if body.language:
            payload["language"] = body.language[:10]   # not in OpenAI's API: services that ignore it lose nothing
        headers = ({"Authorization": f"Bearer {os.environ.get(entry['token_env'], '')}"} if entry.get("token_env")
                   else {} if entry.get("url") else auth("tts_token_env"))
        try:
            res = await post(f"{url}/v1/audio/speech", 600 if entry.get("url") else 180, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            logger.warning("speech synthesis failed: %s", type(exc).__name__)
            raise HTTPException(502, "speech synthesis unavailable") from exc
        media = res.headers.get("content-type", "").split(";")[0] or MEDIA.get(payload["response_format"], "application/octet-stream")
        return Response(res.content, media_type=media)

    return r
