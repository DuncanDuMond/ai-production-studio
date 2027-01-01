# Esoteric Library and artwork

Two opt-in, local-first integrations. Both are disabled by default. Neither is a
multi-tenant boundary, a paid service by default, or a replacement for verifying
source material or reviewing generated images.

## Esoteric Library

The reader is vendored from Wealth-Command-Center's private operator workflow. The
library folder itself stays outside the repository; only the bounded reader code is
part of this project.

Configuration:

- `STUDIO_ESOTERIC_LIBRARY` — absolute local folder containing `catalog.json`.
- `STUDIO_ESOTERIC_LIBRARY_GUIDES` — optional comma-separated list of approved
  Markdown guide filenames.

The catalog must list `id`, `filename`, `status`, `pages`,
`pages_with_substantial_text` and a `text_file` pointing at `text/<id>.json`. Text
indexes contain one object with a `pages` array. The reader rejects symlinks,
hard-linked entries, absolute or traversing paths, oversized files, malformed JSON
and page counts that disagree with the catalog.

Endpoints:

- `GET /api/library/status` — counts, missing text indexes, enabled guides and
  caveats. It does not read guide bodies or hash PDFs.
- `GET /api/library/search?query=...&limit=...` — bounded full-text search over
  PDF text indexes and optional guides. Results include source id or filename, page
  or section, a short snippet and caveats. A no-result is not proof of absence.

Limits and privacy: query length and term count are capped, results are capped, PDF
search has a read budget, and the endpoint returns snippets rather than full pages.
No library content is copied into the app, database or logs. The app is
single-operator; the configured path is trusted only for the local operator.

## Artwork

Local ComfyUI is the primary provider. OpenAI image generation is an explicit,
budgeted fallback and never runs automatically.

Configuration:

- `STUDIO_IMAGES_ENABLED=true` and `STUDIO_COMFYUI_URL`
  (default `http://127.0.0.1:8188`) for local generation.
- `STUDIO_LOCAL_IMAGE_DAILY_LIMIT` — local jobs per day (default 3).
- `STUDIO_OPENAI_IMAGE_FALLBACK_ENABLED=true`, `OPENAI_API_KEY`,
  `STUDIO_IMAGE_MONTHLY_LIMIT`, `STUDIO_IMAGE_DAILY_LIMIT` and
  `STUDIO_IMAGE_MONTHLY_BUDGET_CENTS` for the paid fallback. The fallback reserves
  25 cents per job and is not an invoice guarantee.

Endpoints:

- `GET /api/artwork/routing` — configured providers, automatic-fallback flag and
  caveats.
- `POST /api/artwork/preview` — builds a fixed symbolic prompt and returns a
  provider-specific payload plus `prompt_hash`. OpenAI fallback requires a local
  construction id.
- `POST /api/artwork/jobs` — requires `consent: true`, a 12–100 character
  idempotency key and the exact preview payload. Returns `202` with a job id.
  Duplicate keys return the original job; a conflicting payload is rejected.
- `GET /api/artwork/jobs/{id}` — job status, provider, failure code and metadata.
- `GET /api/artwork/jobs/{id}/image` — the completed PNG, or 404 while incomplete.
- `GET /api/artwork/usage` — reserved cents and remaining allowances; this is not
  an invoice.

Jobs are held in process memory with a bounded history (50 entries) and one
sequential worker. Restarting the server loses pending and completed jobs; use the
API during a single server process. Local output is metadata-stripped; OpenAI output
is validated as a complete PNG at the fixed size. The provider never accepts a
client-supplied URL, model ID, credential or endpoint. Payloads are bound to a hash
and the local route so changing configuration or construction invalidates consent.


Privacy and limits: artwork is symbolic illustration, not evidence, a chart or a
claim about a person or event. Prompts instruct the model not to render text,
numbers, labels or healing claims. There are no bookings, payments or external
account actions beyond the configured image provider. Keep the server local or put
it behind TLS and an authorization boundary before sharing it.
