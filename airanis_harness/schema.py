"""Tool schemas from plain Python functions.

    async def roll(sides: Annotated[int, "Number of faces"] = 6) -> str:
        '''Roll a die.'''

becomes the function schema a model understands:

    {"name": "roll", "description": "Roll a die.",
     "parameters": {"type": "object", "properties": {"sides": {"type": "integer", "description": "Number of faces",
                                                                "default": 6}}}}
"""
from __future__ import annotations

import inspect
import types
from typing import Annotated, Any, Callable, Literal, Union, get_args, get_origin, get_type_hints

_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", dict: "object", list: "array"}

# Parameters filled by the harness, never shown to the model.
RESERVED = ("self", "ctx")


def json_type(tp: Any) -> dict:
    origin = get_origin(tp)
    if origin is Annotated:
        base, *meta = get_args(tp)
        schema = json_type(base)
        description = next((m for m in meta if isinstance(m, str)), None)
        if description:
            schema["description"] = description
        return schema
    if origin in (Union, types.UnionType):
        args = [a for a in get_args(tp) if a is not type(None)]
        return json_type(args[0]) if len(args) == 1 else {}
    if origin is Literal:
        values = list(get_args(tp))
        return {"type": _JSON_TYPES.get(type(values[0]), "string"), "enum": values}
    if origin in (list, tuple, set, frozenset):
        args = get_args(tp)
        return {"type": "array", **({"items": json_type(args[0])} if args else {})}
    if origin is dict:
        return {"type": "object"}
    return {"type": _JSON_TYPES.get(tp, "string")}


def function_schema(fn: Callable, name: str | None = None, description: str | None = None) -> dict:
    hints = get_type_hints(fn, include_extras=True)
    properties: dict[str, dict] = {}
    required: list[str] = []
    for param in inspect.signature(fn).parameters.values():
        if param.name in RESERVED or param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        prop = json_type(hints.get(param.name, str))
        if param.default is param.empty:
            required.append(param.name)
        elif param.default is not None:
            prop["default"] = param.default
        properties[param.name] = prop
    doc = inspect.getdoc(fn) or ""
    return {
        "name": name or fn.__name__,
        "description": description or " ".join(doc.split("\n\n")[0].split()),
        "parameters": {"type": "object", "properties": properties, **({"required": required} if required else {})},
    }


async def invoke(fn: Callable, args: dict, **reserved: Any) -> Any:
    """Call `fn` with the arguments it accepts; unknown arguments from the model are dropped."""
    params = inspect.signature(fn).parameters
    accepts_any = any(p.kind == p.VAR_KEYWORD for p in params.values())
    kwargs = {k: v for k, v in (args or {}).items() if k not in RESERVED and (accepts_any or k in params)}
    kwargs.update({k: v for k, v in reserved.items() if k in params})
    result = fn(**kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result


def tool(fn: Callable | None = None, *, name: str | None = None, description: str | None = None,
         readonly: bool | None = None, confirm: bool | None = None, text: str | None = None,
         needs: list[str] | None = None, takes: list[str] | None = None):
    """Mark an Extension method (or an McpService method) as a tool. readonly=True: it only reads (never needs a
    confirmation); confirm=True: it acts outside (sends, deletes, buys…), so the action mode asks first. Both are
    MCP tool annotations (readOnlyHint, destructiveHint).

    For the "/" commands of the apps (commands.py): text: the parameter that receives what the person writes ("": none);
    needs, takes: the kinds of file it cannot do without, and those it can use (image, sound, video, document)."""
    def mark(f: Callable) -> Callable:
        f.__airanis_tool__ = {"name": name or f.__name__, "description": description, "readonly": readonly,
                              "confirm": confirm,
                              "input": {k: v for k, v in (("text", text), ("needs", needs), ("takes", takes)) if v is not None}}
        return f
    return mark(fn) if fn is not None else mark


def annotations(meta: dict) -> dict:
    """MCP annotations of a tool from its @tool flags."""
    out = {}
    if meta.get("readonly") is not None:
        out["readOnlyHint"] = bool(meta["readonly"])
    if meta.get("confirm") is not None:
        out["destructiveHint"] = bool(meta["confirm"])
    return out


def marked_tools(obj: Any) -> dict[str, tuple[Callable, dict]]:
    """Bound @tool methods of `obj`: tool name -> (method, schema)."""
    found = {}
    for attr in dir(type(obj)):
        raw = getattr(type(obj), attr, None)
        meta = getattr(raw, "__airanis_tool__", None)
        if meta is None:
            continue
        bound = getattr(obj, attr)
        schema = function_schema(raw, meta["name"], meta["description"])
        if annotations(meta):
            schema["annotations"] = annotations(meta)
        if meta.get("input"):
            schema["input"] = meta["input"]
        found[meta["name"]] = (bound, schema)
    return found
