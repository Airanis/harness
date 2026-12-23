"""Who speaks: the household's voices, recognised when the server transcribes the voice assistant (voice.py,
[voice] speaker_url). The tools learn a voice from what was just said to the server ("remember my voice, I am
Lina"): each sentence adds a clip, three or four make it reliable. With [voice] speaker_household, the whole
household shares one base and only admins change it; otherwise each account has its own.

Needs the server voice: a message typed, or heard by the phone's own recognition, has no recording to learn from.
"""
from __future__ import annotations

from typing import Annotated

import httpx

from .. import voice as voice_mod
from ..extensions import Context, Extension, tool
from ..texts import T


class SpeakerVoices(Extension):
    group = "speakers"
    category = "general"
    label = "Who speaks"
    description = "Recognise who speaks to the voice assistant: learn a voice of the household, list them, forget one."
    hint = ("Who speaks: learn_voice takes what the person has just said to the server voice; one sentence adds one "
            "clip, three or four sentences make the voice reliable. Say what the tool answered, nothing more.")
    profiles = frozenset({"user"})

    @staticmethod
    def _speakers():
        s = voice_mod.SPEAKERS
        return s if s is not None and s.enabled else None

    def _may_change(self, ctx: Context) -> str:
        s = self._speakers()
        if s is None:
            return T("speakers.off")
        if not s.may_change(ctx.user_id, ctx.profile):
            return T("speakers.admin_only")
        return ""

    @tool
    async def learn_voice(self, ctx: Context, name: Annotated[str, "The person's first name"]) -> str:
        """Learns the voice of a person from what was just said to the server voice (one more clip each time)."""
        refused = self._may_change(ctx)
        if refused:
            return refused
        name = " ".join(name.split())[:40]
        if not name:
            return T("speakers.who")
        try:
            samples = await self._speakers().enroll(ctx.user_id, name)
        except LookupError:
            return T("speakers.nothing_heard")
        except httpx.HTTPStatusError as exc:
            return T("speakers.refused", detail=_detail(exc))
        except httpx.HTTPError:
            return T("speakers.unavailable")
        return T("speakers.learned", name=name, samples=samples)

    @tool(readonly=True)
    async def known_voices(self, ctx: Context) -> str:
        """The voices the assistant recognises."""
        s = self._speakers()
        if s is None:
            return T("speakers.off")
        try:
            voices = await s.voices(ctx.user_id)
        except httpx.HTTPError:
            return T("speakers.unavailable")
        if not voices:
            return T("speakers.none")
        return T("speakers.list", names=", ".join(f"{v['name']} ({v.get('samples', 1)})" for v in voices))

    @tool
    async def forget_voice(self, ctx: Context, name: Annotated[str, "The person's first name"]) -> str:
        """Forgets a person's voice."""
        refused = self._may_change(ctx)
        if refused:
            return refused
        try:
            found = await self._speakers().forget(ctx.user_id, name.strip())
        except httpx.HTTPError:
            return T("speakers.unavailable")
        return T("speakers.forgotten" if found else "speakers.unknown", name=name.strip())


def _detail(exc: httpx.HTTPStatusError) -> str:
    try:
        return str(exc.response.json().get("detail") or exc.response.status_code)[:200]
    except ValueError:
        return str(exc.response.status_code)


EXTENSION = SpeakerVoices()
