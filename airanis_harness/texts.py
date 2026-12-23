"""Every text the harness sends to a model, kept outside the code in texts/<lang>.toml.

A key is looked up in, from strongest to weakest: the files of [texts] dirs (yours), the texts/ folders that
extensions add with T.add(), the shipped texts/<lang>.toml, then the shipped texts/en.toml.
Language: [texts] lang in harness.toml or AIRANIS_LANG (default "en").
Placeholders use $name (string.Template), so braces in prompts need no escaping.

    from airanis_harness.texts import T
    T("memory.context", items="- likes tea")
    T.get("groups.clock.hint")           # None when no text is defined for that key

Tool groups and tools can be renamed and re-described without touching code (MCP servers included):
    [groups.<group>]        label, description, hint, refusal, request (a regular expression)
    [tools.<group>.<tool>]  description, and params.<name> for each parameter
"""
from __future__ import annotations

import os
import tomllib
from pathlib import Path
from string import Template


def _flatten(data: dict, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in data.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            out.update(_flatten(value, name + "."))
        else:
            out[name] = str(value)
    return out


SHIPPED = Path(__file__).parent / "texts"


class Texts:
    def __init__(self, lang: str | None = None, dirs: list[str] | None = None):
        self.extra: list[Path] = []
        self.configure(lang, dirs)

    def configure(self, lang: str | None = None, dirs: list[str] | None = None) -> None:
        self.lang = lang or os.environ.get("AIRANIS_LANG", "") or "en"
        self.dirs = [Path(d) for d in (dirs or [])]
        self.reload()

    def add(self, folder: Path | str) -> None:
        """An extension's own texts/ folder (en.toml, fr.toml…), weaker than the user's files."""
        if Path(folder) not in self.extra:
            self.extra.append(Path(folder))
            self.reload()

    def reload(self) -> None:
        self.texts: dict[str, str] = {}
        for folder in [SHIPPED, *self.extra, *self.dirs]:
            for name in dict.fromkeys(["en", self.lang]):
                f = folder / f"{name}.toml"
                if f.is_file():
                    self.texts.update(_flatten(tomllib.loads(f.read_text(encoding="utf-8"))))

    def get(self, key: str, **values) -> str | None:
        text = self.texts.get(key)
        return None if text is None else Template(text).safe_substitute(values)

    def __call__(self, key: str, **values) -> str:
        text = self.get(key, **values)
        if text is None:
            raise KeyError(f"no text for {key!r} in prompts ({self.lang})")
        return text


T = Texts()


def group_text(group: str, field: str, default: str = "") -> str:
    """label, description, hint, refusal or request of a tool group: the texts file wins over the code."""
    return T.get(f"groups.{group}.{field}") or default


def localize_tool(group: str, schema: dict) -> dict:
    """A tool schema with the description and parameter descriptions of the texts file, when it has any."""
    base = f"tools.{group}.{schema.get('name', '')}"
    description = T.get(f"{base}.description")
    params = schema.get("parameters") or {}
    props = dict(params.get("properties") or {})
    changed = False
    for name, prop in props.items():
        text = T.get(f"{base}.params.{name}")
        if text and isinstance(prop, dict):
            props[name] = {**prop, "description": text}
            changed = True
    if not description and not changed:
        return schema
    out = {**schema, "parameters": {**params, "properties": props}} if changed else dict(schema)
    if description:
        out["description"] = description
    return out
