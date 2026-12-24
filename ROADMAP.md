# Roadmap

What comes next for the whole of Airanis: the apps, the gateway, the harness and the other services. No
dates: this is a direction, not a promise. Ideas and pull requests are welcome in the repository they concern.

## Apps

- **Android without a server**: mini-apps imported from a file, and the phone's own calendar. Chats, memory, tools,
  scheduled tasks, an encrypted backup and a small model on the phone are there since 0.3.0.
- **iOS app**: the same two modes as on Android, with your own Airanis server or without a server. Until then, the
  [web app](https://github.com/Airanis/web) can be put on the iPhone home screen.

## Gateway

- WebSocket relay.

## Quality

- The server images tried on real ARM hardware, and the web app on real iPhones and iPads.

## Not planned

- A model provider by default. Airanis runs on a local model; a third-party API stays a choice, off until you set it,
  with your own key ([docs/anonymize.md](docs/anonymize.md) says what is hidden from it).
