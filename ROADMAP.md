# Roadmap

What comes next for the whole of Airanis: the apps, the gateway, the harness, the tools and the other services. No
dates: this is a direction, not a promise. Ideas and pull requests are welcome in the repository they concern.

## Apps

- **Sharing and mentions**: share a conversation or a project with someone or with a group, and mention people, from the
  apps. The [store](https://github.com/Airanis/store) already knows how; the screens are missing.
- **Home screen widgets made by Airanis** (Android): describe the widget you want in the chat, it is put on the home
  screen and kept up to date.
- **iOS app**: the same two modes as on Android, with your own Airanis server or without a server. Until then, the
  [web app](https://github.com/Airanis/web) can be put on the iPhone home screen.

## Gateway

- Rate limits per user and per route.
- WebSocket relay.

## Tools

- Making pictures, music and sounds, as MCP servers. Editing a picture and server speech are already there.

## Quality

- Automated tests for the [memory](https://github.com/Airanis/memory) service.
- The server images tried on real ARM hardware, and the web app on real iPhones and iPads.

## Not planned

- A model provider by default. Airanis runs on a local model; a third-party API stays a choice, off until you set it,
  with your own key ([docs/anonymize.md](docs/anonymize.md) says what is hidden from it).
