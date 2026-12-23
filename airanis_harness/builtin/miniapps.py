"""Mini-apps: opening one from the chat, refreshing their blocks at night, and screens composed by the model.

Opening ("on veut jouer au quiz", "ouvre Jardin"): the mini-apps this person may open are those of the Airanis
Store's catalog that it shows them (by profile and person); the tool finds the one asked for and sends the app a
"device" action {"type": "miniapp", "id"} that the Android app runs (tools.device_action), as for the phone's actions
(builtin/phone.py). Children too: the catalog already keeps what is not for them.

At night: a block of a mini-app with "refresh": "night" is worked out by the server once a day, at `night_time`, so the
screen opens on a fresh answer without waiting for the model. The app registers the blocks of a mini-app it shows
(POST /miniapps/<id>/night, with the person's settings already put in) and gets back what was worked out for them;
a mini-app nobody opened for `keep_days` is forgotten. Each person's blocks run as them (their profile, their tools),
after the conversations (priority.py). Kept in the store as the person's "miniapp_night" documents.

Composed by the model ("menus made by the LLM"): a mini-app whose config has "generate": {"prompt", "tools"} and no
blocks gets its screen from POST /miniapps/layout: the model writes it once from the description and the tools of
those groups, checked against the blocks' schema (check_layout: tools that exist, their parameters, known widgets),
then kept in `layouts_dir`/<id>.json and given as is until the description or the tools change. Setting "edited":
true in that file keeps it as written by hand, for good. An administrator may ask for a new one (regenerate).

Settings ([extensions.miniapps]): night_time ("04:30"), timezone (default AIRANIS_TIMEZONE or UTC), keep_days (14),
poll_seconds (60), model (the model of the night's questions and of the screens; default: the harness's),
layouts_dir ("data/miniapp-layouts"). The store is the harness's own ([store] url, token).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Request

from .. import widgets
from ..entities import entities_for
from ..extensions import Context, Extension, Host, tool
from ..texts import T
from ..tools import DEVICE, _model_params

APP_PROVENANCES = ("android", "voice", "capture")
NIGHT = "miniapp_night"
SKIP_PREFIXES = ("space:", "group:", "service:", "guest:")
MAX_NIGHT_BLOCKS = 12
REFRESH = ("open", "hourly", "daily", "manual", "night")
MAX_LAYOUT_BLOCKS = 8
LAYOUT_VERSION = 1                 # changes the cache key of every composed screen when the way of composing changes
PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_]+)\}")
logger = logging.getLogger("airanis.miniapps")

# The shape of a composed screen, given to the model (check_layout keeps what fits).
LAYOUT_SCHEMA = """{"intro": str (one or two sentences),
 "blocks": [{"id": str (short, lowercase), "title": str,
             "tool": "group.tool", "args": {parameter: value},                 a tool shown as it answers
             | "ask": str (a question to the model), "widget": "markdown" | "list" | "table" | "chart" | "stats",
               "tools": [group]                                                the model's answer, as that widget
             "refresh": "open" | "hourly" | "daily" | "manual" | "night"}],
 "questions": [str] (questions the person may ask in the chat, 2 to 5)}"""


def _ms() -> int:
    return int(time.time() * 1000)


def _slug(value: str, limit: int = 80) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value or ""))[:limit]


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def night_spec(raw) -> dict | None:
    """A block registered for the night, as the app sends it (settings already put in), or None."""
    if not isinstance(raw, dict) or not str(raw.get("id") or "").strip():
        return None
    out = {"id": _slug(raw["id"], 40), "title": str(raw.get("title") or "")[:200]}
    if isinstance(raw.get("tool"), str) and "." in raw["tool"]:
        out["tool"] = raw["tool"][:120]
        out["args"] = raw.get("args") if isinstance(raw.get("args"), dict) else {}
    elif isinstance(raw.get("ask"), str) and raw["ask"].strip():
        out["ask"] = raw["ask"][:8000]
        out["widget"] = str(raw.get("widget") or "markdown")[:30]
        out["tools"] = [str(g)[:60] for g in (raw.get("tools") or []) if isinstance(g, str)][:20]
        out["toolWidgets"] = bool(raw.get("toolWidgets"))
    else:
        return None
    return out


def next_night(after: datetime, at: str, tz: ZoneInfo) -> datetime:
    """The first `at` (HH:MM, local) strictly after `after`."""
    try:
        hour, minute = (int(x) for x in at.split(":")[:2])
    except ValueError:
        hour, minute = 4, 30
    local = after.astimezone(tz)
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return candidate if candidate > local else (candidate + timedelta(days=1)).replace(hour=hour, minute=minute)


def _params(schema: dict) -> tuple[dict, list[str]]:
    shown = _model_params(schema)
    props = shown.get("properties") or {}
    return props, [r for r in shown.get("required") or [] if r in props]


def check_layout(raw, catalog: dict[str, dict[str, dict]], groups: list[str], settings: set[str]) -> tuple[dict, list[str]]:
    """A screen the model wrote, kept to what can run: (config, problems). catalog: {group: {tool: parameters}}.
    A block that cannot run is dropped (its problem said); a wrong detail is mended (its problem said too)."""
    problems: list[str] = []
    if not isinstance(raw, dict):
        return {"blocks": []}, ["the answer is not a JSON object"]
    out: dict = {"intro": str(raw.get("intro") or "").strip()[:400], "blocks": []}

    def placeholders_ok(text: str, where: str) -> bool:
        unknown = sorted({m for m in PLACEHOLDER.findall(text) if m not in settings})
        if unknown:
            problems.append(f"{where}: unknown setting(s) {', '.join(unknown)} (settings: {', '.join(sorted(settings)) or 'none'})")
        return not unknown

    seen: set[str] = set()
    for i, b in enumerate(raw.get("blocks") or [] if isinstance(raw.get("blocks"), list) else []):
        where = f"block {i + 1}"
        if not isinstance(b, dict):
            problems.append(f"{where}: not an object")
            continue
        block_id = re.sub(r"[^a-z0-9_]", "_", str(b.get("id") or f"b{i}").lower())[:30] or f"b{i}"
        while block_id in seen:
            block_id += "_"
        where = f"block {block_id}"
        block = {"id": block_id, "title": str(b.get("title") or "").strip()[:80]}
        if ("tool" in b) == ("ask" in b):
            problems.append(f"{where}: needs either \"tool\" or \"ask\", one of them")
            continue
        if "tool" in b:
            group, _, name = str(b.get("tool") or "").partition(".")
            params = catalog.get(group, {}).get(name)
            if params is None:
                problems.append(f"{where}: no tool {b.get('tool')!r} (tools: group.tool from the list)")
                continue
            props, required = _params(params)
            args = b.get("args") if isinstance(b.get("args"), dict) else {}
            dropped = [k for k in args if k not in props]
            if dropped:
                problems.append(f"{where}: {b['tool']} has no parameter {', '.join(dropped)}")
            args = {k: v for k, v in args.items() if k in props and isinstance(v, (str, int, float, bool, list))}
            missing = [r for r in required if r not in args]
            if missing:
                problems.append(f"{where}: {b['tool']} needs {', '.join(missing)}")
                continue
            if not all(placeholders_ok(v, where) for v in args.values() if isinstance(v, str)):
                continue
            block.update(tool=f"{group}.{name}", args=args)
        else:
            ask = str(b.get("ask") or "").strip()[:1500]
            if len(ask) < 8:
                problems.append(f"{where}: the question is empty")
                continue
            if not placeholders_ok(ask, where):
                continue
            widget = str(b.get("widget") or "markdown")
            if widget not in widgets.SCHEMAS:
                problems.append(f"{where}: unknown widget {widget!r}, markdown used")
                widget = "markdown"
            asked = [g for g in b.get("tools") or [] if isinstance(g, str)]
            if any(g not in groups for g in asked):
                problems.append(f"{where}: tool groups must be among {', '.join(groups)}")
            block.update(ask=ask, widget=widget, tools=[g for g in asked if g in groups] or list(groups))
        refresh = str(b.get("refresh") or "")
        if refresh and refresh not in REFRESH:
            problems.append(f"{where}: refresh must be one of {', '.join(REFRESH)}")
        block["refresh"] = refresh if refresh in REFRESH else ("daily" if "ask" in block else "hourly")
        seen.add(block_id)
        out["blocks"].append(block)
    if len(out["blocks"]) > MAX_LAYOUT_BLOCKS:
        problems.append(f"at most {MAX_LAYOUT_BLOCKS} blocks")
        out["blocks"] = out["blocks"][:MAX_LAYOUT_BLOCKS]
    if not out["blocks"]:
        problems.append("no block can run")
    out["questions"] = [str(q).strip()[:200] for q in raw.get("questions") or [] if isinstance(q, str) and str(q).strip()][:6] \
        if isinstance(raw.get("questions"), list) else []
    return out, problems


def first_json(text: str):
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch == "{":
            try:
                return decoder.raw_decode(text[i:])[0]
            except ValueError:
                continue
    return None


def _fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower().strip()


class MiniApps(Extension):
    group = "miniapps"
    category = "general"
    label = "Mini-apps"
    description = "Open one of the assistant's mini-apps (a game, a log, a tool) on the phone."
    hint = ("Mini-apps: when the person asks to open, launch or play something that may be one of the mini-apps "
            "(list_mini_apps gives them), call open_mini_app, then say in one sentence that it opens.")
    profiles = frozenset({"user", "child"})

    def __init__(self, **overrides):
        super().__init__(**overrides)
        self.router = APIRouter()
        self.router.add_api_route("/miniapps/layout", self._route_layout, methods=["POST"])
        self.router.add_api_route("/miniapps/{app_id}/night", self._route_night, methods=["POST"])
        self.url = self.token = ""
        self.user_header = "X-Airanis-User"
        self.entities = self.loop = self.llm = None
        self.tz = ZoneInfo("UTC")
        self.night_time, self.keep_days, self.poll, self.model = "04:30", 14, 60, ""
        self.layouts = Path("data/miniapp-layouts")
        self._locks: dict[str, asyncio.Lock] = {}
        self._running: set[str] = set()

    def setup(self, host: Host) -> None:
        store = host.store
        self.url = getattr(store, "url", "") if store is not None else ""
        self.token = getattr(store, "token", "") if store is not None else ""
        self.user_header = getattr(store, "user_header", "X-Airanis-User") if store is not None else "X-Airanis-User"
        config = host.config or {}
        self.tz = ZoneInfo(config.get("timezone") or os.environ.get("AIRANIS_TIMEZONE") or "UTC")
        self.night_time = str(config.get("night_time") or "04:30")
        self.keep_days = float(config.get("keep_days", 14))
        self.poll = max(15, int(config.get("poll_seconds", 60)))
        self.model = str(config.get("model") or "")
        self.layouts = Path(config.get("layouts_dir") or "data/miniapp-layouts")
        self.entities = entities_for(host) if store is not None else None
        self.loop, self.llm = host.loop, host.llm or getattr(host.loop, "llm", None)

    def background(self):
        return [self._night_loop]

    async def _catalog(self, ctx: Context) -> list[dict]:
        if not self.url or ctx.anonymous or not ctx.user_id:
            return []
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"{self.url}/miniapps", headers={"Authorization": f"Bearer {self.token}",
                                                                 self.user_header: ctx.user_id,
                                                                 "X-Airanis-Profile": ctx.profile or ""})
        r.raise_for_status()
        return [{"id": a.get("id"), "label": a.get("label") or a.get("id"), "description": a.get("description") or ""}
                for a in r.json().get("items") or [] if a.get("id")]

    @tool
    async def list_mini_apps(self, ctx: Context) -> str:
        """The mini-apps this person can open."""
        try:
            apps = await self._catalog(ctx)
        except httpx.HTTPError:
            return T("miniapps.unavailable")
        if not apps:
            return T("miniapps.none")
        return "\n".join(f"- {a['label']} (id {a['id']})" + (f": {a['description']}" if a["description"] else "") for a in apps)

    @tool
    async def open_mini_app(self, ctx: Context, name: Annotated[str, "The mini-app's name or id (e.g. a game's name)"]) -> str:
        """Opens a mini-app on the phone."""
        if not any(ctx.provenance.startswith(p) for p in APP_PROVENANCES):
            return T("miniapps.not_here")
        try:
            apps = await self._catalog(ctx)
        except httpx.HTTPError:
            return T("miniapps.unavailable")
        key = _fold(name)
        found = next((a for a in apps if key in (_fold(a["id"]), _fold(a["label"]))), None) \
            or next((a for a in apps if key and (key in _fold(a["label"]) or _fold(a["label"]) in key
                                                 or key in _fold(a["description"]))), None)
        if found is None:
            return T("miniapps.unknown", name=name.strip(), known=", ".join(a["label"] for a in apps) or "-")
        return json.dumps({DEVICE: {"type": "miniapp", "id": found["id"], "label": found["label"]},
                           "text": T("miniapps.opened", name=found["label"])}, ensure_ascii=False)


    # At night -------------------------------------------------------------------------------------------------

    async def _night_doc(self, user: str, app_id: str) -> dict | None:
        return next((d for d in await self.entities.list(NIGHT, user) if d.get("id") == app_id), None)

    async def _route_night(self, app_id: str, request: Request):
        """The blocks of a mini-app to work out at night for the caller ({"blocks": [...]}, none: forgotten); answers
        what was worked out for them ({"blocks": {id: {"at", "widgets"}}, "next": ms})."""
        ctx = getattr(request.state, "ctx", None)
        if ctx is None or ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        if self.entities is None:
            raise HTTPException(503, T("miniapps.unavailable"))
        body = await request.json()
        app_id = _slug(app_id)
        specs = [s for s in (night_spec(b) for b in (body.get("blocks") or [])[:MAX_NIGHT_BLOCKS]) if s]
        doc = await self._night_doc(ctx.user_id, app_id)
        if not specs:
            if doc is not None:
                await self.entities.delete(NIGHT, app_id, ctx.user_id)
            return {"blocks": {}, "next": 0}
        now = _ms()
        hashes = {s["id"]: _digest(s) for s in specs}
        old = (doc or {}).get("results") or {}
        results = {k: v for k, v in old.items() if hashes.get(k) and v.get("hash") == hashes[k]}
        new = {"id": app_id, "app": app_id, "blocks": specs, "profile": ctx.profile or "user",
               "createdAt": (doc or {}).get("createdAt") or now, "ranAt": (doc or {}).get("ranAt") or 0,
               "seenAt": now, "results": results}
        # Written when something changed, else once an hour at most (each opening would write otherwise).
        if doc is None or doc.get("blocks") != specs or doc.get("profile") != new["profile"] or results != old \
                or now - int(doc.get("seenAt") or 0) > 3600_000:
            await self.entities.save(NIGHT, app_id, new, ctx.user_id)
        following = next_night(datetime.now(self.tz), self.night_time, self.tz)
        return {"blocks": {k: {"at": v.get("at", 0), "widgets": v.get("widgets") or []} for k, v in results.items()},
                "next": int(following.timestamp() * 1000)}

    def _due(self, doc: dict, now: datetime) -> bool:
        since = doc.get("ranAt") or doc.get("createdAt") or 0
        after = datetime.fromtimestamp(since / 1000, self.tz) if since else now - timedelta(days=1)
        return next_night(after, self.night_time, self.tz) <= now

    async def night_tick(self) -> int:
        """One pass over every account: runs the mini-apps due, forgets those nobody opens. Returns how many ran."""
        if self.entities is None or not hasattr(self.entities, "users") or self.loop is None:
            return 0
        ran = 0
        now = datetime.now(self.tz)
        for user in await self.entities.users():
            uid = user["id"]
            if uid.startswith(SKIP_PREFIXES):
                continue
            for doc in await self.entities.list(NIGHT, uid):
                if not doc.get("id"):
                    continue
                if _ms() - int(doc.get("seenAt") or 0) > self.keep_days * 86400_000:
                    await self.entities.delete(NIGHT, doc["id"], uid)
                elif self._due(doc, now):
                    await self.night_run(doc, uid, user.get("profile") or doc.get("profile") or "user")
                    ran += 1
        return ran

    async def night_run(self, doc: dict, user: str, profile: str = "user") -> dict:
        """Works out the blocks of one mini-app for one person, keeps the results with their document."""
        from ..ask import answer, call_tool        # here: ask imports the loop, which imports the extensions
        key = f"{user}/{doc['id']}"
        if key in self._running:
            return {}
        self._running.add(key)
        results: dict[str, dict] = {}
        try:
            ctx = Context(user_id=user, profile=profile, anonymous=False, provenance="scheduler")
            allowed = set(self.loop.toolbox.groups(ctx))
            for spec in doc.get("blocks") or []:
                got: list[dict] = []
                try:
                    if "tool" in spec:
                        group, _, name = spec["tool"].partition(".")
                        if group in allowed:
                            text, got = await call_tool(self.loop.toolbox, self.loop.store, ctx, group, name, spec.get("args") or {})
                            got = got or [w for w in [widgets.make("markdown", {"text": text})] if w and text.strip()]
                    else:
                        await self.loop.priority.wait()            # conversations first
                        _, got, _ = await answer(self.loop, ctx, spec["ask"], [g for g in spec.get("tools") or [] if g in allowed],
                                                 spec.get("widget") or "markdown", spec.get("title") or "", self.model, "scheduler")
                        got = got if spec.get("toolWidgets") else got[:1]
                except Exception:
                    logger.exception("mini-app %s, block %s of %s failed at night", doc["id"], spec.get("id"), user)
                if got:
                    results[spec["id"]] = {"at": _ms(), "widgets": got, "hash": _digest(spec)}
            # The app may have changed the blocks meanwhile: only results of blocks still asked for are kept.
            fresh = await self._night_doc(user, doc["id"]) or doc
            hashes = {s["id"]: _digest(s) for s in fresh.get("blocks") or []}
            kept = {k: v for k, v in (fresh.get("results") or {}).items() if hashes.get(k) == v.get("hash")}
            kept.update({k: v for k, v in results.items() if hashes.get(k) == v["hash"]})
            await self.entities.save(NIGHT, doc["id"], {**fresh, "results": kept, "ranAt": _ms()}, user)
            return kept
        finally:
            self._running.discard(key)

    async def _night_loop(self) -> None:
        if self.entities is None or not hasattr(self.entities, "users"):
            logger.warning("mini-apps at night inactive: no Airanis Store configured ([store] url)")
            return
        await asyncio.sleep(20)
        while True:
            try:
                await self.night_tick()
            except Exception:
                logger.exception("mini-apps at night: pass failed")
            await asyncio.sleep(self.poll)

    # Screens composed by the model -----------------------------------------------------------------------------

    async def _catalog_of(self, groups: list[str]) -> dict[str, dict[str, dict]]:
        out: dict[str, dict[str, dict]] = {}
        for g in groups:
            try:
                out[g] = {t["name"]: t.get("parameters") or {} for t in await self.loop.toolbox.tools(g)}
            except Exception as exc:     # a server that is down: its tools are left out (and the key changes later)
                logger.warning("mini-app screen: tool group %s unavailable: %s", g, type(exc).__name__)
        return out

    async def _describe_tools(self, groups: list[str]) -> str:
        lines = []
        for g in groups:
            try:
                listed = await self.loop.toolbox.tools(g)
            except Exception:
                continue
            for t in listed:
                props, required = _params(t.get("parameters") or {})
                params = ", ".join(f"{k}: {(v or {}).get('type', 'any')}{' (required)' if k in required else ''}"
                                   for k, v in props.items())
                lines.append(f"- {g}.{t['name']}({params}): {' '.join(str(t.get('description') or '').split())[:240]}")
        return "\n".join(lines)

    async def compose(self, app_id: str, label: str, prompt: str, groups: list[str], settings: list[dict],
                      regenerate: bool = False) -> dict:
        """The screen of a mini-app composed by the model, from the cache when it is still the same."""
        catalog = await self._catalog_of(groups)
        groups = [g for g in groups if g in catalog]
        params = {str(s.get("param")) for s in settings if isinstance(s, dict) and s.get("param")}
        key = _digest({"v": LAYOUT_VERSION, "label": label, "prompt": prompt, "catalog": catalog,
                       "settings": sorted(params), "model": self.model})
        path = self.layouts / f"{_slug(app_id)}.json"
        lock = self._locks.setdefault(app_id, asyncio.Lock())
        async with lock:
            try:
                cached = json.loads(path.read_text())
            except (OSError, ValueError):
                cached = None
            if cached and cached.get("edited"):
                return {"config": cached.get("config") or {}, "key": cached.get("key", ""), "edited": True}
            if cached and cached.get("key") == key and not regenerate:
                return {"config": cached.get("config") or {}, "key": key, "edited": False}
            if not groups:
                raise HTTPException(503, T("miniapps.layout_no_tools"))
            settings_text = "\n".join(f"- {{{s.get('param')}}}: {s.get('label') or s.get('param')}"
                                       for s in settings if isinstance(s, dict) and s.get("param")) or T("miniapps.layout_no_settings")
            messages = [{"role": "system", "content": T("miniapps.layout_system", schema=LAYOUT_SCHEMA,
                                                         widgets=", ".join(sorted(widgets.SCHEMAS)), most=MAX_LAYOUT_BLOCKS)},
                        {"role": "user", "content": T("miniapps.layout_request", label=label, prompt=prompt,
                                                       tools=await self._describe_tools(groups), settings=settings_text)}]
            config, problems = {"blocks": []}, ["no answer"]
            for _ in range(2):
                text = ""
                async for event in self.llm.stream(messages, None, model=self.model or None, think=False):
                    if event.get("type") == "content":
                        text += event["text"]
                config, problems = check_layout(first_json(text), catalog, groups, params)
                if not problems:
                    break
                messages += [{"role": "assistant", "content": text},
                             {"role": "user", "content": T("miniapps.layout_fix", problems="\n".join(f"- {p}" for p in problems))}]
            if not config["blocks"]:
                raise HTTPException(502, T("miniapps.layout_failed"))
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"key": key, "generatedAt": _ms(), "edited": False, "problems": problems,
                                       "config": config}, ensure_ascii=False, indent=2))
            tmp.replace(path)
            return {"config": config, "key": key, "edited": False}

    async def _route_layout(self, request: Request):
        """{"app", "label", "prompt", "tools": [group], "settings": [{"param", "label"}], "regenerate"} → {"config",
        "key", "edited"}. Regenerating is for administrators; anyone signed in gets the screen kept."""
        ctx = getattr(request.state, "ctx", None)
        if ctx is None or ctx.anonymous or not ctx.user_id:
            raise HTTPException(401, "sign-in required")
        body = await request.json()
        app_id, prompt = _slug(body.get("app") or ""), str(body.get("prompt") or "").strip()[:4000]
        if not app_id or not prompt or self.loop is None or self.llm is None:
            raise HTTPException(400, "app and prompt needed")
        groups = [str(g) for g in body.get("tools") or [] if isinstance(g, str)][:12]
        settings = [s for s in body.get("settings") or [] if isinstance(s, dict)][:10]
        return await self.compose(app_id, str(body.get("label") or app_id)[:80], prompt, groups, settings,
                                  bool(body.get("regenerate")) and ctx.profile == "admin")


EXTENSION = MiniApps()
