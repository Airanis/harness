# Airanis Harness

A self-hosted chat backend: it gives a **local model** (Ollama) **tools** and **memory**, and streams the answers
to your apps. Your conversations, your data and your models stay on your own machine.

- **Tools from MCP servers** (SSE or streamable HTTP), grouped and enabled per request.
- **Extensions**: small Python modules for tools that need the caller's identity or the harness's own services.
- **Memory** through [Airanis Memory](https://github.com/Airanis/memory): relevant memories are added to the prompt,
  and the model can remember or recall on demand. A group (a family, a team) can share a memory: `shared` in the
  request, membership checked by the gateway.
- **Accounts and profiles**: a gateway in front of the harness says who is talking (and with which profile, e.g.
  `child`); each tool group says who may use it.
- **OpenAI-compatible passthrough** (`/v1/chat/completions`) so other apps can share the same local model.
- **Optional third-party model behind an anonymizer** (off by default): names, numbers and places replaced by tokens before anything leaves, tools still run here ([docs/anonymize.md](docs/anonymize.md)).
- **Artifacts**: pages, small apps and diagrams the assistant makes, kept with their versions and changed with it;
  optionally published as pages on your own domain, behind your sign-in, guests included ([docs/publishing.md](docs/publishing.md)).
- **No telemetry.** Nothing about conversations is logged.

Part of [Airanis](https://github.com/Airanis): self-hosted AI you control.

## Quick start

```sh
pip install -r requirements.txt
cp harness.example.toml harness.toml          # set [llm] url and model (docs/local-model.md)
export AIRANIS_TOKEN=$(openssl rand -hex 32)  # required, shared with the gateway
python examples/dice_mcp.py &                 # an example MCP server on :8401
python -m airanis_harness                     # the harness on :8760
```

```sh
curl -N localhost:8760/chat -H "Authorization: Bearer $AIRANIS_TOKEN" -H 'X-Airanis-User: me' -H 'Content-Type: application/json' \
  -d '{"messages": [{"role": "user", "content": "Roll two dice. What time is it in Tokyo?"}], "tools": ["dice"]}'
```

```
{"status": "tool", "text": "dice.roll"}
{"status": "tool", "text": "clock.now"}
{"message": {"content": "You rolled 3 and 5 (total 8); it is 04:17 in Tokyo."}, "done": false}
{"done": true, "tools_used": ["dice", "clock"], "usage": {"prompt": 529, "output": 69}}
```

The clock group was not requested: its extension activates itself when the user asks for the time.

No model yet? [docs/local-model.md](docs/local-model.md) shows the minimum: which model for which hardware,
installing Ollama, the settings.

With Docker: the ready-made image `ghcr.io/airanis/harness:0.4` (amd64, arm64), or your own build,
`docker compose -f docker-compose.example.yml up --build` (see the file for Ollama on the host).
The container runs without root, as user 10001: the folders mounted for its data must belong to it
(`sudo chown -R 10001:10001 data`), also once when coming from an image that ran as root (0.2 and before).

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness, model, provider, whether it is local. |
| GET | `/models` | Models clients may ask for. |
| GET | `/tools` | Tool groups the caller may use, with their tools. |
| POST | `/tool_call` | Run one tool directly, without the model (token required): `{"group", "tool", "arguments", "files", "source"}` → `{"text", "widgets"}`; `source` (`"miniapp:<id>"`) counts the call for that mini-app in `/usage`; `files` (`{name, type, data}`, base64, 5 at most) reach the tool as in a chat. |
| GET | `/commands` | The tools the caller may run with "/" (see [Commands](#commands)): `{"items": [{id, name, title, description, group, text, needs, takes, options}]}`. |
| POST | `/ask` | One question whose answer is a widget (a block of a mini-app): `{"prompt", "tools", "widget", "title", "source"}` → `{"text", "widgets"}`. |
| POST | `/miniapps/<id>/night` | The blocks of a mini-app to work out at night for the caller (`{"blocks"}`, settings already put in; none: forgotten) → what was worked out: `{"blocks": {id: {"at", "widgets"}}, "next"}` (extension `miniapps`). |
| POST | `/miniapps/layout` | The screen of a mini-app composed by the model: `{"app", "label", "prompt", "tools", "settings", "regenerate"}` → `{"config", "key", "edited"}` (extension `miniapps`). |
| POST | `/extract` | The text of a file sent as the body (`X-Airanis-Filename`): PDF (page marks), Word, OpenDocument, PowerPoint, EPUB, text → `{"text", "scanned", "characters"}`; for clients that cannot read them (the web app). Nothing kept. |
| POST | `/chat` | Chat with tools and memory, streamed as NDJSON (see `airanis_harness/loop.py`). |
| POST | `/v1/chat/completions` | OpenAI-compatible passthrough to the model (token required). |
| POST | `/anonymize/preview` | A text as it would leave for the third-party model (`[cloud]` only). |
| GET | `/v1/models` | OpenAI-compatible model list (token required). |
| GET, DELETE | `/jobs` | The caller's work in progress (see below); `DELETE ?id=` forgets one, without `id` all finished. |
| GET | `/assistant` | The caller's personality: the assistant's name and voice for them (see below). |
| GET, PUT | `/assistant/config` | The personalities (administrators). |
| GET | `/assistant/presets` | Ready-made instructions (texts `[presets.*]`): personal organisation, family, homework. |
| POST | `/creations` | A file made for a person (multipart `file`, `title`, `source`); `vault=true` puts it in their vault. |
| GET | `/help` | What the assistant can do for the caller: tool groups and sentences to try (see below). |
| POST, GET | `/agent/tasks` | Action mode (extension `airanis_harness.builtin.agent`, see below). |
| GET | `/voice` | Server speech offered to the apps: `stt`, `tts`, `voices`, `default_voice`. |
| GET | `/usage` | The caller's usage over `days` (30): answers, tokens, time, time to the first word, by day, model, project, provenance, mini-app; each tool call (calls, failures, mean and p95 time, last use) and the groups never called; `everyone=true` (admins) adds accounts. |
| POST | `/voice/transcribe` | Audio file (multipart `file`) → `{"text"}`, and `speaker` when `speaker_url` is set. |
| POST | `/voice/speak` | `{"text", "voice", "speed"}` → audio. |

`/chat` body: `messages` (OpenAI/Ollama style), `tools` (group names), `memories` (memory names), `shared` (memories
a group shares, written only when the person asks to remember something for the group), and optionally
`model`, `images` (base64, attached to the last user message), `files` (whole files of the conversation a tool may
need, e.g. an Office document to edit: `{name, type, data}` in base64; never shown to the model, given to MCP tools
that have a `files` parameter, as `images` is to those with `images_base64`), `think`, `temperature`, `max_tokens`,
`conversation` (the app's conversation id, kept with the work it starts), `turn` (an id for this answer, see
Turns), `research` (deep research), `routing` (false: no semantic routing) and `assistant` (the voice assistant's
name: the model is asked for short answers that read well aloud, `texts` key `voice.hint`).

### Identity

A token is required (`AIRANIS_TOKEN`): the harness does not start without one. A caller with `Authorization: Bearer <token>` may then name the person it acts for
with `X-Airanis-User` and `X-Airanis-Profile` (and `X-Airanis-Groups`, comma-separated); usually a gateway does this after logging the person in. Callers
without the token are anonymous and only reach groups marked `anonymous`; their identity headers are ignored.

## Who and where

The model is told the person's name (the gateway's `X-Airanis-User-Name`), so a calendar entry "[Name] …" that is
theirs reads as theirs, and where they are: the apps send `location` with each message (`{lat, lon, accuracy,
label, source}`: the phone's position, or the usual place set in their settings). With `[location] reverse_url` (a
Nominatim-compatible server), coordinates get a place name; it is never waited for more than `timeout` seconds. The
location is not sent to a third-party model.

## Writing an extension

```python
from typing import Annotated
from airanis_harness import Context, Extension, tool

class Quotes(Extension):
    group = "quotes"
    label = "Quotes"
    description = "Quotes kept for each user."

    def setup(self, host):            # host.config = [extensions.quotes] of harness.toml
        self.quotes = {}

    @tool
    def add_quote(self, ctx: Context, text: Annotated[str, "The quote"]) -> str:
        """Keep a quote."""
        self.quotes.setdefault(ctx.user_id, []).append(text)
        return "Kept."

EXTENSION = Quotes()
```

Tool schemas come from the type hints and the docstring's first paragraph. `ctx` (who is calling) is filled by
the harness and never shown to the model. An extension can also set `profiles`, `anonymous`, `hint` (added to the
system prompt when the group is active), `request_re` (activate the group from the message), `router` (extra HTTP
routes) and `background()` (long-running tasks). Full example: [`examples/clock_extension.py`](examples/clock_extension.py).

Enable it with `[extensions] enabled = ["quotes"]` and `path = ["/where/it/lives"]`.

## Tasks and calendar

Two extensions ship with the harness and keep their data in Airanis Store (`[store] url`), as the "task" and
"event" documents the apps show and edit offline:

- `airanis_harness.builtin.tasks`: a plain to-do list (title, done), tools `tasks_*`;
- `airanis_harness.builtin.notes`: the user's notes (free text, an optional title), the "note" documents of the
  apps' Notes screen, tools `notes_*` (list and search, read, add, edit or append, delete);
- `airanis_harness.builtin.documents`: documents kept in memory ("keep this plan", "show me my licence"): the photo
  or the PDF just sent is read by the model (it must read images) and kept by the memory service with its title, a
  description found by meaning and the fields read on it; showing one draws a gallery whose files the app loads
  through the gateway (`file_url`, default `/api/memory/memories/{memory}/items/{id}/file`); needs `[memory]`;
- `airanis_harness.builtin.phone`: actions on the phone in use (open an app, timer, flashlight, volume, a call or
  a text made ready, directions, a settings panel, the camera, a home screen widget made of ready blocks: tasks,
  calendar, reminders, a note, weather, a countdown, text, buttons); the tool returns `{"airanis_device": {...}}`, the
  harness sends it as a `device` event and only the Android app runs it; children get timer, flashlight and volume;
- `airanis_harness.builtin.speakers`: who speaks to the server voice (`[voice] speaker_url`): learn a voice from the
  last thing said, list the voices, forget one;
- `airanis_harness.builtin.workdoc`: the work document of a project, one Markdown document the assistant keeps up to
  date (`workdoc_read`, `workdoc_write_section`, `workdoc_append`, `workdoc_replace_all`), offered by itself when the
  app sends the conversation's `project`; each change keeps the previous content (`workdoc_version`, the last 30), and
  the apps read, edit and restore the same entities;
- `airanis_harness.builtin.calendar`: events and series (iCalendar RRULE, same local time across daylight
  saving changes), availability and free slots, tools `calendar_*`. It can **import** an external calendar from
  its iCalendar link (Proton, Google, Nextcloud…: read-only events, refreshed every few minutes) and **export**
  the account's own events as a feed that external calendars subscribe to (`/calendar/export/<token>.ics`, to make
  public in the gateway). An opt-in `[[extensions.calendar.caldav]]` calendar collection also receives creates,
  changes and deletes made in Airanis (use an app password kept in environment variables); a remote failure leaves
  the local event intact. The apps read `/calendar/occurrences?start=&end=` for series already expanded.

- `airanis_harness.builtin.reminders`: reminders at a time ("remind me tomorrow at 8…"), a notification or an alarm
  that rings until stopped, tools `reminders_*`. They are "reminder" documents: the apps set a phone alarm for each,
  so they ring even offline (the store pushes a silent sync when one is written).

Settings are documented at the top of `airanis_harness/builtin/calendar.py` and in `harness.example.toml`; texts in
`airanis_harness/builtin/texts/`.

## Notifications

When a scheduled task has run, or an action finishes, fails or waits for a confirmation, the harness writes a
"notification" document for the person (`airanis_harness.entities.notify`). Airanis Store pushes it to their
devices (Web Push, UnifiedPush on Android) and the apps also pick it up when they sync.

## Connectors

`airanis_harness.builtin.connectors`: where things can be sent ("print the shopping list", "show this on the living
room tablet", "send the chords to the looper"). One list, tools `connectors_list` and `send_to`, and two routes for
the apps' "Send to…" (`GET /connectors`, `POST /connectors/send`):

- **On the server**: the network printer (IPP Everywhere / AirPrint, found by mDNS or given by its address, no CUPS:
  `printer = true`, `printer_url`, `printer_name`) and your own: subclass `connectors.Connector` (`id`, `label`,
  `accepts`, `async send(ctx, item)`) and call `connectors.register(...)` from an extension module.
- **On the devices**: each Airanis app declares itself (a `device` document: name, shared screen or not, the
  connectors its app registered, such as a USB pedal or an audio interface). Sending there writes a `delivery`
  document; the store pushes a silent sync and the device shows it, reads it aloud, or hands it to its connector.

```toml
[extensions]
enabled = ["airanis_harness.builtin.connectors"]

[extensions.connectors]
printer = true                    # look for a printer on the local network (the harness needs the LAN's multicast)
# printer_url = "ipp://192.168.1.20/ipp/print"
# printer_name = "Smart Tank"     # when there are several
```

## Texts and languages

Nothing the model reads is written in the code: the system prompt, the memory preamble, error messages for
tools, and the label, description, hint, refusal and trigger expression of every tool group live in
`airanis_harness/texts/<lang>.toml` (English, French, German, Spanish and Italian ship). Choose the language with `[texts] lang` (or
`AIRANIS_LANG`), and put your own files in `[texts] dirs` to change any of them without forking:

```toml
# /etc/airanis/texts/en.toml
system = "You are the assistant of the Smith household. Answer briefly."

[groups.dice]                    # works for MCP servers and extensions alike
description = "Roll dice for board games."
request = "\\b(dice|roll)\\b"    # this group is offered by itself when the last message matches

[tools.dice.roll]
description = "Roll one or more dice."
params.sides = "Number of faces"
```

An extension can ship its own `texts/` folder and register it with `T.add(folder)` (`from airanis_harness.texts
import T`); the user's files still win.

## Groups of people: an example

Airanis knows three profiles (`admin`, `user`, `child`) and generic groups of people, declared in Airanis Store
(`[groups.<name>] members = [...]`). What a group means is up to you. A family might declare:

```toml
[groups.parents]
members = ["alice", "bob"]
[groups.kids]
members = ["carol", "dan"]
[groups.family]
members = ["alice", "bob", "carol", "dan"]
```

then share a holiday project with `group:family`, open the shopping list to it, give `carol` and `dan` the
`child` profile in the gateway, and write a messaging extension that resolves "send a message to the kids" to the
members of `kids`. None of these names are built in.

## Work in progress

Every tool call of a signed-in person is recorded (`[jobs]`, file `data/jobs.json`), with its group, label,
status, progress and result, and the conversation it came from: the apps show them in "Work in progress" and
`GET /jobs` returns them, running first. Long work does not block the chat: an MCP server answers at once with
`McpService.start_job(title, work)`, which runs `work(report)` in the background and adds a line
`[AIRANIS_JOB]{"id", "title"}` to the answer. The harness takes that line out and follows the job by calling the
same server's `job_status` tool (added to every `McpService`, hidden from the model) until it ends; MCP progress
notifications are shown too. Followed jobs survive a restart of the harness.

```python
@tool
async def make_video(self, prompt: str) -> str:
    """Makes a short video."""
    async def work(report):
        report(0.1, "rendering")
        ...
        return "https://…/video.mp4"
    return self.start_job("Video", work, "The video is on its way.")
```

The protocol is plain text, so a server that does not use `airanis_mcp` can speak it too: end the answer with
`[AIRANIS_JOB]{"id": "<its id>", "title": "…", "hours": 30}` ("hours" optional: how long to follow it) and offer a
`job_status` tool taking `{"job": "<id>"}` and answering `{"status": "running"|"done"|"failed"|"unknown",
"progress": 0..1, "message", "result"}` ("unknown" three times in a row: the job is given up).

Settings: `keep_hours` (finished jobs kept, 24), `follow_seconds` (between two `job_status` calls, 15),
`follow_hours` (give up after, 8), `per_user` (100), `results_pattern` (files listed as produced, found in the
results by this regular expression). `airanis_harness.jobs.Jobs` can also serve another harness on its own.

## Scheduled tasks

`airanis_harness.builtin.schedule` lets the assistant carry out an instruction on its own, once, every day, every
week, or when an event occurs (currently `calendar.created` and `calendar.updated`; for example, create a follow-up
task after a new appointment). Tasks are "scheduled_task" documents in the store
(the apps create and edit them too); each run uses all the person's tool groups, its answer is added to a
conversation (origin `scheduler`) and the run is recorded as a job. Tools `schedule_task`, `schedule_list`,
`schedule_pause`, `schedule_cancel`; `POST /schedule/run/<id>` runs one now. Settings: `timezone`,
`poll_seconds` (60), `model`.

## Mini-apps: at night, and screens composed by the model

`airanis_harness.builtin.miniapps` opens the store's mini-apps from the chat (`list_mini_apps`, `open_mini_app`), and
serves two things to the mini-apps described without code:

- **At night.** A block with `"refresh": "night"` is worked out by the server once a day at `night_time`: the app
  registers the blocks it shows (`POST /miniapps/<id>/night`, the person's settings already put in) and gets back
  what was worked out, so the screen opens on a fresh answer without waiting for the model. Each person's blocks run
  as them, after the conversations; a mini-app nobody opened for `keep_days` is forgotten ("miniapp_night"
  documents in the store).
- **Screens composed by the model.** A mini-app whose config has `"generate": {"prompt", "tools"}` and no blocks gets
  its screen from `POST /miniapps/layout`: the model writes it once from the description and the tools of those
  groups; `check_layout` keeps only what can run (tools that exist, their parameters and the required ones, known
  widgets, the settings used as `{param}`) and the model is asked once to correct the rest. The screen is kept in
  `layouts_dir/<id>.json` and given as it is until the description or the tools change; with `"edited": true` in that
  file it stays as written by hand. An administrator may ask for a new one (`regenerate`).

Settings: `night_time` ("04:30"), `timezone`, `keep_days` (14), `poll_seconds` (60), `model`, `layouts_dir`
("data/miniapp-layouts").

## Action mode

`airanis_harness.builtin.agent` reaches an objective on its own: the model plans a few steps, each step is a chat
turn with the person's tools, and any action that commits the person (send, delete, publish, buy…) waits for their
confirmation in the app (`POST /agent/tasks/<id>/confirm {"approve": true|false}`). A tool says it commits with the
MCP annotation `destructiveHint` (`@tool(confirm=True)` in an extension) and that it only reads with `readOnlyHint`
(`@tool(readonly=True)`); otherwise its name decides. A short report ends in a conversation of its own; each task
is also a job. Settings and the document format at the top of `airanis_harness/builtin/agent.py`.

## Help

`GET /help` lists the tool groups the caller may use, with sentences to try: from `examples` in `[mcp.<name>]`, from
`groups.<g>.examples` in the texts, from an extension's `examples`, or else written once by the model and kept until
the group's tools change. A server you add appears in the apps' help by itself.

## The assistant's personalities

An administrator gives the assistant a name, a voice and instructions for everyone, then for some people: rules
that target persons, groups of the identity provider (a family…) or profiles. The most precise matching rule wins
(person, then group, then profile) and replaces what it sets. The name and instructions go into the system message
of every chat; the apps take the name (wake word) and voice from `GET /assistant`. Stored in `[assistant] file`
(default `data/assistant.json`), edited in the apps (Settings › Assistant).

## Quick capture

`POST /chat` with `"capture": true`: one sentence to act on ("dentist Tuesday 3pm", "tell Mum I'm late"), not a
conversation. The harness adds the `[capture] hint` and the tool groups of `[assistant] capture_tools` (default
tasks, calendar, messages, schedule); the apps send it as a temporary chat, so nothing lands in the history.

## Messages and the vault

The `messages` extension lets the assistant write to the people of the household and read what they wrote (the
store's `/messages`, which applies who may write to whom). A tool or an MCP server gives a person a file with
`POST /creations` (shown in the apps' Library › Creations); with `vault=true` it goes to their vault, encrypted, even
when the vault is closed, and the apps show one vault tab per `source` (a studio's results in a "Studio" tab…).

Each creation a tool makes keeps its recipe (`creations.recipe`): the group, the tool, its arguments (without what
the harness fills: pictures, files, the person's words) and the person's message that asked for it, with
`"files": true` when it worked on pictures or files of the request (those are not kept). The apps offer to redo a
creation from it: run again as it was (not when it needed files), or ask again in a new or temporary chat.

## Widgets

A tool whose result is better seen than read returns a widget (`self.widget(type, data, title, text)` in
`airanis_mcp`): a table, a chart, figures, a list, a gallery of pictures or videos, points on a map, a guitar tablature (with chord names), a metronome that sounds on the phone, a tuner, a recorder whose takes go to tools, or Markdown. The harness takes
it out of what the model reads (the model gets the tool's short `text` and knows the widget is shown), streams it as
`{"widget": {id, type, title, data}}`, keeps it with the turn and returns it from `POST /tool_call`. The apps draw it
under the answer and in mini-apps' screens; a type an app does not know is shown as text. Types and their data:
`airanis_harness/widgets.py`. `POST /ask` asks the model for one widget (given the shape of its data, its JSON read
back, text when it cannot be): with `/tool_call`, what a mini-app described without code needs (`ask.py`).

## Long conversations, priority, lost connections

- **Compression** (`compress.py`): past `[chat] compress_at` estimated tokens (default 60 % of `num_ctx`), the oldest
  messages are summarised once by the model and the summary replaces them; the `keep_recent` latest stay word for
  word. The cut moves by steps of ten messages, so a summary serves several turns. Every client benefits.
- **Priority** (`priority.py`): requests whose provenance is in `[chat] background` (default scheduler, agent) wait
  until no conversation has been answered for `calm_seconds` (20) before each call to the model.
- **Turns** (`turns.py`): with a `turn` id in the /chat request, the answer runs on its own and is kept an hour;
  after a lost connection the client reads `GET /chat/turns/{id}` (`done`, `text`, `creations`, `widgets`, `sources`).
- **Memory decisions**: with `[memory] consider = true`, each exchange of a conversation that reads a memory goes to
  the memory service's `/consider`, which decides by itself whether something is worth remembering.
- **Memory token**: the memory service refuses calls without its token; give the harness the same `AIRANIS_MEMORY_TOKEN`
  (or the variable named by `[memory] token_env`).

## Semantic routing

With `[routing] enabled = true` (`routing.py`), the harness adds to the groups the client switched on those the
caller may use whose example sentences are close in meaning to the message (embeddings through an
Ollama-compatible `/api/embed`, e.g. bge-m3), unless sentences needing no tool are closer. Examples come from the
help, the group's description and `groups.<g>.routing` in the texts files; sentences needing no tool from
`routing.none`. `threshold` (0.55), `margin` (0.03), `exclude`; a client turns it off with `"routing": false`.
Only group names and scores are logged.

## Deep research

`"research": true` in a /chat request (`research.py`): the harness plans queries, searches, adds follow-up queries
on missing angles, lets the model choose the pages, reads them and streams a report whose claims link to their
numbered sources. It uses an MCP group that searches and reads (`[research] group`, default `web` with `search_web`
and `read_page`, as the Airanis web server has). Events: `{"status": "research", "text"}`, the usual message
fragments, then `{"sources": [{n, title, url}]}`.

## Voice

The apps' voice assistant listens and speaks with the phone's own engines, or with the server's (`[voice]`): any
OpenAI-compatible speech-to-text (`/v1/audio/transcriptions`: faster-whisper-server, Speaches…) and
text-to-speech (`/v1/audio/speech`: Kokoro-FastAPI, LocalAI…). A machine that sleeps can be woken first
(`wake_url`, then retries for `wait_seconds`). Settings at the top of `airanis_harness/voice.py`.

**Who speaks** (optional, `speaker_url`): while the server transcribes, the same audio goes to a voice recognition
service; the name found is given to the model with that message, so the assistant knows whether a parent or a child
is talking. `airanis_harness.builtin.speakers` learns a voice from what was just said ("remember my voice, I am
Lina"), lists and forgets them; with `speaker_household` the household shares one base that only admins change.
Recordings stay in memory for ten minutes, never on disk. The service API is described in `voice.py`.

## Settings from the apps
Administrators change these from the apps (Settings, This server), at once and without a restart: the default model, the
models people may choose, the context length, downloading a model (Ollama), who may use each tool group (nobody,
administrators, adults, children), and MCP servers for everyone. `harness.toml` stays the base: only what was changed is
kept, in `data/settings.json` (0600, with the tokens of the servers added), and it wins over `harness.toml` and the
environment. "Back to the file" forgets it. `[settings] enabled = false` turns all this off.

The model server's address and keys, the memory, the store and the extensions stay in `harness.toml`. Turning a group off
hides it from the assistant and the mini-apps; the person's data stays. An MCP server added here is trusted like those of
`harness.toml`: it gets the files of the conversation when its tools ask for them. Ollama's `-cloud` models are refused: they
run on Ollama's servers.

| Method | Path | Purpose |
|---|---|---|
| GET, PUT, DELETE | `/admin/models` | The models; `{"default", "offered", "context"}`; back to the file. |
| POST, DELETE | `/admin/models/pull` | Download a model, `{"name"}`; stop. The progress is in `GET /admin/models`. |
| GET, POST | `/admin/tools` | Every group; add an MCP server, `{"url", "label", "token", "profiles"}`. |
| PUT, DELETE | `/admin/tools/{group}` | `{"profiles": []}`; back to the file, or remove a server added here. |

For the `admin` profile only. Limits and quotas are the gateway's.

## Connections
With `[connections] enabled = true`, a person adds MCP servers from the apps' settings, for themselves only: a public
address, with a key, open, or behind a sign-in (OAuth with PKCE and dynamic registration, as MCP describes it; an application
id can be given for services that do not register clients). `public_url` is where the sign-in page comes back: a route of
the gateway open without sign-in (gateway.example.toml, `[routes.connections]`).

Such a server is not trusted like yours. It only gets the arguments the model writes, never the files of the conversation,
the person's key or a data grant; what it answers cannot make the apps act nor keep files; children have none. The harness
calls public addresses only, except for the profiles in `private_addresses`. Tokens are in `file` (0600, not encrypted):
protect it like your `.env`. What the model writes to it holds the real names, with a third-party model too.

| Method | Path | Purpose |
|---|---|---|
| GET, POST | `/connections` | The caller's own; add one: `{"url", "label", "token" or "client_id", "client_secret"}` → its state, and `authorize`, the page to open, when it wants a sign-in. |
| POST | `/connections/{id}/connect` | Try or sign in again. |
| DELETE | `/connections/{id}` | Forget it and its tokens. |
| GET | `/connections/callback` | The browser, back from the sign-in. |

## Commands

Typing "/" in the apps lists the tools; the one chosen runs at once, without the model:

    /edit-image remove the pole
    /weather Lyon days=3

The text goes to the tool's main parameter, `option=value` to the others, and the files are those attached to the message, else the
latest one of the conversation that suits. A tool of your own server says what it expects:

```python
@tool(text="instruction", needs=["image"])        # kinds: image, sound, video, document; takes=[…]: what it can do without
def edit_image(self, instruction: str, images_base64: list | None = None) -> str:
```

(any other MCP server: `_meta` `{"airanis/input": {"text", "needs", "takes"}}` on the tool). Undeclared, it is guessed from the
parameters. Names and titles can be changed in a texts file: `[tools.<group>.<tool>]` `command`, `title`. Settings:
`[commands] profiles` (default admin and user: no child profile, whose requests keep going through the model) and `hidden`.
The apps send `POST /chat` with `command` ("group.tool") and `creations` (ids of the person's files): the same events as an answer.

## MCP servers that keep data

A server allowed to (`data = true` in its `[mcp.<name>]`) keeps documents and a memory with no database of its own.
Its tools declare an `airanis_data` parameter, which the harness fills (the model never sees it) with a signed grant:
who is calling, their profile and groups, the server's name, for an hour. The server hands it back to the harness's
`/mcp-data` routes (`airanis_mcp.Data` does it):

| Method | Path | |
|---|---|---|
| GET | `/mcp-data/whoami` | the person, profile and groups of the grant |
| GET, PUT, DELETE | `/mcp-data/entities/{kind}[/{id}]` | documents of the store, kind `mcp.<server>.<kind>` |
| POST | `/mcp-data/memory/search`, `/mcp-data/memory/store` | the server's memory of the person |
| GET, DELETE | `/mcp-data/memory/items[/{id}]` | its content |

`?group=family`: the data of a group the person belongs to instead (documents of the store's account
`space:group.family`), shared by its members. A server never reaches another server's data nor another person's: both
come from the signed grant. `[mcp_data] url`: the harness as the servers reach it (default `http://127.0.0.1:<port>`);
`key_file`: the signing key (`data/mcp-grant.key`, made at first start).

### Asking the device for a picture or a barcode

A tool that needs one answers `McpService.ask("barcode" | "photo", prompt, text)`. The chat stream then carries
`{"ask": {"kind", "prompt"}}`, the model says in a sentence what to scan or photograph, and the app opens its scanner or
camera after the answer; the code or the picture comes in the person's next message.

## Writing an MCP server

`airanis_mcp.McpService` turns a class into an MCP server, with the same `@tool` methods:

```python
from airanis_mcp import McpService, tool

class Dice(McpService):
    name = "dice"
    port = 8401

    @tool
    def roll(self, sides: int = 6) -> str:
        """Roll one die."""
        ...

Dice().run()
```

Host, port, transport and token come from the class or from `DICE_MCP_HOST`, `DICE_MCP_PORT`,
`DICE_MCP_TRANSPORT` (`sse` or `http`) and `DICE_MCP_TOKEN`; `DICE_MCP_MAX_MB` is the largest call accepted, files
included (160). Every server answers `GET /health`. Full example:
[`examples/dice_mcp.py`](examples/dice_mcp.py).

What a server gets from the harness, with nothing more to write:

- **Files in**: a `files` parameter (hidden from the model) receives the conversation's whole files, `{name, type,
  data}` in base64: those the app sends (sounds, videos, Office documents; the Android app keeps a conversation's
  files and sends them again, so "now add a fade" works on the earlier sound) and those the tools made. Likewise
  `images_base64`, `airanis_user` (a stable key of the person), `airanis_conversation`, and `airanis_said`: the
  person's last message word for word, for what must come from them and never from the model (a consent they state).
- **Files out**: `self.file(data, name, type, title)` in the answer: the person's Creations, shown under the answer
  (the app plays a sound there), handed to the next tool.
- **Long jobs**: `self.start_job(title, work, answer)`; files in the result become Creations when it ends.
- **Data**: `data = true` and an `airanis_data` parameter (see "MCP servers that keep data").
- **Device**: `self.ask("photo" | "barcode", ...)`.
- **Texts**: descriptions in English in the code; another language in a `texts/<lang>.toml` of your own
  (`[groups.<name>]` with `label`, `description`, `hint`, `routing`; `[tools.<name>.<tool>]`), added to `[texts] dirs`.

**Your own servers**, outside the Airanis repositories: one image built from your folder with the harness
repository as a second build context (for `airanis_mcp`), a `[mcp.<name>]` section in harness.toml, your texts
folder in `[texts] dirs`. The image's Dockerfile:

```dockerfile
FROM python:3.12-slim
COPY --from=harness requirements.txt harness-requirements.txt
RUN pip install --no-cache-dir -r harness-requirements.txt
COPY --from=harness airanis_harness ./airanis_harness
COPY --from=harness airanis_mcp ./airanis_mcp
COPY myservers ./myservers
RUN useradd --system airanis
USER airanis
CMD ["python", "-m", "myservers.audio"]
```

and in docker-compose.yml `build: {context: ./myservers, additional_contexts: {harness: ../airanis/harness}}`.

Extension or MCP server? An MCP server when the tools stand on their own (any MCP client can use them, and they
run in their own process); an extension when they need the caller's identity or the harness's memory and model.

## Development

```sh
pip install -r requirements.txt pytest
pytest
```

See [ROADMAP.md](ROADMAP.md) for what comes next in the whole of Airanis.

## Changelog

What changed in each version of the server: [CHANGELOG.md](CHANGELOG.md).

## Disclaimer

Airanis is free software made by an individual, provided "as is", without warranty of any kind, as its
[license](LICENSE) states (sections 7 and 8). You run it, and you are responsible for how you use it.

- **An AI can be wrong.** Check important information, above all medical, legal or financial. Never rely on it in an
  emergency.
- **Third-party APIs.** With one, your messages go to that provider, under its terms and at your expense, with your own
  API key. Anonymization reduces what is sent; it is not infallible. The `child` profile is refused when the model is a
  third-party API.
- **Not affiliated.** Names such as Claude, Anthropic, OpenAI, Google or Android belong to their owners and are cited
  only to describe compatibility. Airanis is neither affiliated with nor endorsed by them.

Privacy: <https://airanis.org/legal.html#app-privacy>.

## License

Apache License 2.0, see [LICENSE](LICENSE). You may use Airanis to build your own apps, open or closed; keep the
[NOTICE](NOTICE) file, which credits the original author.
