# Changelog: the server

The images `ghcr.io/airanis/gateway`, `harness`, `store`, `memory` and `mcp` carry the same version.

## 0.4.0

### To do when updating from 0.3

Nothing by hand. Update the services together: `./airanis.sh update 0.4`, or the number of the images in `compose.yml` after a copy
of the data ([step by step](https://airanis.org/install-server.html#care)). With an HTTPS proxy of your own, see the two notes on it below.
What is new in the web app comes with its own new version.

### Fixed
- "The image is generated", "your picture is ready"… said while no tool was called: seen as work announced without a tool, in the
  five languages, and the model is asked once to call it.
- A message that names a tool's work for sure (`groups.<group>.request` in the texts) and gets only words: the model is asked once to
  call the tool, whatever its answer says.
- Photos, sounds and documents over about 3 MB never reached the tools, which seemed to work for minutes: MCP servers made with
  `airanis_mcp` now take calls up to 160 MB (`<NAME>_MCP_MAX_MB`).

### Languages, camera and screen
- German, Spanish and Italian, beside English and French: messages, prompts, groups and commands of the tools. Choose with
  `AIRANIS_LANG` (`.env` of the example installation: give it to the memory too). The descriptions of the parameters of the tools,
  which only the model reads, stay in English in the new languages.
- `/chat` takes `live` (`camera` or `screen`), with the last pictures of what is shown: at most six, never sent to a third-party
  model, never kept.

### Your data
- Each person backs up their own account from the apps: one file, encrypted with a password only they know (gateway
  `/auth/backup`), with chats, projects, tasks, notes, files, memories and the vault, which keeps its own code. Restoring
  brings back what was deleted or lost, here or on another server, and never replaces something newer. Update the gateway,
  the store and the memory together. The HTTPS proxy in front must accept large uploads on `/auth/backup`.
- Sealed things: what a person encrypts on their device, with a key the server never has; the store keeps it without being
  able to read it. Backups made before may still hold the clear copy.

### Notifications
- Each person chooses, for each device, which kinds it receives and whether they show their content (store `/push/devices`).
- A live channel for the desktop app and browsers without a push service (store `/push/live`); reminders reach them too.
  The HTTPS proxy in front must not buffer this answer.

### Tool servers
- A part of a picture, highlighted by the person (`zone` in `/chat`), reaches the tools that have a `zone_base64` parameter; `/commands`
  says which ones do.
- Things to name exactly in a message, `#word:name`: any server may have some (`mentions = ["word"]` and a tool `mention_items`), with a
  thumbnail each and a line of help; `/mentions` lists them for the apps, the message gets the right tools, the model is told what the name is.
- Messages between people: `#contact:` lists those you may write to, and the last picture or file of the conversation can go with a message.
- `collection_mentions`: `first` puts a thing before the others that match (a favourite).
- `collection_about`: a picture can say what to write in a new chat to have one like it (`redo`). A tool that makes several files in
  one call can say what asks for each one alone (`file(…, again={"args", "said"})`).
- A tool's files can say they differ by one setting only (`file(…, series={"id", "name", "label"})`): the apps show such pictures as one, with a slider.
- A command names a picture of the creations by its reference (`#img-…`): it is the one changed, or what serves as a model ("the hat from
  #img-…"), as the sentence says; one not found is told, nothing is made without it.
- Collections: the page of a thing (`collection_about`) can ask for what the person made with it (`made`): the harness finds it in
  their creations, by the parameters of the tools.
- A server that keeps collections may have its things named in a message: `collections_mention = "album"`, then `#album:` and two
  letters list them in the apps (tool `collection_mentions`).

### Answers
- When the model says it started some work (a training, a video, a search…) while no tool ran, it is asked once to call the tool;
  if it still does not, the answer says that nothing was started. With routing on, the closest tool group the message was not
  given is offered with that question, even under the threshold. Words recognised: `loop.claims` in the texts file; empty = off.

### Assistants
- The store shares assistants between people, as it does chats and projects. If your `store.toml` has `[sharing] kinds`, add
  `"assistant"` to it. `GET /shared` gives them only to the apps that ask (`kinds`).

### People
- Optional: invite someone from the apps, as an adult or a child, when the sign-in provider speaks SCIM 2.0 (gateway `[scim]`,
  off by default). The account is made there and never as an administrator's; an invitation can be taken back for 30 days.

### Care of the server
- `airanis.sh backup`, `check` and `restore`: the whole installation in one encrypted file, read back after it is made
  ([guide](https://airanis.org/install-server.html#backup)).
- `airanis.sh update [version]`: downloads the new images, copies the data aside, starts, and checks that every service
  answers; if not, puts the version before and its data back.
- The state of the server for administrators, in the apps: services, disk, last backup, HTTPS certificates, new versions
  (gateway `/admin/state`). Nothing leaves the server for it.
- Administrators are notified when something goes wrong; `[state] alerts = false` turns it off (gateway).
- `sudo ./airanis.sh care on`: a backup every night, and backup and update buttons in the apps. The services cannot ask
  the machine for anything else.

### Tools
- `create` (mcp): pictures, texts read aloud, sounds, music and short videos, made by the models you already run (ComfyUI, Stable
  Diffusion web UI, LocalAI, Kokoro…). Off until you name it and give an address
  ([README](https://github.com/Airanis/mcp#pictures-voices-sounds)).
- A place to run Python code safely: the image `ghcr.io/airanis/sandbox`, published with the tools (mcp 0.3.1).
- `collections = "Albums"` on an MCP server that keeps sets of pictures: one more tab in the apps' library, where any
  picture can be put, with a caption, and the server's own buttons (`airanis_harness/collections.py`).
- Closed collections may say what opens them (`unlock`): a passphrase, which the apps send to another route of the gateway,
  never here.
- `collections_fixed = true`: collections the server fills itself (a catalogue), only looked at; a touch on a picture opens its
  page.
- `discreet = true` on an MCP server: what its tools make is hidden in the apps' Creations until the person asks to see it
  (harness).

## 0.3.0

### To do when updating from 0.2

Update the services together, after a copy of the data. [Step by step](https://airanis.org/install-server.html#care)
([en français](https://airanis.org/fr/installer-serveur.html#care)):

1. The containers run without root: `sudo chown -R 10001:10001` on the data folders, once, the services stopped.
2. The memory service needs `AIRANIS_MEMORY_TOKEN` (24 characters at least), the same for the gateway and the harness.
3. The web app needs `[web_session] url` in `gateway.toml`, and its own new version.

### Tools
- Commands: a tool called with "/", without the model; the built-in tools have French names too (harness, mcp).
- Connections: MCP servers a person adds for themselves, with a key or an OAuth sign-in; off by default (harness).
- Code server: Python in a sandbox without network. Not started by default; the sandbox is to be built from the
  repository (mcp).

### Administration
- Default model, models offered, downloads, who may use each tool, MCP servers for everyone: set from the apps, without a
  restart (harness).
- Limits set from the apps (gateway).
- Cut someone's access at once on all their devices, and give it back (gateway, store).

### Apps
- Sessions of the web app kept by the gateway: no token in the browser (gateway).
- Notifications for the iOS app, sealed for the device, and its home screen widgets; the app is not published yet (store,
  harness).

### Security
- The gateway, harness, store and memory containers run without root, as user 10001.
- The memory service refuses every call without its token, and does not start on an open address unless told to (memory).
- No telemetry from onnxruntime (memory).
- Packages and base images pinned by hash; GitHub checks vulnerabilities and secrets; each image comes with the list of
  its components.
