# Agent registry and prompt management

The agent registry gives each persona an explicit responsibility, system prompt,
personality, model settings, tools, knowledge sources and evaluation history.
Prompt changes are versioned, drafted, approved and activated; rollback creates a
new approved version carrying an older configuration. The registry is a local
single-operator tool, not a multi-tenant authorization system.

## Model

- `agents` — one row per agent: name, description, responsibility, evaluation
  dataset references, active version and archive state.
- `prompt_versions` — immutable-by-policy prompt versions. Version 1 is created
  approved and active. New versions start as `draft`; approval activates one and
  supersedes the previous approved version. Rollback creates a new version with
  the target's configuration rather than mutating history.
- `agent_runs` — evaluation snapshots: agent, active prompt version, dataset,
  engine/mode, status, totals/aggregate summary and per-case results.

All prompt, tool and knowledge-source values are stored as JSON text. Prompts and
submitted text are plaintext in SQLite, so database access is sensitive. The
registry does not read, write or modify any external agent profile; export a
profile as JSON and create a registry agent from those fields when you want to
evaluate it.

## Workflow

```text
create agent (v1 approved)
  -> propose v2 (draft)
  -> review v2
  -> approve v2 (v1 becomes superseded, v2 active)
  -> evaluate v2 (run history)
  -> rollback to v1 (v3 created, approved and active)
```

Draft versions are inert: they do not run and do not change the active prompt.
Approval is an explicit action. Rollback is also explicit and versioned, so the
old configuration remains available for inspection and future rollback.

## CLI

```sh
python -m studio.agents --db data/agents.db create Researcher \
  --system-prompt "You are a careful researcher." \
  --personality "Precise and concise." \
  --tools search,read \
  --knowledge-sources vault

python -m studio.agents propose AGENT_ID --system-prompt "New instructions."
python -m studio.agents approve AGENT_ID 2
python -m studio.agents rollback AGENT_ID 1
python -m studio.agents evaluate AGENT_ID --dataset bench/datasets/financial-research-mini.json
python -m studio.agents runs AGENT_ID
python -m studio.agents export AGENT_ID --out agent-export.json
python -m studio.agents delete AGENT_ID
```

`--json` is available for `list`, `show`, `versions`, `propose`, `approve`,
`rollback`, `evaluate`, `runs` and `delete`. Export includes the agent fields,
all versions and run summaries (not full per-case payloads); import is
intentional manual work so an external profile is never overwritten automatically.

## HTTP API

With `STUDIO_API_TOKEN` set, every endpoint except `/api/health` requires
`Authorization: Bearer <token>`.

```text
GET    /api/agents
POST   /api/agents
GET    /api/agents/{agent_id}
POST   /api/agents/{agent_id}/versions
GET    /api/agents/{agent_id}/versions
POST   /api/agents/{agent_id}/versions/{version_id}/approve
POST   /api/agents/{agent_id}/rollback          {"version_id": "..."}
POST   /api/agents/{agent_id}/archive
POST   /api/agents/{agent_id}/evaluate    {"dataset": {...}, "engine": "...", "mode": "local", "top_k": 3}
GET    /api/agents/{agent_id}/runs
GET    /api/agent-runs/{run_id}
DELETE /api/agents/{agent_id}
```

`POST /api/agents` and `POST /api/agents/{agent_id}/versions` accept
`model_settings` (not `model_config`, which is a Pydantic configuration name),
`tools`, `knowledge_sources` and `evaluation_datasets`. Proposed versions merge
with the active configuration for any field omitted from the request.

Evaluation reuses the deterministic benchmark harness. The active version's
system prompt is prepended to each case prompt, then the Studio engine retrieves
and answers with the case documents. Model-graded metrics remain `not_run` unless
an explicit judge supplies scores; deterministic metrics report what they measure.
`mode: live` requires the Studio live opt-in and per-run paid consent; local runs
use the explicit engine/model fixtures and do not call a paid provider.

## Limits

- Single operator and single process; SQLite is not a multi-tenant boundary.
- Evaluation history is retained for the life of the database; export backups
  before bulk deletion.
- Rollback preserves audit rows but creates a new version number, so version
  numbers are append-only and are not reused.
- Agent evaluation executes the configured engine. Do not point it at a paid
  model without the live opt-in and explicit consent.
- A registry entry is a configuration record, not a deployment or access-control
  policy; keep the Studio API token, TLS/SSO and retention controls in place.

## Verification

- Registry CRUD, draft/approval, supersession, rollback, archive, delete,
  validation errors, persistence and evaluation history: covered by
  `tests/test_agents.py` and `tests/test_agents_api.py`.
- Full suite: 228 passed, 2 skipped, 47 subtests passed, including seven new
  agent registry/API tests; run results are recorded in `docs/UPDATE.md`.
  
