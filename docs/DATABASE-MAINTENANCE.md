# Historical exposure of the Studio database

**Treat the snapshot as publicly disclosed, potentially confidential content.** It was not an empty database. The screen found no matches for the credential and personal-data patterns below. This is not clearance to redistribute the file or evidence that all content was synthetic.

## Git evidence at `d2755241`

The [security notes](SECURITY.md) at `d2755241` describe an earlier public upload. The local, non-shallow Git history confirms that `data/studio.db` was committed. This review concerns that historical file only, not the operator's current database.

| Commit | Committer date | Evidence |
| --- | --- | --- |
| `8b26a36` | 2026-10-05 | Root commit added the database (57,344 bytes). |
| `c583e0e` | 2026-10-19 | Merge tree omitted the file relative to its `8b26a36` parent. |
| `d2755241` | 2026-10-19 | The reviewed merge also omitted it relative to the same parent. This is not a second version or reintroduction. |

These dates bracket **tracking in the tree**, not public availability. Local remote-tracking history still includes the original commit. Anyone with access to that history can recover the snapshot. The ignore rule for `data/` and removing the file from the tip do not remove it from ancestors, existing clones, forks or caches. Local Git cannot date the public push, determine past or current host visibility, or show who downloaded or used the data.

## What the snapshot contained

| Data class | Aggregate observation |
| --- | --- |
| Projects | 3 rows; 3 nonempty descriptions |
| Documents | 6 rows; 6 nonempty bodies |
| Runs | 5 rows; 5 populated prompts, 5 outputs and 5 trace references |
| Recorded execution mode | 5 local, 0 live; this describes the saved records, not a provider audit |

The historical schema and application (`8b26a36`, `studio/store.py` and `studio/app.py`) identify project and document text, run payloads, timestamps and links between records. Plaintext may disclose private work, third-party material or personal context even without a recognizable secret. Trace references and timestamps can allow correlation with other records. Row counts are not counts of people, unique submissions or affected accounts.

**Screening results:** 0 matches in the file bytes, 0 across all 72 SQLite field values, and 0 across 520 decoded JSON strings including keys. These are overlapping checks, not independent samples. The checks covered common provider key prefixes, private key headers, HTTP authorization, JWTs, credential-bearing URLs and credential assignments; email, phone, selected Brazilian and US ID formats, IPv4, web URLs, handles and home-directory paths.

The scan cannot reliably recognize names, unmarked secrets, nuanced free text, other formats, obfuscated or fragmented content. It did not reconstruct deleted records or establish whether submissions were genuine. No credential was tested. There is **no verified end to potential access** and no evidence here establishing misuse or ruling it out.

## Response for the repository owner

1. Treat the original public upload as the start of possible disclosure. Privately establish the push and visibility timeline from hosting records; preserve available audit evidence and review access, forks, releases and cached artifacts. Keep the database and record excerpts out of tickets and logs.
2. If any credential may have been included, revoke it immediately at the issuer, replace it, invalidate derived sessions, verify the old access is rejected and review provider activity for misuse. Do not wait for a history rewrite.
3. Have the data owner assess confidentiality, affected people and any notification duties with security and privacy leads. If removal is warranted, separately authorize a coordinated history cleanup with the host, fork owners and clone holders. Verify reachable refs afterward; outside copies may persist.
4. Keep state and backups outside version control. Enforce checks against database files, journals and secrets before publication. These steps are recommendations, not a claim that containment or notification has occurred.

## Scope and reproduction

From the repository root, these metadata checks distinguish merged deletions from distinct database objects. Use full history: path simplification can otherwise hide the addition.

```sh
git log --all --full-history --format='%h %cs' -- data/studio.db
git log --all --full-history -m --raw --no-renames --format='%h %cI %p' -- data/studio.db
git rev-list --objects --full-history --all -- data/studio.db
git log --remotes --full-history --format='%h %cs' -- data/studio.db
git ls-files data
```

The index listed no files under `data/`. Across the available refs there was one distinct blob at this path, with no committed WAL, SHM or rollback journal found beside it. This does not cover missing refs, other copies under arbitrary names, exports, uncommitted data or transactions present only in an untracked WAL.

The screen checked the original bytes, then used Python `sqlite3.deserialize` in memory with `trusted_schema=OFF` and `query_only=ON`. The main file had a WAL-mode header. Only the in-memory SQLite input copy had its two journal-format bytes switched to rollback format so SQLite could read it without a sidecar. This did not recover any WAL contents. The historical file reported 0 freelist pages; this does not exclude residual bytes.

<!-- markdownlint-disable MD033 -->
<details>
<summary>Repeat the counts-only check locally (Python with SQLite deserialize support)</summary>

Use a binary-safe pipe in Bash. Never run the left side by itself, log the stream or redirect it to a file. The check accepts only the pinned Git object, never a database path. Run only in a trusted checkout after reviewing this document.

```sh
git cat-file blob 8b26a36:data/studio.db | python -I -B -m doctest docs/DATABASE-EXPOSURE.md
```

The patterns below are indicators, not an exhaustive detector. They run directly on the complete byte stream and on normalized text from each SQLite field and decoded JSON string. The code emits only counts by fixed category. It does not import historical application code, run SQL from values or use stored URLs or credentials.

```pycon
>>> import collections, contextlib, hashlib, json, re, sqlite3, sys, unicodedata
>>> rules = {
...     'provider': r'(?:sk-(?:proj-|ant-)?[\w-]{16,}|gh[pousr]_[\w]{20,}|github_pat_[\w]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{30,}|xox[baprs]-[\w-]{10,}|hf_\w{20,}|[rs]k_live_\w{12,})',
...     'auth': r'(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:Bearer|Basic)\s+[\w./+=-]{6,}|eyJ[\w-]{6,}\.[\w-]{6,}\.[\w-]{6,}|\w+://[^\s/:@]+:[^\s/@]+@)',
...     'assignment': r'''(?:api[_ -]?key|token|password|passwd|secret|authorization|cookie|private[_ -]?key|senha)["']?\s*[:=]\s*["']?[^\s,"'{}]{3,}''',
...     'email': r'[\w.+%-]+@[\w.-]+\.[a-z]{2,}',
...     'phone': r'(?<!\w)(?:\+\d[\d .()-]{7,18}\d|\(?\d{2,3}\)?[ .-]?\d{4,5}[- .]\d{4}|\(\d{3}\) ?\d{3}[- .]\d{4}|\d{3}[- .]\d{3}[- .]\d{4}|\d{10,11})(?!\w)',
...     'national_id': r'(?<!\w)(?:\d{3}\.\d{3}\.\d{3}-\d{2}|\d{3}-\d{2}-\d{4}|\d{9})(?!\w)',
...     'network': r'(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])|https?://',
...     'handle_or_home': r'(?<!\w)@[\w.]{2,}|(?:[a-z]:)?[/\\](?:users|home)[/\\][^/\\\s]+',
... }
>>> def screen(items):
...     totals = collections.Counter()
...     for item in items:
...         binary = isinstance(item, bytes)
...         text = item if binary else unicodedata.normalize('NFKC', str(item))
...         for category, pattern in rules.items():
...             expr = pattern.encode('ascii') if binary else pattern
...             totals[category] += sum(1 for _ in re.finditer(expr, text, re.I))
...     return dict(totals)
>>> def strings(value):
...     if isinstance(value, str):
...         yield value
...     elif isinstance(value, dict):
...         yield from value.keys()
...         for child in value.values():
...             yield from strings(child)
...     elif isinstance(value, list):
...         for child in value:
...             yield from strings(child)
>>> def inspect_blob(raw):
...     if len(raw) != 57344 or hashlib.sha1(b'blob 57344\0' + raw, usedforsecurity=False).hexdigest() != 'a0b3cd1abd386740c9ec5d6738df7b397a4a001c':
...         raise ValueError('Unexpected input')
...     hits = screen([raw])
...     wal = raw[18:20] == b'\x02\x02'
...     image = raw[:18] + b'\x01\x01' + raw[20:] if wal else raw
...     with contextlib.closing(sqlite3.connect(':memory:')) as db:
...         db.execute('PRAGMA trusted_schema=OFF')
...         db.execute('PRAGMA query_only=ON')
...         db.execute('PRAGMA temp_store=MEMORY')
...         db.deserialize(image)
...         if db.execute('PRAGMA trusted_schema').fetchone() != (0,) or db.execute('PRAGMA query_only').fetchone() != (1,):
...             raise ValueError('Unsafe connection')
...         schema = db.execute("SELECT name, type, rootpage FROM sqlite_schema WHERE type != 'index'").fetchall()
...         if {name for name, kind, page in schema if kind == 'table' and page > 0} != {'projects', 'documents', 'runs'} or len(schema) != 3:
...             raise ValueError('Unexpected schema')
...         projects = db.execute('SELECT * FROM main.projects NOT INDEXED').fetchall()
...         documents = db.execute('SELECT * FROM main.documents NOT INDEXED').fetchall()
...         runs = db.execute('SELECT * FROM main.runs NOT INDEXED').fetchall()
...         free = db.execute('PRAGMA freelist_count').fetchone()[0]
...     fields = [v for row in projects + documents + runs for v in row]
...     payloads = [json.loads(row[-1]) for row in runs]
...     decoded = list(strings(payloads))
...     return dict(wal_header=int(wal), free_pages=free, projects=len(projects), documents=len(documents), runs=len(runs),
...                 descriptions=sum(bool(r[2]) for r in projects), bodies=sum(bool(r[3]) for r in documents),
...                 prompts=sum(bool(p.get('prompt')) for p in payloads), outputs=sum(bool(p.get('output')) for p in payloads),
...                 local_runs=sum(p.get('mode') == 'local' for p in payloads), live_runs=sum(p.get('mode') == 'live' for p in payloads),
...                 traces=sum(bool(p.get('trace_id')) for p in payloads), fields=len(fields), decoded_strings=len(decoded),
...                 byte_matches=hits, field_matches=screen(fields), decoded_matches=screen(decoded))
>>> try:
...     counts = inspect_blob(sys.stdin.buffer.read(57345))
... except Exception:
...     raise RuntimeError('Screen incomplete; details withheld') from None
>>> print(counts, file=sys.stderr)

```

</details>
<!-- markdownlint-enable MD033 -->
