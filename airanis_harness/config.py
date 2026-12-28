"""Configuration: harness.toml (path in AIRANIS_CONFIG), then environment variables, which win.

See harness.example.toml for every key.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class McpGroupConfig:
    name: str
    url: str
    label: str = ""
    description: str = ""
    transport: str = ""                  # "sse" or "http"; guessed from the URL when empty
    headers: dict = field(default_factory=dict)
    token_env: str = ""                  # environment variable holding a bearer token for this server
    profiles: list[str] = field(default_factory=lambda: ["user"])
    anonymous: bool = False
    hint: str = ""
    category: str = ""                   # where the apps file the group (see Extension.category)
    examples: list = field(default_factory=list)   # sentences to try, shown in the apps' help (see help.py)
    discreet: bool = False               # what it makes stays hidden in the apps' Creations until asked for (creations.py)
    collections: str = ""                # keeps collections of pictures: the name of their tab in the apps (collections.py)
    collections_fixed: bool = False      # its own ones, only looked at: the apps put nothing in them, take nothing out
    collections_mention: str = ""        # e.g. "lamp": "#lamp:" and two letters list its things while a message is typed
    mentions: list[str] = field(default_factory=list)   # e.g. ["lamp"]: "#lamp:" lists its things while a message is typed (mentions.py)
    data: bool = False                   # may keep documents and a memory, under its name, for the caller (mcp_data.py)


class MissingToken(ValueError):
    """No bearer token: anyone reaching the harness could act as anyone."""


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8760
    token: str = ""                      # bearer token required to act as a named user; the harness does not start without one
    llm_provider: str = "ollama"
    llm_url: str = "http://127.0.0.1:11434"
    llm_model: str = "gemma3:12b"
    llm_models: list[str] = field(default_factory=list)   # other models clients may ask for
    llm_options: dict = field(default_factory=lambda: {"num_ctx": 16384})
    system_prompt: str = ""
    max_rounds: int = 8                  # model turns per chat request (each tool round is one turn)
    compress_at: int = -1                # estimated tokens before old messages are summarised; -1: 60 % of num_ctx, 0: never
    keep_recent: int = 8                 # messages always sent word for word (compress.py)
    background: list[str] = field(default_factory=lambda: ["scheduler", "agent"])   # provenances that wait (priority.py)
    calm_seconds: float = 20.0
    tool_timeout: float = 120.0
    memory_url: str = ""                 # Airanis Memory; empty = no memory
    memory_token: str = ""               # its service token
    memory_results: int = 5
    memory_consider: bool = False        # after each answer, the memory service decides what to remember (/consider)
    store_url: str = ""                  # Airanis Store, for the built-in tasks and calendar; empty = none
    store_token: str = ""
    store_user_header: str = "X-Airanis-User"
    jobs: dict = field(default_factory=dict)  # [jobs]: file, keep_hours, follow_seconds, follow_hours (see jobs.py)
    voice: dict = field(default_factory=dict)  # [voice]: server-side speech (see voice.py)
    assistant: dict = field(default_factory=dict)  # [assistant] file: the assistant's personalities (personas.py)
    help: dict = field(default_factory=dict)   # [help]: file, model (see help.py)
    commands: dict = field(default_factory=dict)   # [commands]: profiles, hidden (see commands.py)
    routing: dict = field(default_factory=dict)  # [routing]: semantic routing of tool groups (see routing.py)
    research: dict = field(default_factory=dict)  # [research]: deep research (see research.py)
    usage: dict = field(default_factory=dict)  # [usage]: enabled, file, keep_days, prices, limits (see usage.py)
    location: dict = field(default_factory=dict)  # [location]: reverse_url, timeout (see loop.Places)
    cloud: dict = field(default_factory=dict)  # [cloud]: third-party model behind the anonymizer (llm.AnonymizedProvider)
    anonymize: dict = field(default_factory=dict)  # [anonymize]: model, names, passes, fail_closed, images (anonymize/)
    mcp_data: dict = field(default_factory=dict)  # [mcp_data]: url (this harness, as MCP servers reach it), key_file
    settings: dict = field(default_factory=dict)  # [settings]: enabled, file; what administrators set from the apps (settings.py)
    connections: dict = field(default_factory=dict)  # [connections]: MCP servers people add from the apps (connections.py)
    extensions: list[str] = field(default_factory=list)
    extensions_path: list[str] = field(default_factory=list)
    extension_settings: dict = field(default_factory=dict)
    mcp: dict[str, McpGroupConfig] = field(default_factory=dict)
    lang: str = "en"                     # language of the texts sent to the model (texts/<lang>.toml)
    texts_dirs: list[str] = field(default_factory=list)   # your own texts folders, stronger than the shipped ones


def _split(value: str) -> list[str]:
    return [v.strip() for v in value.replace(os.pathsep, ",").split(",") if v.strip()]


def load(path: str | None = None, env: dict | None = None) -> Config:
    env = os.environ if env is None else env
    path = path or env.get("AIRANIS_CONFIG", "harness.toml")
    data = tomllib.loads(Path(path).read_text()) if Path(path).is_file() else {}
    server, llm, chat = data.get("server", {}), data.get("llm", {}), data.get("chat", {})
    memory, ext, texts = data.get("memory", {}), data.get("extensions", {}), data.get("texts", {})
    store = data.get("store", {})
    cfg = Config(
        host=server.get("host", Config.host),
        port=int(server.get("port", Config.port)),
        token=env.get(server.get("token_env", "AIRANIS_TOKEN"), ""),
        llm_provider=llm.get("provider", Config.llm_provider),
        llm_url=llm.get("url", Config.llm_url),
        llm_model=llm.get("model", Config.llm_model),
        llm_models=list(llm.get("models", [])),
        llm_options=dict(llm.get("options", {"num_ctx": 16384})),
        system_prompt=chat.get("system_prompt", ""),
        max_rounds=int(chat.get("max_rounds", Config.max_rounds)),
        compress_at=int(chat.get("compress_at", Config.compress_at)),
        keep_recent=int(chat.get("keep_recent", Config.keep_recent)),
        background=list(chat.get("background", ["scheduler", "agent"])),
        calm_seconds=float(chat.get("calm_seconds", 20.0)),
        tool_timeout=float(chat.get("tool_timeout", Config.tool_timeout)),
        memory_url=memory.get("url", ""),
        memory_token=env.get(memory.get("token_env", "AIRANIS_MEMORY_TOKEN"), "").strip(),
        memory_results=int(memory.get("results", Config.memory_results)),
        memory_consider=bool(memory.get("consider", False)),
        jobs=dict(data.get("jobs", {})),
        voice=dict(data.get("voice", {})),
        assistant=dict(data.get("assistant", {})),
        help=dict(data.get("help", {})),
        commands=dict(data.get("commands", {})),
        routing=dict(data.get("routing", {})),
        research=dict(data.get("research", {})),
        usage=dict(data.get("usage", {})),
        cloud=dict(data.get("cloud", {})),
        location=dict(data.get("location", {})),
        anonymize=dict(data.get("anonymize", {})),
        mcp_data=dict(data.get("mcp_data", {})),
        connections=dict(data.get("connections", {})),
        settings=dict(data.get("settings", {})),
        store_url=store.get("url", ""),
        store_token=env.get(store.get("token_env", "AIRANIS_STORE_TOKEN"), ""),
        store_user_header=store.get("user_header", Config.store_user_header),
        extensions=list(ext.get("enabled", [])),
        extensions_path=list(ext.get("path", [])),
        extension_settings={k: v for k, v in ext.items() if isinstance(v, dict)},
        lang=texts.get("lang", Config.lang),
        texts_dirs=list(texts.get("dirs", [])),
    )
    for name, group in data.get("mcp", {}).items():
        cfg.mcp[name] = McpGroupConfig(name=name, **group)
    overrides = {
        "AIRANIS_HOST": ("host", str), "AIRANIS_PORT": ("port", int),
        "AIRANIS_LLM_PROVIDER": ("llm_provider", str), "AIRANIS_LLM_URL": ("llm_url", str),
        "AIRANIS_LLM_MODEL": ("llm_model", str), "AIRANIS_MEMORY_URL": ("memory_url", str),
        "AIRANIS_STORE_URL": ("store_url", str),
        "AIRANIS_EXTENSIONS": ("extensions", _split), "AIRANIS_EXTENSIONS_PATH": ("extensions_path", _split),
        "AIRANIS_LANG": ("lang", str), "AIRANIS_TEXTS_DIRS": ("texts_dirs", _split),
    }
    for key, (attr, cast) in overrides.items():
        if env.get(key):
            setattr(cfg, attr, cast(env[key]))
    return cfg
