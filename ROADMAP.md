# Roadmap

Airanis Harness grows out of a private assistant that runs a household's chat, voice and tools on its own hardware.
Its generic parts are being moved here step by step.

## Done from the original harness

Tasks, calendar, notes, scheduled tasks, reminders, documents and long reading, deep research with sources,
artefacts, agent tasks (action mode), work in progress, server voice, memory decisions (`[memory] consider`),
semantic routing (`routing.py`).

## Optional third-party model providers

The harness runs on a local model by default and will keep doing so. For people without a GPU, an optional
provider will let it use an external API instead of, or next to, Ollama:

- any **OpenAI-compatible API** (OpenAI, and the many services and local servers speaking the same protocol);
- the **Claude API** (Anthropic).

Rules: disabled by default; the user brings their own key; the harness logs a warning at startup, and clients are
told (`/health`) that conversations leave the machine. Adding one is a `Provider` subclass in `llm.py`.

Done: OpenAI-compatible APIs (`provider = "openai"`), and a third-party model **behind the anonymizer** for the
requests that ask for it, next to the local one ([docs/anonymize.md](docs/anonymize.md)); the Claude API's own
provider (`provider = "anthropic"`); a third-party API chosen in the apps. Next: the phone's anonymizer in the
Android app's local mode.

## Later

- Images, audio and speech as MCP servers.
- A web client.
