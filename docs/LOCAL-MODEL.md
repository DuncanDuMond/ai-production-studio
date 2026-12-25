# Local Ollama inference

Studio can run the generation step against a local [Ollama](https://ollama.com/) model instead of
its deterministic TestModel fixture or a cloud proxy. Local inference still uses the same
retrieval, Guardrails schema check, citation-provenance check and evaluations as every other mode.

## Configuration

Set both values in the server environment (never in a request body):

- `STUDIO_OLLAMA_BASE_URL` — defaults to `http://127.0.0.1:11434`. Must be an HTTP(S) URL with no
  userinfo, query or fragment. The client ignores proxy and redirect settings.
- `STUDIO_OLLAMA_MODEL` — the model name as Ollama reports it (for example `qwen3.5:4b`). Required.

The run itself selects the engine: `mode: "local"` with `engine: "ollama"` uses Ollama.
`mode: "local"` with `engine: "pydantic-ai"` remains the deterministic fixture, and
`mode: "live"` with `engine: "ollama"` is rejected because Ollama is local.

On Windows with the native Ollama installer, the default endpoint already listens on
`127.0.0.1:11434`. In a container or WSL2 setup, point `STUDIO_OLLAMA_BASE_URL` at a reachable
address; the studio container must be able to open that port. A remote endpoint is allowed by the
URL check, but treat it as a network trust decision, not as a private local guarantee.

## Discover models and running state

`GET /api/local/models` returns what the configured server reports:

- `models`: installed names, size, context length and capabilities from `/api/tags`.
- `running`: currently loaded models with `size_vram_bytes` and `memory_bytes` from `/api/ps`, when
  the Ollama version exposes those fields.
- `reachable`, or `reachable: false` with a non-sensitive error when the server cannot be reached.

The endpoint never returns the base URL or any credential.

## Compatibility and structured output

Each request sends the answer schema as Ollama's `format` value and parses the returned message
content as JSON. The response then passes the same checks as every mode: Guardrails schema
validation, strict Pydantic validation, and exact citation provenance (id, title and content must
match a retrieved document). A model that returns prose, malformed JSON, an altered citation or an
unknown citation is blocked; it is never repaired silently or accepted as output.

There is no automatic provider fallback. If Ollama is unreachable, misconfigured, or returns an
unusable response, the run is blocked with that reason and no cloud call is made. Cloud execution
remains a separate `live` mode that still requires `STUDIO_ENABLE_LIVE=true` and explicit
`allow_paid` consent.

## Usage and latency

A successful local run records `usage` with prompt and completion token counts reported by Ollama,
the HTTP latency, and Ollama's total duration when present, plus `provider: "ollama"`. The generate
step names the model and the token counts. Local inference has no provider price list, so no cost is
invented; `cost` is not reported.

## Current limits

- No side-by-side local-versus-cloud comparison job yet; runs remain individual and persisted.
- No automatic model selection or download. Choose an installed model with `STUDIO_OLLAMA_MODEL`.
- No GPU scheduling or memory management beyond what Ollama itself does; `/api/ps` exposes loaded
  model VRAM for observation only.
- Very long prompts or large retrieved contexts are bounded by the existing input limits and the
  20,000-character retrieved-context cap, not by a model-specific context check.

## Example

```console
set STUDIO_OLLAMA_MODEL=qwen3.5:4b
uv run --frozen uvicorn studio.app:create_app --factory --port 8000
```

Then, with the studio running:

```console
curl http://127.0.0.1:8000/api/local/models
```

A local run is a normal `POST /api/projects/{project_id}/runs` body with
`"mode": "local", "engine": "ollama"`.