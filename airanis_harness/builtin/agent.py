"""Action mode: the assistant reaches a goal on its own, step by step, with the person's tools.

The person gives an objective ("find three plumbers near me and add the cheapest to my tasks"). The model splits it
into a few steps; each step is a full chat turn with every tool group the person may use. An action that commits
the person (sending, deleting, publishing, buying…) is never done during a step: the harness holds it, the task
waits, and the person confirms or refuses it in the app; a confirmed action is then run as it was asked, and the
task goes on. At the end the model writes a short report in a conversation of its own (origin "agent").

Which tools need a confirmation: those whose MCP annotations say destructiveHint (an extension's
@tool(confirm=True)); never those marked readOnlyHint (@tool(readonly=True)); otherwise those whose name says it
(send, delete, publish, buy, pay, order, share, reply…). Settings ([extensions.agent]): confirm and never (lists of
"group" or "group__tool"), max_steps (default 8), model.

Tasks are "agent_task" documents of the account:
    {id, objective, status: planning|running|waiting|done|failed|cancelled, steps: [{title, state, result}],
     step (index of the current one), waiting: {group, tool, arguments, label} | null, log: [{at, text}],
     done_actions: {"group__tool:<arguments>": result} (confirmed actions, never done twice),
     result, conversationId, jobId, createdAt, updatedAt}
Routes (signed-in callers): POST /agent/tasks {objective}, GET /agent/tasks, GET /agent/tasks/<id>,
POST /agent/tasks/<id>/confirm {approve}, POST /agent/tasks/<id>/cancel. A task interrupted by a restart goes on
from its current step. Each task is also a job (work in progress).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ..entities import entities_for, notify
from ..extensions import Context, Extension, Host
from ..texts import T

logger = logging.getLogger("airanis.agent")
KIND = "agent_task"
SKIP_PREFIXES = ("space:", "group:", "service:", "guest:")
ACTIVE = ("planning", "running")
COMMITTING = re.compile(
    r"(^|_)(send|delete|remove|erase|publish|post|buy|pay|order|purchase|transfer|share|reply|forward|cancel|book|"
    r"invite|upload|envoy\w*|suppr\w*|effac\w*|publi\w*|achet\w*|pa[iy]\w*|command\w*|partag\w*|repond\w*|"
    r"transf\w*|annul\w*|reserv\w*)(_|$)", re.IGNORECASE)


def _ms() -> int:
    return int(time.time() * 1000)


def needs_confirmation(group: str, tool: str, annotations: dict, confirm: set[str], never: set[str]) -> bool:
    qualified = f"{group}__{tool}"
    if qualified in never or (group in never and qualified not in confirm):
        return False
    if qualified in confirm or group in confirm or annotations.get("destructiveHint"):
        return True
    if annotations.get("readOnlyHint"):
        return False
    return bool(COMMITTING.search(tool))


def parse_steps(text: str, limit: int) -> list[str]:
    """Steps from the model's plan: a JSON list (or {"steps": [...]}) if it gave one, else its numbered lines."""
    found = re.search(r"\{.*\}|\[.*\]", text or "", re.DOTALL)
    if found:
        try:
            data = json.loads(found.group(0))
            items = data.get("steps") if isinstance(data, dict) else data
            steps = [str(s.get("title") if isinstance(s, dict) else s).strip() for s in items or []]
            steps = [s for s in steps if s]
            if steps:
                return steps[:limit]
        except (ValueError, AttributeError, TypeError):
            pass
    lines = [re.sub(r"^\s*(?:\d+[.)]|[-*•])\s*", "", line).strip() for line in (text or "").splitlines()]
    return [line for line in lines if line][:limit]


class NewTask(BaseModel):
    objective: str


class Decision(BaseModel):
    approve: bool


class Agent(Extension):
    group = "agent"
    category = "general"
    label = "Action mode"
    description = "Reaches a goal step by step with your tools, asking before anything that commits you."
    profiles = frozenset({"user"})

    def __init__(self, **overrides):
        super().__init__(**overrides)
        self.router = APIRouter()
        r = self.router
        r.add_api_route("/agent/tasks", self._route_new, methods=["POST"])
        r.add_api_route("/agent/tasks", self._route_list, methods=["GET"])
        r.add_api_route("/agent/tasks/{task_id}", self._route_get, methods=["GET"])
        r.add_api_route("/agent/tasks/{task_id}/confirm", self._route_confirm, methods=["POST"])
        r.add_api_route("/agent/tasks/{task_id}/cancel", self._route_cancel, methods=["POST"])
        self.store = self.jobs = self.loop = self.llm = None
        self.confirm: set[str] = set()
        self.never: set[str] = set()
        self.max_steps = 8
        self.model = ""
        self._running: dict[str, asyncio.Task] = {}
        self._profiles: dict[str, str] = {}

    def setup(self, host: Host) -> None:
        config = host.config.get("agent") if isinstance(host.config.get("agent"), dict) else host.config
        self.confirm = set(config.get("confirm", []))
        self.never = set(config.get("never", []))
        self.max_steps = max(1, min(20, int(config.get("max_steps", 8))))
        self.model = config.get("model", "")
        self.store, self.jobs, self.loop, self.llm = entities_for(host), host.jobs, host.loop, host.llm

    def background(self):
        return [self._resume_all]

    # Storage -----------------------------------------------------------------------------------------------------

    async def _get(self, user: str, task_id: str) -> dict | None:
        return next((t for t in await self.store.list(KIND, user) if t.get("id") == task_id), None)

    async def _save(self, user: str, task: dict) -> None:
        task["updatedAt"] = _ms()
        task["log"] = task.get("log", [])[-60:]
        await self.store.save(KIND, task["id"], task, user)
        if self.jobs and task.get("jobId"):
            steps = task.get("steps") or []
            done = sum(1 for s in steps if s.get("state") in ("done", "failed", "skipped"))
            if task["status"] in ("done", "failed", "cancelled"):
                self.jobs.finish(task["jobId"], task["status"] == "done", task.get("result", ""),
                                 T(f"agent.status_{task['status']}"))
            else:
                message = T("agent.waiting", action=task["waiting"]["label"]) if task.get("waiting") else \
                    (steps[task["step"]]["title"] if steps and task.get("step", 0) < len(steps) else T("agent.planning"))
                self.jobs.progress(task["jobId"], done / len(steps) if steps else None, message)

    @staticmethod
    def _log(task: dict, text: str) -> None:
        task.setdefault("log", []).append({"at": _ms(), "text": str(text)[:500]})

    # Running -----------------------------------------------------------------------------------------------------

    async def _ask(self, system: str, prompt: str) -> str:
        """One answer of the model, without tools."""
        out = ""
        async for event in self.llm.stream([{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                                           None, model=self.model or None):
            if event["type"] == "content":
                out += event["text"]
        return out.strip()

    def _start(self, user: str, task_id: str) -> None:
        key = f"{user}/{task_id}"
        if key not in self._running or self._running[key].done():
            self._running[key] = asyncio.get_running_loop().create_task(self._run(user, task_id))

    async def _run(self, user: str, task_id: str) -> None:
        try:
            await self._advance(user, task_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("agent task %s of %s failed", task_id, user)
            task = await self._get(user, task_id)
            if task and task.get("status") in ACTIVE:
                task["status"], task["result"] = "failed", T("agent.failed", error=type(exc).__name__)
                self._log(task, task["result"])
                await self._save(user, task)
                await notify(self.store, user, task.get("objective", "")[:120], task["result"], task.get("conversationId", ""))

    @staticmethod
    def _action_key(group: str, tool: str, args: dict) -> str:
        return f"{group}__{tool}:" + json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)

    def _context(self, user: str, task: dict, held: dict) -> Context:
        async def guard(group: str, tool: str, args: dict, annotations: dict):
            done = (task.get("done_actions") or {}).get(self._action_key(group, tool, args))
            if done is not None:      # confirmed and done earlier in this task: never twice
                return T("agent.already_done", text=done)
            if held or needs_confirmation(group, tool, annotations, self.confirm, self.never):
                if not held:
                    held.update(group=group, tool=tool, arguments=args,
                                label=f"{self.loop.toolbox.describe(group)[0]} · {tool}")
                return T("agent.held")
            return None
        return Context(user_id=user, profile=self._profiles.get(user, "user"), anonymous=False, provenance="agent",
                       conversation=task.get("conversationId", ""), guard=guard)

    async def _advance(self, user: str, task_id: str) -> None:
        from ..loop import ChatRequest   # here: loop imports the extensions module
        task = await self._get(user, task_id)
        if task is None or task.get("status") not in ACTIVE:
            return
        if not task.get("steps"):
            plan = await self._ask(T("agent.plan_system", max=self.max_steps), task["objective"])
            steps = parse_steps(plan, self.max_steps) or [task["objective"]]
            task.update(steps=[{"title": s, "state": "todo", "result": ""} for s in steps], step=0, status="running")
            self._log(task, T("agent.planned", count=len(steps)))
            await self._save(user, task)
        while task["step"] < len(task["steps"]):
            step = task["steps"][task["step"]]
            step["state"] = "running"
            await self._save(user, task)
            held: dict = {}
            ctx = self._context(user, task, held)
            groups = [g for g in self.loop.toolbox.groups(ctx) if g not in (self.group, "schedule")]
            done = "\n".join(f"- {s['title']}: {s['result'][:600]}" for s in task["steps"][:task["step"]]
                             if s.get("result")) or "-"
            req = ChatRequest(messages=[
                {"role": "system", "content": T("agent.step_system", objective=task["objective"], done=done)},
                {"role": "user", "content": step["title"]}],
                model=self.model, tools=groups, provenance="agent", conversation=ctx.conversation)
            answer, error = "", ""
            async for event in self.loop.run(req, ctx):
                if event.get("message"):
                    answer += event["message"].get("content", "")
                if event.get("status") == "tool":
                    self._log(task, T("agent.tool", name=event.get("text", "")))
                if event.get("error"):
                    error = event["error"]
            latest = await self._get(user, task_id)    # cancelled meanwhile?
            if latest and latest.get("status") == "cancelled":
                return
            step = task["steps"][task["step"]]
            step["result"] = (answer.strip() or error)[:2000]
            if held:
                task.update(status="waiting", waiting=held)
                self._log(task, T("agent.waiting", action=held["label"]))
                await self._save(user, task)
                await notify(self.store, user, task["objective"][:120], T("agent.waiting", action=held["label"]),
                             task.get("conversationId", ""))
                return
            step["state"] = "failed" if error and not answer.strip() else "done"
            task["step"] += 1
            await self._save(user, task)
        await self._finish(user, task)

    async def _finish(self, user: str, task: dict) -> None:
        lines = "\n".join(f"- {s['title']}: {s.get('result', '')[:800]}" for s in task["steps"])
        report = await self._ask(T("agent.report_system"), T("agent.report_prompt", objective=task["objective"],
                                                                 steps=lines)) or lines
        task.update(status="done", result=report[:4000])
        self._log(task, T("agent.status_done"))
        now = _ms()
        await self.store.save("conversation", task["conversationId"], {
            "id": task["conversationId"], "title": T("agent.conversation_title", objective=task["objective"][:60]),
            "createdAt": now, "updatedAt": now, "origin": "agent", "projectId": None,
            "messages": [{"role": "user", "content": task["objective"]}, {"role": "assistant", "content": report}]}, user)
        await self._save(user, task)
        await notify(self.store, user, T("agent.conversation_title", objective=task["objective"][:60]), report,
                     task["conversationId"])

    async def _resume_all(self) -> None:
        if self.store is None or not hasattr(self.store, "users"):
            return
        await asyncio.sleep(15)
        for u in await self.store.users():
            uid = u["id"]
            if uid.startswith(SKIP_PREFIXES):
                continue
            self._profiles[uid] = u.get("profile") or "user"
            for task in await self.store.list(KIND, uid):
                if task.get("status") in ACTIVE:
                    if self.jobs and task.get("jobId") not in self.jobs.items:
                        task["jobId"] = self.jobs.start(uid, self.group, "task", task["objective"][:120],
                                                        task.get("conversationId", ""))
                    self._start(uid, task["id"])

    # Routes ------------------------------------------------------------------------------------------------------

    def _caller(self, request: Request) -> Context:
        ctx = getattr(request.state, "ctx", None)
        if ctx is None or ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        if not self.allowed(ctx):
            raise HTTPException(403, "not allowed")
        if self.store is None:
            raise HTTPException(503, "no store configured")
        self._profiles[ctx.user_id] = ctx.profile
        return ctx

    async def _route_new(self, body: NewTask, request: Request):
        ctx = self._caller(request)
        objective = body.objective.strip()[:2000]
        if not objective:
            raise HTTPException(400, "no objective")
        now = _ms()
        task = {"id": uuid.uuid4().hex[:12], "objective": objective, "status": "planning", "steps": [], "step": 0,
                "waiting": None, "log": [], "result": "", "conversationId": str(uuid.uuid4()),
                "createdAt": now, "updatedAt": now}
        if self.jobs:
            task["jobId"] = self.jobs.start(ctx.user_id, self.group, "task", objective[:120], task["conversationId"])
        await self._save(ctx.user_id, task)
        self._start(ctx.user_id, task["id"])
        return task

    async def _route_list(self, request: Request):
        ctx = self._caller(request)
        tasks = await self.store.list(KIND, ctx.user_id)
        return {"items": sorted((t for t in tasks if t.get("id")), key=lambda t: -t.get("updatedAt", 0))}

    async def _route_get(self, task_id: str, request: Request):
        ctx = self._caller(request)
        task = await self._get(ctx.user_id, task_id)
        if task is None:
            raise HTTPException(404, "no such task")
        return task

    async def _route_confirm(self, task_id: str, body: Decision, request: Request):
        ctx = self._caller(request)
        task = await self._get(ctx.user_id, task_id)
        if task is None or task.get("status") != "waiting" or not task.get("waiting"):
            raise HTTPException(409, "nothing to confirm")
        held = task["waiting"]
        step = task["steps"][task["step"]]
        if body.approve:
            plain = Context(user_id=ctx.user_id, profile=ctx.profile, anonymous=False, provenance="agent",
                            conversation=task.get("conversationId", ""))
            allowed = set(self.loop.toolbox.groups(plain))
            _, _, text = await self.loop.toolbox.call(f"{held['group']}__{held['tool']}", held.get("arguments") or {},
                                                      plain, allowed)
            self._log(task, T("agent.confirmed", action=held["label"]))
            task.setdefault("done_actions", {})[self._action_key(held["group"], held["tool"], held.get("arguments") or {})] = text[:1500]
            step["result"] = (step.get("result", "") + "\n" + T("agent.action_result", text=text[:1500])).strip()
            step["state"] = "done"
        else:
            self._log(task, T("agent.refused", action=held["label"]))
            step["result"] = (step.get("result", "") + "\n" + T("agent.action_refused", action=held["label"])).strip()
            step["state"] = "skipped"
        task.update(status="running", waiting=None, step=task["step"] + 1)
        await self._save(ctx.user_id, task)
        self._start(ctx.user_id, task_id)
        return task

    async def _route_cancel(self, task_id: str, request: Request):
        ctx = self._caller(request)
        task = await self._get(ctx.user_id, task_id)
        if task is None:
            raise HTTPException(404, "no such task")
        if task.get("status") in ("done", "failed", "cancelled"):
            return task
        running = self._running.pop(f"{ctx.user_id}/{task_id}", None)
        if running:
            running.cancel()
        task.update(status="cancelled", waiting=None, result=T("agent.status_cancelled"))
        self._log(task, task["result"])
        await self._save(ctx.user_id, task)
        return task


EXTENSION = Agent()
