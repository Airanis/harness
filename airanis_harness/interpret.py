"""Interpreter: one turn of a spoken conversation between two languages, translated as an interpreter would say it.

    POST /interpret {"text", "source", "target", "source_name", "target_name", "context": [str]}
         → {"translation"}

The apps hear and speak (the phone's voice by default, the server's [voice] if chosen); the harness only translates,
with the model of the installation and the prompt of texts/<lang>.toml (interpret.*). "context": the last turns, for
pronouns and tone. Names of the languages come from the app, in the person's language.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .texts import T

MAX_TEXT = 3000


class Turn(BaseModel):
    text: str
    source: str = ""
    target: str
    source_name: str = ""
    target_name: str = ""
    context: list[str] = Field(default_factory=list)


def router(llm, model: str = "") -> APIRouter:
    r = APIRouter()

    @r.post("/interpret")
    async def interpret(body: Turn, request: Request):
        ctx = getattr(request.state, "ctx", None)
        if ctx is None or ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        text = body.text.strip()[:MAX_TEXT]
        if not text:
            return {"translation": ""}
        context = "\n".join(f"- {c.strip()[:300]}" for c in body.context[-4:] if c.strip())
        prompt = T("interpret.prompt", text=text, source=body.source_name or body.source or "?",
                   target=body.target_name or body.target,
                   context=T("interpret.context", turns=context) if context else "")
        out = ""
        async for event in llm.stream([{"role": "system", "content": T("interpret.system")},
                                       {"role": "user", "content": prompt}], None, model=model or None, think=False,
                                      temperature=0.2):
            if event["type"] == "content":
                out += event["text"]
        return {"translation": out.strip().strip('"«»“” ')}

    return r
