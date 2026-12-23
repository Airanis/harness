# Third-party model behind the anonymizer

The harness answers with the local model. For a hard question, a request may ask for a third-party model
(`"cloud": true` in `/chat`). What leaves then carries tokens instead of the person's data, and nothing leaves
when the text cannot be made safe.

```
this machine                                              third-party API
 request ─► anonymizer ─► "Tell PERSON_1 we meet in PLACE_1" ───► reasons, calls tools with tokens
              │ table PERSON_1 ↔ Hélène (this request only)
 tool runs ◄──┘ with the real values ◄──────────────────────────── messages__send(to=PERSON_1)
 result ─► masked again ─────────────────────────────────────────►
 answer ◄─ originals put back ◄─────────────────────────────────── "Done, PERSON_1 knows."
```

## A third-party API chosen in the app

The Android app has, under Settings › Models, a "Third-party AI (test)" group: an API address, a model and a key, and a
switch. When it is on, each chat request carries `cloud: true` and `cloud_api: {url, model, key}`; the harness
anonymizes the conversation with its local model (as for `[cloud]`), sends it to that API and restores the answer.

- `https://api.anthropic.com` goes to Claude through the Messages API and the official SDK (`anthropic`; model
  `claude-opus-5-5` when none is given, server-side fallback on a refusal); any other https address is treated as an
  OpenAI-compatible API (`…/v1`, model required).
- The key is sealed on the phone (Android Keystore) and used for that request only: the harness neither logs nor keeps it.
- Same rules as `[cloud]`: `profiles` (`child` never, even listed), images dropped. `[cloud] from_apps = false` turns it off;
  `/health` says `cloud_from_apps`.

## Children

The `child` profile never reaches a third-party model. A request with `"cloud": true` is refused, and when the main
model (`[llm]`) is itself a third-party API (any provider but Ollama), the harness refuses the child profile
altogether (403). An OpenAI-compatible server of your own counts as third-party: use Ollama for the children.

## What finds the data

1. **Fixed rules** (`anonymize/rules.json`): e-mails, phones (France, North America, international), IBAN (checked),
   card numbers (Luhn), French social security and Canadian SIN numbers, IPv4, coordinates, street addresses,
   postcodes, URLs.
2. **Your names** (`[anonymize] names`, one per line): `Hélène`, `place: Saint-Malo`, `org: École des Érables`.
   Always hidden, any case, whole words only.
3. **The local model** reads the text the first two already masked and lists what only context reveals (the
   coach's first name, the club, a birth date, a file number). Prompt: `anonymize/prompt.<lang>.txt`, or
   `anonymize.detect` in your texts. Items it invents (not in the text) are ignored. It reads again (`passes`)
   until it finds nothing new.

Every message is masked with one table, built anew for each call: the system prompt, memories, the conversation,
earlier tool arguments and tool results. Images are not sent (`images = "drop"` adds a note; `"block"` refuses).
The first event of the answer, `{"anonymized": {"summary": {"PERSON": 2}, "last": "…"}}`, tells the app what was
hidden and shows the last message as it left. `POST /anonymize/preview {"text"}` shows a text as it would leave.

## Limits

- It reduces what a provider learns; it does not make you anonymous to it: the API key is your account.
- What a text says can identify without any name (a rare fact, a style). Read the preview when it matters.
- Fail closed: when the local model cannot be reached or answers nonsense, nothing is sent (`fail_closed`).
- Children's profiles never use it (`[cloud] profiles`, default `admin` and `user`).
- The `/v1` passthrough stays on the local model.

## Measure

`anonymize/corpus.jsonl` holds sentences with what must be hidden and what must stay; the rules and names layers
are checked by the tests, the model layer with a real model:

    python -m airanis_harness.anonymize.eval --url http://127.0.0.1:11434 --model qwen3:8b --lang fr

The Android app implements the same rules, names, prompt and corpus (`org.airanis.core.anonymize`), with the
phone's own model: keep both passing the corpus when you change one.

On the phone, a recognizer comes between your names and the language model, because the phone's language model is
small: GLiNER multi PII (urchade/gliner_multi_pii-v1, Apache-2.0, French included), 8-bit weights and 4-bit token
embeddings, ~300 MB, ~130 ms a sentence on four desktop cores. The gateway serves it once as `phone-ner` (a zip of
`model.onnx`, `model.onnx.data` and `tokenizer.json`, made by the Android repository's `tools/gliner-quantize.py`);
Settings › Model on the phone downloads it. The server does without it: its language model is enough.
