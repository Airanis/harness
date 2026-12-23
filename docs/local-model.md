# Serving a local model, the minimum

Airanis Harness talks to [Ollama](https://ollama.com) (or to a third-party API, if you choose one: see the README). Everything stays on your
machine: Ollama runs the model, the harness gives it tools and memory.

## 1. What you need

The assistant must **call tools**: pick a model that supports them. `ollama show <model>` lists its capabilities;
`tools` must be among them (families that have it: Qwen 3, Llama 3.1 / 3.2, Mistral Nemo, Gemma 4…; Gemma 3 does
not). A rough guide, for 4-bit models (Ollama's default) with a 16k context:

| Hardware | Model to start with | Feels like |
|---|---|---|
| CPU only, 16 GB RAM | `qwen3:4b` or `llama3.2:3b` | works, a few words per second; fine to try |
| GPU 8 GB | `qwen3:8b` | good everyday assistant |
| GPU 12–16 GB | `qwen3:14b` | better at chaining tools |
| GPU 24 GB | `qwen3:30b` (mixture of experts) or `gemma4` sized to fit | close to hosted assistants for daily use |

Small models are the ones that call tools wrongly: when an answer is odd, try the next size before anything else.
Memory grows with the context (`num_ctx`): keep 16384 to begin with, 8192 if memory is short; below that, tool
descriptions no longer fit.

## 2. Install Ollama and a model

```sh
curl -fsSL https://ollama.com/install.sh | sh     # Linux; macOS and Windows: the installer on ollama.com
ollama pull qwen3:8b
ollama show qwen3:8b                              # Capabilities: completion, tools, thinking
ollama run qwen3:8b "Say hello in one sentence."   # quick check
```

Or with Docker (NVIDIA GPU, with the NVIDIA Container Toolkit installed):

```sh
docker run -d --gpus=all -v ollama:/root/.ollama -p 127.0.0.1:11434:11434 --name ollama ollama/ollama
docker exec ollama ollama pull qwen3:8b
```

Ollama listens on `127.0.0.1:11434`; keep it there (no authentication). If the harness runs in a container, give
it the host's network or set `OLLAMA_HOST=0.0.0.0` on a private network only.

## 3. Point the harness at it

```toml
# harness.toml
[llm]
provider = "ollama"
url = "http://127.0.0.1:11434"
model = "qwen3:8b"
options = { num_ctx = 16384 }
```

```sh
python -m airanis_harness
curl localhost:8760/health        # "model": "qwen3:8b", "local": true
```

Then try a request with a tool (see the README's quick start). Thinking (`"think": true` in `/chat`, the app's
"Think" switch) works with models that have the `thinking` capability; it is slower.

## 4. Optional

- **Memory**: Airanis Memory, a separate service (`[memory] url`).
- **Server voice** for the apps' voice assistant: any OpenAI-compatible speech-to-text and text-to-speech (`[voice]`,
  see the README); the phones' own engines work without it.
- **Several models**: list them in `[llm] models`; the app lets each person choose. Ollama keeps a model in memory
  for 5 minutes after its last use (`OLLAMA_KEEP_ALIVE`), so switching often reloads.
