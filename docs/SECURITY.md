# Security boundary and release gates

This release is a local-first, single-operator workbench, **not a certified production deployment or multi-tenant service**.

- Listen on loopback by default. Do not use an unauthenticated public bind.
- Production (`STUDIO_ENV=production`) requires `STUDIO_API_TOKEN` of at least 32 characters. Configure `STUDIO_ALLOWED_HOSTS` for a reverse proxy hostname; terminate TLS and perform SSO/RBAC outside the app. This token grants access to every workspace. Workspace separation is organizational, not a user-authorization boundary.
- Authentication uses a constant-time comparison. Browser tokens live only in page memory, never localStorage. No credentials are returned in settings or catalogs.
- Same-origin write checks, a restrictive Content Security Policy, trusted Host validation, a 256 KiB request-body limit, bounded schema lengths, 100 documents per workspace, two concurrent executions and 30 runs/minute protect the single-process local app. These limits are not distributed; use one application worker or an external gateway limiter.
- SQLite uses parameterized SQL, WAL and a ten-second busy timeout. Files under `data/` contain prompts, documents, generated responses and history in plaintext. Restrict their filesystem access. Back up using SQLite's backup API, not by copying an active `.db` alone. Encrypt disk/backups, define retention and audit access before using sensitive data.
- Live requests require both a server opt-in and per-run consent. The API accepts only the literal JSON boolean `true` for `allow_paid`; coercible strings or numbers are rejected. Local deterministic schema/retrieval checks are not a substitute for LLM quality evaluation. Provider quotas/budgets must also be enforced on LiteLLM/provider accounts.
- No user-supplied URLs, shell commands, model identifiers or filesystem paths are executed. Uploaded text is data, not instructions. Schema and citation checks do not prove immunity to prompt injection or hallucinations.
- Third-party analytics is disabled for offline paths where SDK configuration permits. OTLP export is opt-in; metadata-only spans must not carry submitted content or secrets. A configured paid model necessarily receives the prompt and selected document text.

## Current dependency status — 2026-12-22 UTC

The refreshed lock requires Ragas >=0.4.4 and constrains transitive DiskCache
>=5.6.4. These versions resolve the previous Ragas CVE-2026-6587 and DiskCache
CVE-2025-69872 audit findings. Other affected dependencies were refreshed within
the declared compatibility ranges. Python remains >=3.11,<3.13; all ten integrations
are retained. Pydantic AI stays on compatible 1.x (now 1.107.12) because Guardrails
requires OpenAI <3. Ragas 0.4.4 tolerates absent optional VertexAI imports, allowing
LangChain Community 0.4.2 instead of the obsolete 0.4.1 pin.

**The audit is still not clean.** The current installed-dependency audit reports
one finding: **Pillow 13.0.0 — CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9**. The
[upstream advisory](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9) lists
`<=13.0.0` affected and no first patched version. [PyPI metadata](https://pypi.org/pypi/pillow/json)
lists 13.0.0 as latest at this check. Pillow is required by Ragas (`pillow>=10.4.0`),
so downgrading cannot clear the advisory and dropping it would break an integration.
The issue is an ImageMath integer divide/modulo crash on specially crafted image
pixels; this application's deterministic text metric does not invoke that path.
That usage boundary is not an upstream fix or release clearance.

`dependency-audit.json` is actual scanner output, not hand-edited evidence. The audit
uses no advisory ignores, alternate vulnerability service, or skipped dependencies.
Unset an inherited unrelated `PYTHONPATH` before running project checks. Re-run
`uv run --locked pip-audit --progress-spinner off` before release and update Pillow
when a compatible patched release exists; keep the unsuppressed failing gate meanwhile.
The clean-audit acceptance criterion remains blocked upstream.

See [database exposure](DATABASE-EXPOSURE.md) for Git-history findings and limitations,
and [database maintenance](DATABASE-MAINTENANCE.md) for backup/restore and retention.
No current-tree cleanup erases historical copies or revokes leaked credentials.

## Historical security update and repository data hygiene (2026-10-19)

The following is historical evidence, superseded by the current dependency status above.

The fresh audit of the previous lock reported eight fixable advisories: three in
`aiohttp==3.14.3` and five in `pydantic-ai-slim==2.31.1`. The updated lock uses
`aiohttp==3.14.5` and the patched `pydantic-ai-slim==1.107.7` maintenance line;
those findings are absent from the fresh audit. The 1.x move is deliberate:
patched Pydantic AI 2.x requires OpenAI >=3.19, conflicting with Guardrails'
OpenAI <3 requirement. The approved 1.x line supports the shared OpenAI 2.x SDK.
The existing local and transport-fixture adapter tests pass without changing
production agent code. At that historical snapshot, the Ragas/DiskCache findings
were unsuppressed release blockers. They are resolved in the current refresh;
Pillow is the current dependency-audit blocker described above.

The earlier public upload tracked `data/studio.db` and compiled Python cache
files. That historical reconciliation removed them from the tracked source tree
and restored `.gitignore`, but **did not erase old commits or cached copies**.
The historical update did not establish whether the database contained secrets;
its local-data preservation statement was specific to that earlier operation,
not a current verification. See [database exposure](DATABASE-EXPOSURE.md) for the
current Git-history assessment, redacted findings, limitations and next steps.
Deleting a file or rewriting history does not revoke affected credentials.

The historical audit at that time was not clean. Ragas and DiskCache now have
patched releases and are no longer current audit findings; see the current status
above. The PyJWT >=2.15.1 and aiohttp >=3.14.4 security floors remain in place.

## Before network production

Provision secrets outside Git; verify container images and licenses; run real provider and end-to-end OTLP tests; configure TLS/identity/budgets; load-test resource bounds; exercise database restore and retention; resolve the current Pillow advisory; add distributed storage/job workers for scale. Container configuration cannot be certified by YAML parsing alone.
