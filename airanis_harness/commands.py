"""Commands: a tool called by the person with "/", without the model.

    GET  /commands                    the caller's commands: [{"id": "group.tool", "name", "title", "description", "group",
                                      "text": {"name", "description", "required"} | null, "needs", "takes", "options", "confirm", "zone"}]; zone: it can change only a
                                      part of a picture, highlighted by the person
    POST /chat {"command": "group.tool", ...}    the last message is "/name the text option=value": the tool runs at once and
                                      its result comes as the answer, with the same events as a chat (loop.py)

What a tool expects comes from its server: @tool(text="instruction", needs=["image"]) (airanis_mcp), sent as the
tool's `_meta` {"airanis/input": {"text", "needs", "takes"}}:
    text    the parameter that receives what the person writes ("" for none)
    needs   kinds of file it cannot do without: image, sound, video, document (one of them is enough)
    takes   kinds it can use
A server that says nothing still works: the text goes to its first required text parameter, and the files are those its
hidden parameters receive (images_base64, files). The other parameters are written option=value.

[commands] profiles (default admin and user), hidden: groups or "group.tool" left out of the list. The words shown come from the
texts files when they have any: tools.<group>.<tool>.command (its name after "/"), .title, .description.
"""
from __future__ import annotations

import asyncio
import json
import re
import unicodedata

from .extensions import Context
from .texts import T, localize_tool
from .tools import DATA, FILES, FILLED, IMAGES, ToolBox, _clause, _short, takes_zone

KINDS = ("image", "sound", "video", "document")
META = "airanis/input"
TEXT_KEYS = ("instruction", "prompt", "text", "query", "question", "description", "message", "content", "title", "name", "url")
LIST_SECONDS = 8


class Misused(ValueError):
    """The command cannot run as written; the message says why, to the person."""


def kind(content_type: str) -> str:
    t = (content_type or "").lower()
    return "image" if t.startswith("image/") else "sound" if t.startswith("audio/") else "video" if t.startswith("video/") else "document"


def declared(value) -> dict:
    """The declaration of a tool, whatever a server sent: only what is understood is kept."""
    if not isinstance(value, dict):
        return {}
    out = {k: [x for x in KINDS if x in value[k]] for k in ("needs", "takes") if isinstance(value.get(k), (list, tuple))}
    if isinstance(value.get("text"), str):
        out["text"] = value["text"][:80]
    return out


def _type(prop: dict) -> str:
    """The JSON type of a parameter ("int | None" is an integer)."""
    if isinstance(prop.get("type"), str):
        return prop["type"]
    return next((p["type"] for p in prop.get("anyOf") or [] if isinstance(p, dict) and p.get("type") not in (None, "null")), "string")


def expects(tool: dict, trusted: bool = True) -> dict:
    """{"text": parameter or "", "needs", "takes", "props": the parameters a person may write, "required"}."""
    params = tool.get("parameters") or {}
    props = {k: v for k, v in (params.get("properties") or {}).items() if isinstance(v, dict)}
    said = declared(tool.get("input"))
    takes = [] if not trusted else list(KINDS) if FILES in props else ["image"] if IMAGES in props else []
    hidden = (set(FILLED) | {DATA}) if trusted else set()
    shown = {k: v for k, v in props.items() if k not in hidden}
    required = [r for r in params.get("required") or [] if r in shown]
    texts = [k for k, v in shown.items() if _type(v) == "string" and not v.get("enum")]
    text = said.get("text")
    if text is None or (text and text not in shown):
        text = next((k for k in required if k in texts), None) or next((k for k in TEXT_KEYS if k in texts), "")
    needs = said.get("needs", []) if takes else []
    if takes and (needs or "takes" in said):
        takes = [k for k in KINDS if k in needs or k in said.get("takes", [])]
    return {"text": text, "needs": needs, "takes": takes, "props": shown, "required": required}


def _slug(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")


class Commands:
    def __init__(self, toolbox: ToolBox, config: dict | None = None):
        config = config or {}
        self.toolbox = toolbox
        self.profiles = set(config.get("profiles", ["admin", "user"]))
        self.hidden = set(config.get("hidden", []))

    def allowed(self, ctx: Context) -> bool:
        return not ctx.anonymous and ctx.profile in self.profiles

    def shows(self, group: str, tool: str) -> bool:
        return group not in self.hidden and f"{group}.{tool}" not in self.hidden

    async def _tools(self, group: str) -> list[dict]:
        try:
            return await asyncio.wait_for(self.toolbox.tools(group), LIST_SECONDS)
        except Exception:  # noqa: BLE001  a server that is down has no command for now
            return []

    async def list(self, ctx: Context) -> list[dict]:
        if not self.allowed(ctx):
            return []
        groups = self.toolbox.groups(ctx)
        out = []
        for group, tools in zip(groups, await asyncio.gather(*(self._tools(g) for g in groups))):
            label = self.toolbox.describe(group)[0]
            for t in tools:
                if self.shows(group, t["name"]):
                    out.append(self.describe(group, label, t))
        names = [c["name"] for c in out]
        for c in out:                       # two servers with the same tool: the group tells them apart
            if names.count(c["name"]) > 1:
                c["name"] += "-" + _slug(c["id"].partition(".")[0])
        return sorted(out, key=lambda c: c["name"])

    def describe(self, group: str, label: str, tool: dict) -> dict:
        local = localize_tool(group, tool)
        base = f"tools.{group}.{tool['name']}"
        e = expects({**tool, "parameters": local.get("parameters")}, self.toolbox.trusted(group))

        def param(k: str) -> dict:
            p = e["props"][k]
            return {"name": k, "description": _short(p.get("description") or "", 160), "required": k in e["required"], "type": _type(p),
                    **({"values": p["enum"]} if isinstance(p.get("enum"), list) else {}),
                    **({"default": p["default"]} if p.get("default") not in (None, "") else {})}
        return {"id": f"{group}.{tool['name']}", "name": _slug(T.get(f"{base}.command") or tool["name"]) or "tool",
                "title": _short(T.get(f"{base}.title") or (tool.get("annotations") or {}).get("title")
                                or _clause(local.get("description") or "") or tool["name"], 90),
                "description": _short(local.get("description") or "", 300), "group": label,
                "text": param(e["text"]) if e["text"] else None, "needs": e["needs"], "takes": e["takes"],
                "options": [param(k) for k in e["props"] if k != e["text"]],
                "zone": bool(e["takes"]) and takes_zone(tool.get("parameters")),
                "confirm": bool((tool.get("annotations") or {}).get("destructiveHint"))}

    async def find(self, ident: str, ctx: Context) -> tuple[str, dict]:
        """(group, tool) of "group.tool", when this person may call it."""
        group, _, name = ident.partition(".")
        if self.allowed(ctx) and group in self.toolbox.groups(ctx) and self.shows(group, name):
            for t in await self._tools(group):
                if t["name"] == name:
                    return group, t
        raise Misused(T("command.unknown", name=ident))

    def arguments(self, group: str, tool: dict, message: str, kinds: set[str]) -> tuple[dict, str]:
        """What "/name the text option=value" gives the tool: (arguments, the text)."""
        e = expects(tool, self.toolbox.trusted(group))
        rest = re.sub(r"^\s*/\S+\s*", "", message or "", count=1)
        args = {}

        def option(m: re.Match) -> str:
            name = m.group(1)
            if name not in e["props"]:
                return m.group(0)
            args[name] = coerce(name, e["props"][name], next(v for v in m.groups()[1:] if v is not None))
            return ""
        text = re.sub(r'(?<!\S)(\w+)=(?:"([^"]*)"|«\s*(.*?)\s*»|(\S+))', option, rest).strip()
        target = e["text"] if e["text"] not in args else ""
        if text and not target:             # no place for text: the one thing missing, if there is one
            target = next((r for r in e["required"] if r not in args), "")
            if not target:
                raise Misused(T("command.no_text", options=", ".join(f"{k}=…" for k in e["props"]) or "–"))
        if text:
            args[target] = coerce(target, e["props"][target], text)
        missing = [r for r in e["required"] if r not in args]
        if missing:
            raise Misused(T("command.missing", list="\n".join(
                f"- `{'' if r == e['text'] else r + '='}…` {_short(e['props'][r].get('description') or r, 160)}" for r in missing)))
        if e["needs"] and not kinds & set(e["needs"]):
            raise Misused(T("command.needs", kinds=T("command.or").join(T(f"command.kind.{k}") for k in e["needs"])))
        return args, text


def coerce(name: str, prop: dict, value: str):
    """A value as written, in the parameter's type."""
    kind_, values = _type(prop), prop.get("enum")
    try:
        if values:
            return next(v for v in values if str(v).lower() == value.lower())
        if kind_ == "integer":
            return int(value)
        if kind_ == "number":
            return float(value.replace(",", "."))
        if kind_ == "boolean":
            return {"1": True, "true": True, "yes": True, "oui": True, "on": True,
                    "0": False, "false": False, "no": False, "non": False, "off": False}[value.lower()]
        if kind_ == "array" and not value.lstrip().startswith("["):
            item = prop.get("items") if isinstance(prop.get("items"), dict) else {}
            return [coerce(name, item, v.strip()) for v in value.split(",") if v.strip()]
        if kind_ in ("array", "object"):
            found = json.loads(value)
            if isinstance(found, list if kind_ == "array" else dict):
                return found
            raise ValueError
    except (ValueError, KeyError, StopIteration):
        raise Misused(T("command.value", name=name, value=value[:80],
                        expected=", ".join(map(str, values)) if values else T(f"command.type.{kind_}"))) from None
    return value


def readable(text: str) -> str:
    """A tool's answer as the person reads it: the lines meant for the model about files left out, JSON in a block."""
    text = re.sub(re.escape(T("creations.kept", name="\0")).replace(re.escape("\0"), ".*?"), "", text or "").strip()
    if text[:1] in "{[" and text[-1:] in "}]" and text:
        try:
            return "```json\n" + json.dumps(json.loads(text), ensure_ascii=False, indent=2) + "\n```"
        except ValueError:
            pass
    return text
