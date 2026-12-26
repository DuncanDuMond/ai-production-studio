# Knowledge base and retrieval

Studio keeps a persistent, chunked knowledge index in SQLite. Documents are split into
passages with original character offsets, passages are indexed with SQLite FTS5, and searches can
combine lexical BM25 with optional embedding-based semantic results. The index survives restarts,
supports document versions, detects exact and near duplicates, and can ingest Obsidian vaults and
explicitly supplied repositories.

This replaces the old per-request in-memory BM25 index for engine runs. The engine still returns
document-level citations so the existing strict provenance contract is unchanged; passage-level
citations, offsets and headings are available through the knowledge API and CLI.

## Quick start

```console
python -m studio.knowledge file notes.md --title "Notes"
python -m studio.knowledge directory ./corpus --exclude "**/private/**"
python -m studio.knowledge vault ~/Obsidian/Lab
python -m studio.knowledge search "passage offsets" --top-k 5
python -m studio.knowledge documents --json
python -m studio.knowledge stats
```

Use `--db PATH` (before the subcommand) to choose a SQLite file. The default is
`$STUDIO_KNOWLEDGE_DB` or `data/knowledge.db`.

Commands:

| Command | Purpose |
| --- | --- |
| `file PATH` | Index one supported file |
| `directory PATH` | Index a tree with `--exclude` globs and `--limit` |
| `vault PATH` | Read-only Markdown/text indexing of an Obsidian vault, skipping `.obsidian` and attachments |
| `repository URL_OR_PATH` | Clone/fetch an explicitly supplied repo or index a local directory |
| `search QUERY` | Search with `--mode lexical\|semantic\|hybrid` and `--top-k` |
| `documents` | List documents, versions and chunk counts |
| `versions DOC_ID` | List document versions |
| `links DOC_ID` | Show duplicate/near-duplicate links |
| `delete DOC_ID` | Delete a document and all versions |
| `stats` | Show counts and embedding state |
| `export DOC_ID --version N` | Export a version, its chunks and links as JSON |

`repository` accepts a local directory directly, or an `https://`, `http://`, `git@` or `file://`
URL. It clones into `$STUDIO_KNOWLEDGE_CACHE` (default `.cache/knowledge`) and updates an existing
checkout with a shallow fetch. Only explicitly supplied repositories are indexed.

## Ingested formats

- Markdown, plain text, CSV, JSON, YAML, HTML.
- PDF with the optional `pypdf` package (`pip install pypdf`).
- DOCX with the optional `python-docx` package (`pip install python-docx`).

Optional packages are not in the project lockfile; the error message names the install command.
Unsupported extensions are rejected rather than silently read as text.

Files are read-only inputs. Vault indexing never writes back into the vault, and repository indexing
only writes to the configured cache.

## Chunking and citations

Default passages are up to 1,200 characters, split at paragraph boundaries and at sentence or
whitespace boundaries for oversized blocks. A passage records its start/end offsets in the source
text and the nearest preceding Markdown heading. Chunks concatenate exactly to the source; there is
no overlap by default.

A search result includes the passage text, offsets, heading, document id, version, source type and
source reference. Its `citation` object is suitable for passage-level citations:

```json
{
  "id": "document-id",
  "title": "Notes",
  "content": "passage text",
  "chunk_id": 12,
  "version": 2,
  "source_type": "obsidian",
  "source_ref": "note.md",
  "heading": "Indexing",
  "start_offset": 120,
  "end_offset": 480
}
```

Engine runs return the parent document (`id`, `title`, full `content`) to keep the existing
citation validation exact; the passage details remain available through `search`/CLI.

## Versions and duplicates

- Re-indexing the same source and content returns `unchanged`.
- New content creates a new version. Older versions remain available for export but are excluded
  from search and from document chunk counts.
- Identical current content under another source is reported as `duplicate` and is not indexed
  again. Use `allow_duplicates` in the Python API if an intentional copy is required.
- Near-duplicates (token/sequence similarity at or above 0.85) are indexed and linked in both
  directions with a score. Large files above 200,000 characters skip near-duplicate comparison.

Duplicates are local and content-based; there is no cross-namespace identity service.

## Retrieval

Lexical search uses FTS5 BM25 over passages. Hybrid search fuses lexical and semantic rankings with
reciprocal rank fusion (k=60) and returns the best passage per document in engine mode.

Semantic search is opt-in. Set an OpenAI-compatible embeddings endpoint:

```console
set STUDIO_EMBEDDING_BASE_URL=http://127.0.0.1:1234/v1
set STUDIO_EMBEDDING_MODEL=nomic-embed-text
set STUDIO_EMBEDDING_API_KEY=
```

Without that configuration, `hybrid` is lexical and reports `"semantic_available": false`; a
`semantic` request returns no results rather than pretending vectors exist. Embeddings are stored
as float32 BLOB per passage and filtered by model. Embedding failures during indexing are reported
as warnings and leave lexical search working.

There is no neural reranker. Hybrid fusion is the ranking step; lexical BM25 remains the
deterministic ranking signal.

## API

```console
curl -X POST localhost:8765/api/knowledge/documents \
  -H 'Content-Type: application/json' \
  -d '{"title":"Notes","text":"# Notes\n\nPassage text.","source_type":"text"}'

curl 'localhost:8765/api/knowledge/search?query=passage&top_k=5'
curl localhost:8765/api/knowledge/documents
curl localhost:8765/api/knowledge/stats
curl -X DELETE localhost:8765/api/knowledge/documents/DOCUMENT_ID
```

All non-health routes honor `STUDIO_API_TOKEN` and origin checks like the rest of the app. The
knowledge DB sits next to the studio database (`knowledge.db` beside `studio.db`) unless
`STUDIO_KNOWLEDGE_DB` or the `create_app(..., knowledge_db=...)` argument overrides it.

## Engine behavior

`execute_run` indexes the supplied project documents into the knowledge store, searches passages,
and returns the best parent document per result. If the knowledge index is unavailable, it falls
back to the previous in-memory BM25 implementation. The API passes its own knowledge DB path, so
runs and knowledge searches share state.

## Limits

- Single-operator, local use; no per-user ACLs or multi-tenant isolation.
- SQLite is retained deliberately; no Qdrant or other vector service is required.
- Semantic search computes cosine similarity over embedded passages in one query; fine for a local
  knowledge base, not tuned for very large corpora.
- Chunking has no overlap and no cross-chunk entity resolution.
- PDF/DOCX extraction depends on optional packages and does not handle scanned PDFs without OCR.
- Duplicate detection is content-based and intentionally conservative; it is not a plagiarism
  or identity service.
- Tests cover chunking/offsets, versions, duplicates, extraction, directory/vault/repository
  ingestion, CLI/API behavior and engine citation compatibility. Current full suite: 221 passed,
  2 opt-in skips, 47 subtests.
  
