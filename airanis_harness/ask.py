"""One question to the model whose answer is a widget: a block of a mini-app's screen (prompt + tools + widget).

    POST /ask {"prompt", "tools": [group], "widget": "markdown" | "list" | "chart" | …, "title", "model"}
         → {"text", "widgets": [the asked one, then those the tools gave]}

The answer is not a conversation: no memory, no routing (the mini-app names its tool groups), nothing kept. For a
widget other than markdown the model is given the shape of its data (widgets.SCHEMAS) and answers with JSON; when that
JSON cannot be read the answer is shown as text, never an error. Tools that give widgets themselves (a chart of polls)
are returned too, so a block may also just ask "show the polls" and get the tool's chart.

answer() and call_tool() are what /ask and /tool_call do, also used for the blocks worked out at night
(builtin/miniapps.py).
"""
from __future__ import annotations

import dataclasses

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import widgets
from .loop import ChatRequest
from .texts import T

MAX_PROMPT = 8000


class Ask(BaseModel):
    prompt: str
    tools: list[str] = Field(default_factory=list)
    widget: str = "markdown"
    title: str = ""
    model: str = ""
    source: str = ""        # the mini-app that asks ("miniapp:<id>"), for the usage log


async def answer(loop, ctx, prompt: str, tools: list[str], widget: str = "markdown", title: str = "",
                 model: str = "", provenance: str = "miniapp") -> tuple[str, list[dict], str]:
    """One question as a widget: (text, [the asked widget, then the tools' own], error). Used by /ask and by the
    mini-apps' blocks refreshed at night (builtin/miniapps.py)."""
    prompt = prompt.strip()[:MAX_PROMPT]
    kind = widget if widget in widgets.SCHEMAS else "markdown"
    rule = T("ask_widget.markdown") if kind == "markdown" else T("ask_widget.json", kind=kind, schema=widgets.SCHEMAS[kind])
    req = ChatRequest(messages=[{"role": "user", "content": f"{prompt}\n\n{rule}"}], tools=list(tools)[:20],
                      model=model, routing=False, provenance=provenance)
    run_ctx = dataclasses.replace(ctx, provenance=provenance, memories=[], shared=[])
    text, shown, error = "", [], ""
    async for event in loop.run(req, run_ctx):
        if "message" in event:
            text += str((event["message"] or {}).get("content") or "")
        elif "widget" in event:
            shown.append(event["widget"])
        elif event.get("done") and event.get("error"):
            error = str(event["error"])
    text = text.strip()
    asked = widgets.from_answer(kind, text, title) if kind != "markdown" and text else None
    if asked is None and kind != "markdown":
        asked = next((w for w in shown if w.get("type") == kind), None)
        shown = [w for w in shown if w is not asked]
    if asked is None and text:
        asked = widgets.make("markdown", {"text": text}, title)
    return text, ([asked] if asked else []) + shown, error


async def call_tool(toolbox, store, ctx, group: str, tool: str, arguments: dict) -> tuple[str, list[dict]]:
    """One tool run without the model, as /tool_call does: (text, widgets), the files it made kept as the person's
    creations and drawn as a "file" widget. The caller checks that the group is allowed."""
    from . import creations as creations_mod      # here: creations imports this module's neighbours
    allowed = set(toolbox.groups(ctx))
    _, _, text = await toolbox.call(f"{group}__{tool}", arguments, ctx, allowed)
    text, made = await creations_mod.extract(text, store, ctx, group, creations_mod.recipe(group, tool, arguments, ctx))
    text, shown = widgets.extract(text)       # a mini-app's screen draws them (widgets.py)
    if made:
        shown.append(widgets.make("file", {"items": [{k: d.get(k) for k in ("id", "title", "filename", "type", "attachment")}
                                                     for d in made]}))
    return text, shown


def router(loop) -> APIRouter:
    r = APIRouter()

    @r.post("/ask")
    async def ask(body: Ask, request: Request):
        ctx = request.state.ctx
        if ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        if not body.prompt.strip():
            raise HTTPException(400, "empty prompt")
        provenance = body.source[:80] if body.source.startswith("miniapp") else ctx.provenance or "miniapp"
        text, shown, error = await answer(loop, ctx, body.prompt, body.tools, body.widget, body.title, body.model, provenance)
        if not shown:
            raise HTTPException(502, error or "no answer")
        return {"text": text, "widgets": shown}

    return r
