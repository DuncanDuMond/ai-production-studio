# Operator-only SQLite maintenance

`python -m studio.maintenance` is a local, standard-library CLI. It is not an HTTP
endpoint, scheduled deletion job, or application startup hook. It never discovers
a database from environment configuration: every command requires explicit
absolute paths. Use the existing project Python 3.11/3.12 environment; do not run
maintenance against production as part of a test or dependency update.

## Before operating

- Identify the actual SQLite database and its storage mount. Stop the application
  and other writers before retention or recovery. Online **backup** is supported
  through SQLite's backup API, including committed WAL data.
- Use existing, private local directories outside the repository, Docker build
  context, public/synced folders and web roots. Create and permission the backup
  directory yourself. Restrict its Windows ACLs; POSIX files are created with
  mode `0600`. Windows mode bits are not a substitute for ACLs.
- Paths must be absolute, with no `..`, symlinks/junctions/reparse points,
  hardlinked files, Windows device names, alternate streams, or trailing-dot/
  trailing-space aliases. Parent directories must already exist. Filesystem
  paths must be trusted: do not let another user rename/replace files or parents
  while a command runs. Path checks are not a hostile-filesystem sandbox.
- Backups contain the same sensitive prompts, documents and payloads as the
  database. Protect the snapshot **and** its ownership manifest, which contains
  the original absolute source path. Neither is encrypted or authenticated by
  this CLI. The SHA-256 checksum detects content changes, not a hostile actor
  who can rewrite both files. Keep independently protected/off-host copies.
- Do not copy only the live `.db` file: newer committed records may still be in
  `-wal`. Do not remove a live database's `-wal`, `-shm` or `-journal` files.
  SQLite may create/update its own locking sidecars even for read-only access;
  a dry run promises no logical row changes, not byte-identical WAL/SHM files.

Examples below use Windows paths and the existing repository interpreter. On
POSIX use `.venv/bin/python` and replace all paths with absolute local paths.
The example `C:/StudioPrivate/backups` directory must already exist. Substitute
real, explicitly reviewed paths; these are examples, not commands run by CI.

## Create a checked snapshot

```console
.venv/Scripts/python.exe -m studio.maintenance backup --database C:/StudioPrivate/studio.db --backup-dir C:/StudioPrivate/backups
```

Success prints JSON with `snapshot`, a new
`studio-backup-<32 lowercase hex characters>.sqlite3` path. Keep it together with
`<snapshot>.studio-backup.json`; do not rename either. Each snapshot is created
exclusively, never overwritten. Its manifest records the format version,
source path, UTC creation time, size and checksum. A collision refuses the
operation instead of reusing an existing snapshot or manifest.

The CLI opens the existing source with SQLite `mode=ro` (never creates a missing
source), uses `Connection.backup`, makes the destination a standalone
DELETE-journal database, then runs `PRAGMA integrity_check` and
`PRAGMA foreign_key_check`. The completed pair is checked again before success
is reported. Committed WAL pages are included; uncommitted transactions are not.
The SQLite copy loop and lock waits are bounded to approximately ten seconds;
large/busy databases can fail safely and require a quieter maintenance window.
Checksumming/integrity validation may take longer; this is not an overall process
time limit. Failed copies clean up only the files created by that operation.
A power loss can leave an incomplete pair, which is not an accepted snapshot.
No directory-fsync/power-loss durability or remote filesystem guarantee is made.

## Restore into a new path and validate before cutover

1. Stop all application/worker processes and confirm the old database is no
   longer being written. Preserve the old database and its sidecars intact.
2. Choose the exact snapshot from a successful backup. The CLI requires its
   matching ownership manifest, checksum, integrity and foreign-key checks.
3. Restore to an **unused path**, not over the live database:

   ```console
   .venv/Scripts/python.exe -m studio.maintenance restore --snapshot C:/StudioPrivate/backups/studio-backup-0123456789abcdef0123456789abcdef.sqlite3 --output C:/StudioPrivate/recovery-verified.db
   ```

   The snapshot name above is illustrative; use the actual `snapshot` returned
   by backup. Restore refuses any existing output file/directory, and refuses
   even an absent output main file if `-wal`, `-shm` or `-journal` already exists
   beside that path. It reserves the new file with exclusive creation before
   copying. There is deliberately no force/overwrite flag.
4. The new file is independently checked for SQLite integrity and foreign keys
   before success JSON (`restored`) is printed. Check representative projects,
   documents and runs, including expected record counts, in an isolated recovery
   environment before pointing the application at that **new** path. Do not
   send recovered prompts to live providers during validation.
5. Cutover/configuration changes are a separate operator action, not performed
   by this CLI. Keep the original database and safety snapshots for rollback.
   If restoration fails, the CLI removes only its newly created output; inspect
   any crash remnants and choose another unused path rather than clobbering it.

## Run retention: preview first, then explicitly apply

```console
.venv/Scripts/python.exe -m studio.maintenance retain-runs --database C:/StudioPrivate/studio.db --older-than-days 90 --project-id PROJECT_ID --max-delete 1000
```

Without `--apply`, this is a dry run. JSON lists the cutoff, candidate run IDs,
`skipped_timestamps`, `deleted: 0` and `dry_run: true`. It makes no safety backup
and deletes nothing. Review that output privately before applying. `--project-id`
is optional; **omitting it targets old runs in all projects in the explicit DB**.
An unknown project is refused. SQL values are bound parameters, not shell/SQL
fragments.

```console
.venv/Scripts/python.exe -m studio.maintenance retain-runs --database C:/StudioPrivate/studio.db --older-than-days 90 --project-id PROJECT_ID --max-delete 1000 --backup-dir C:/StudioPrivate/backups --apply
```

Apply requires `--backup-dir` and completes a full checked **pre-deletion safety
snapshot** before any row deletion. The safety snapshot is returned as
`safety_backup` and can be restored with the same new-path recovery procedure.
If no rows qualify, no backup is needed/created, but apply still requires a valid
explicit backup directory. A failed apply may leave a valid safety backup; keep
it. A failed safety backup means no rows are deleted.

Retention uses an aware UTC clock and strict `created_at < now - days`. Aware
ISO-8601 offsets are normalized to UTC; timestamps exactly on the cutoff, future
timestamps, malformed values and timestamps without a timezone are retained.
Malformed/naive values are counted in `skipped_timestamps` for operator review.
`--older-than-days` must be a positive integer (maximum 365000). The deletion
cap defaults to 1000 and must be 1–10000. More candidates than the cap abort the
**entire** operation; the tool does not silently delete the first batch. Narrow
the project scope or deliberately review and increase the cap.

Apply holds `BEGIN IMMEDIATE` across selection, the safety backup (a separate
read connection), deletion and commit, so another writer cannot change the
selection/backup in between. Busy writers cause a bounded lock failure rather
than a partial deletion. Only selected IDs in the recognized `runs` table are
deleted; projects, documents, unknown tables and external files are not pruned.
Before either preview or apply, the `runs` table must have `id` as its sole
primary key and exactly Store's foreign key: `project_id` references
`projects(id)` with `NO ACTION` on update/delete and `NONE` match. Missing,
additional, redirected or modified foreign keys (including self-cascades) and
composite primary keys are refused. Runs-table triggers are refused, and a SQLite
authorizer prevents writes to other tables, including FK-cascade side effects.
Before commit, both the direct DELETE rowcount and the connection's total-change
delta must equal the selected count; ancillary deletes cause rollback even when
SQLite excludes them from the direct rowcount. Integrity/FK checks run before
and after deletion; failures roll back the transaction. No VACUUM, secure erase,
payload rewrite, application schema migration, or search/artifact cleanup occurs.
Deleted content can remain in SQLite free pages, WAL files and retained backups;
this is lifecycle retention, not a privacy-erasure guarantee.

## Backup retention: only this tool's checked snapshots

```console
.venv/Scripts/python.exe -m studio.maintenance retain-backups --database C:/StudioPrivate/studio.db --backup-dir C:/StudioPrivate/backups --older-than-days 30 --max-delete 1000
.venv/Scripts/python.exe -m studio.maintenance retain-backups --database C:/StudioPrivate/studio.db --backup-dir C:/StudioPrivate/backups --older-than-days 30 --max-delete 1000 --apply
```

This also defaults to dry run and uses the same positive age and deletion cap.
The source database must exist at the same explicit absolute path recorded in
the manifest (case-normalized on Windows). Only direct children of the specified
directory with the exact owned filename, valid matching manifest, matching source
path, valid size/checksum, SQLite integrity/FK checks, and creation time older
than the cutoff qualify. Age is from the checked manifest, **not filesystem
mtime**. Ownership/content and file identities are rechecked before each delete.

Apply removes only each selected snapshot and its matching manifest. It does
not recurse, glob-delete arbitrary databases, remove sidecars, delete the live
source, or touch snapshots of other databases. Unowned files, missing/broken
manifests, corrupt snapshots, links and snapshots with SQLite sidecars are left
alone; invalid owned-looking entries are counted in `skipped`. Inspect skipped
files manually, without assuming they are disposable. Changing the source path
makes old snapshots ineligible rather than broadening the match automatically.

Choose an age policy that preserves the recovery history you need. There is no
minimum-count guarantee: explicitly applying retention can remove every owned
snapshot older than the cutoff. Snapshot and manifest removal is not a
cross-file transaction; an I/O failure/interruption can leave an orphan manifest
or an already-deleted subset. The command returns failure in that case. Review
and run a fresh preview before continuing; it never compensates by deleting
unrelated files or recreating a deleted snapshot.

## Exit codes and local verification

Success returns 0 with JSON on stdout. Invalid arguments, refused paths,
validation/locking/SQLite/I/O failures return 2 with an error on stderr; do not
interpret a failed command as completed maintenance. Filesystem error messages
and JSON may contain local paths/run IDs: do not post raw output publicly.

```console
.venv/Scripts/python.exe -m pytest -q tests/test_maintenance.py
```

Tests use synthetic temporary databases only and exercise the public CLI,
committed and uncommitted WAL, restore fidelity, no-clobber/sidecar refusals,
checksums and invalid DBs, default dry runs, scoped apply, rollback, locking,
backup failures and deletion caps. Set `TMPDIR` to a private scratch directory
when required by the host; the fixture removes its temporary directories.
This suite does not perform a real-data backup, application cutover, external
upload, paid API call or production deletion.
