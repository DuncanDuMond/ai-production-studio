"""Local operator-only SQLite maintenance. No application imports or service endpoints."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from uuid import uuid4

SIDECARS = ("-wal", "-shm", "-journal")
MANIFEST = ".studio-backup.json"
FORMAT = "studio.sqlite-backup.v1"
SNAPSHOT_NAME = re.compile(r"studio-backup-[0-9a-f]{32}\.sqlite3\Z")
TIMEOUT = 10


class MaintenanceError(Exception):
    """A refused or unsuccessful maintenance operation."""


def explicit_path(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise MaintenanceError("Use an absolute path without '..'.")
    if any(
        ":" in part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
        for part in path.parts
        if part != path.anchor
    ):
        raise MaintenanceError("Use portable filenames, not device names, aliases or alternate streams.")
    # Do not resolve() first: it would hide links/junctions from the safety check.
    for component in (*reversed(path.parents), path):
        if os.path.lexists(component):
            info = component.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise MaintenanceError("Symlinks and reparse points are not supported.")
    return path


def regular_file(path):
    explicit_path(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise MaintenanceError("Expected a regular, non-hardlinked file.")
    return info


def check_sidecars(path, *, allow=False):
    for suffix in SIDECARS:
        sidecar = Path(str(path) + suffix)
        if os.path.lexists(sidecar):
            if not allow:
                raise MaintenanceError("Destination or snapshot has SQLite sidecars; refusing it.")
            regular_file(sidecar)


def database_path(value):
    path = explicit_path(value)
    regular_file(path)
    check_sidecars(path, allow=True)
    return path


def directory_path(value):
    path = explicit_path(value)
    if not path.is_dir():
        raise MaintenanceError("The explicit backup directory must already exist.")
    return path


def connect(path, mode="ro"):
    connection = sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True, timeout=TIMEOUT)
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def validate(connection):
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise MaintenanceError("SQLite integrity_check failed.")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise MaintenanceError("SQLite foreign_key_check failed.")


def identity(path):
    info = regular_file(path)
    return info.st_dev, info.st_ino


def reserve(path):
    explicit_path(path)
    directory_path(path.parent)
    check_sidecars(path)
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(descriptor)
    return identity(path)


def remove_owned(path, token):
    # Cleanup must never remove a file substituted for the one we created.
    if os.path.lexists(path) and identity(path) == token:
        path.unlink()


def copy_database(source, destination):
    deadline = time.monotonic() + TIMEOUT

    def progress(status, remaining, total):
        if time.monotonic() >= deadline:
            raise MaintenanceError("SQLite backup timed out; no completed snapshot was published.")

    with closing(connect(source)) as reader, closing(connect(destination, "rw")) as writer:
        reader.backup(writer, pages=256, progress=progress, sleep=0.05)
        # Publish a standalone DB, not a main file dependent on WAL sidecars.
        if writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise MaintenanceError("Could not make a standalone snapshot.")
        validate(writer)
    check_sidecars(destination)
    with destination.open("r+b") as stream:
        os.fsync(stream.fileno())


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def parse_timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            return None
        return stamp.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def backup(database, backup_dir):
    database = database_path(database)
    backup_dir = directory_path(backup_dir)
    snapshot = backup_dir / f"studio-backup-{uuid4().hex}.sqlite3"
    manifest = Path(str(snapshot) + MANIFEST)
    owned = []
    try:
        owned.append((snapshot, reserve(snapshot)))
        owned.append((manifest, reserve(manifest)))
        copy_database(database, snapshot)
        record = {
            "format": FORMAT,
            "snapshot": snapshot.name,
            "source": str(database),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "sha256": digest(snapshot),
            "size_bytes": snapshot.stat().st_size,
        }
        with manifest.open("w", encoding="utf-8") as stream:
            json.dump(record, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        checked_snapshot(snapshot)
        return {"snapshot": str(snapshot)}
    except BaseException:
        for path, token in reversed(owned):
            remove_owned(path, token)
        raise


def checked_snapshot(value):
    snapshot = explicit_path(value)
    if not SNAPSHOT_NAME.fullmatch(snapshot.name):
        raise MaintenanceError("Expected a maintenance-owned snapshot name.")
    info = regular_file(snapshot)
    check_sidecars(snapshot)
    manifest = Path(str(snapshot) + MANIFEST)
    regular_file(manifest)
    check_sidecars(manifest)
    if manifest.stat().st_size > 16384:
        raise MaintenanceError("Invalid snapshot ownership manifest.")
    try:
        record = json.loads(manifest.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as error:
        raise MaintenanceError("Invalid snapshot ownership manifest.") from error
    if (
        not isinstance(record, dict)
        or record.get("format") != FORMAT
        or record.get("snapshot") != snapshot.name
        or not isinstance(record.get("source"), str)
        or not Path(record["source"]).is_absolute()
        or parse_timestamp(record.get("created_at")) is None
        or record.get("size_bytes") != info.st_size
        or record.get("sha256") != digest(snapshot)
    ):
        raise MaintenanceError("Snapshot ownership or checksum validation failed.")
    with closing(connect(snapshot)) as connection:
        validate(connection)
    return record


def restore(snapshot, output):
    snapshot = explicit_path(snapshot)
    checked_snapshot(snapshot)
    output = explicit_path(output)
    token = reserve(output)
    try:
        copy_database(snapshot, output)
        return {"restored": str(output)}
    except BaseException:
        remove_owned(output, token)
        raise


def bounded_integer(value, maximum):
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Expected a positive integer.") from error
    if not 1 <= number <= maximum:
        raise argparse.ArgumentTypeError(f"Expected an integer between 1 and {maximum}.")
    return number


def retention_options(command):
    command.add_argument("--database", required=True)
    command.add_argument(
        "--older-than-days", required=True, type=lambda value: bounded_integer(value, 365000)
    )
    command.add_argument("--max-delete", default=1000, type=lambda value: bounded_integer(value, 10000))
    command.add_argument("--apply", action="store_true", help="Actually delete; otherwise preview only.")


def run_candidates(connection, cutoff, project_id, maximum):
    schema = connection.execute("SELECT type, sql FROM sqlite_schema WHERE name='runs'").fetchone()
    columns = connection.execute("PRAGMA table_info(runs)").fetchall()
    if (
        not schema
        or schema[0] != "table"
        or "VIRTUAL" in schema[1].upper()
        or {column[1] for column in columns}
        != {"id", "project_id", "status", "created_at", "latency_ms", "payload"}
        or [(column[1], column[5]) for column in columns if column[5]] != [("id", 1)]
        # Match Store's sole FK exactly; unexpected/self-referential actions can
        # change runs outside the selected IDs without affecting cursor.rowcount.
        or connection.execute("PRAGMA foreign_key_list(runs)").fetchall()
        != [(0, 0, "projects", "project_id", "id", "NO ACTION", "NO ACTION", "NONE")]
    ):
        raise MaintenanceError("Unrecognized runs table; refusing retention.")
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND tbl_name='runs'").fetchone():
        raise MaintenanceError("Runs table has triggers; refusing retention.")
    query = "SELECT id, created_at FROM runs"
    parameters = ()
    if project_id is not None:
        if not connection.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
            raise MaintenanceError("Unknown project ID; refusing retention.")
        query += " WHERE project_id=?"
        parameters = (project_id,)
    candidates, skipped = [], 0
    for run_id, created_at in connection.execute(query, parameters):
        stamp = parse_timestamp(created_at)
        if stamp is None:
            skipped += 1
        elif stamp < cutoff:
            if not isinstance(run_id, str):
                raise MaintenanceError("Invalid run ID; refusing retention.")
            candidates.append(run_id)
            if len(candidates) > maximum:
                raise MaintenanceError("Candidate count exceeds --max-delete; nothing deleted.")
    return sorted(candidates), skipped


def runs_only(action, table, column, database, trigger):
    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
        if action != sqlite3.SQLITE_DELETE or table != "runs" or database != "main" or trigger is not None:
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def retain_runs(args):
    database = database_path(args.database)
    backup_dir = directory_path(args.backup_dir) if args.backup_dir is not None else None
    if args.apply and backup_dir is None:
        raise MaintenanceError("--apply requires an explicit --backup-dir for the safety backup.")
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.older_than_days)
    with closing(connect(database, "rw" if args.apply else "ro")) as connection:
        # Prevent another writer changing the selection or backup until commit.
        connection.execute("BEGIN IMMEDIATE" if args.apply else "BEGIN")
        validate(connection)
        candidates, skipped = run_candidates(connection, cutoff, args.project_id, args.max_delete)
        report = {
            "dry_run": not args.apply,
            "cutoff": cutoff.isoformat(),
            "candidates": candidates,
            "skipped_timestamps": skipped,
            "deleted": 0,
        }
        if not args.apply or not candidates:
            return report
        # Use a second reader: backup() on this write transaction would deadlock.
        report["safety_backup"] = backup(database, backup_dir)["snapshot"]
        connection.set_authorizer(runs_only)
        changes_before = connection.total_changes
        deleted = connection.executemany(
            "DELETE FROM runs WHERE id=?", ((item,) for item in candidates)
        ).rowcount
        if deleted != len(candidates) or connection.total_changes - changes_before != len(candidates):
            raise MaintenanceError("Run selection changed; retention rolled back.")
        validate(connection)
        connection.commit()
        report["deleted"] = deleted
        return report


def retain_backups(args):
    database = database_path(args.database)
    backup_dir = directory_path(args.backup_dir)
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.older_than_days)
    candidates, skipped = [], 0
    for snapshot in sorted(backup_dir.iterdir()):
        if not SNAPSHOT_NAME.fullmatch(snapshot.name) or snapshot == database:
            continue
        try:
            record = checked_snapshot(snapshot)
            if os.path.normcase(record["source"]) != os.path.normcase(str(database)):
                continue
            if parse_timestamp(record["created_at"]) >= cutoff:
                continue
            manifest = Path(str(snapshot) + MANIFEST)
            candidates.append((snapshot, record, identity(snapshot), identity(manifest)))
        except (MaintenanceError, OSError, sqlite3.Error):
            skipped += 1
            continue
        if len(candidates) > args.max_delete:
            raise MaintenanceError("Candidate count exceeds --max-delete; nothing deleted.")
    report = {
        "dry_run": not args.apply,
        "cutoff": cutoff.isoformat(),
        "candidates": [str(item[0]) for item in candidates],
        "skipped": skipped,
        "deleted": 0,
    }
    if args.apply:
        for snapshot, record, snapshot_token, manifest_token in candidates:
            manifest = Path(str(snapshot) + MANIFEST)
            # Recheck ownership/content and links immediately before deletion.
            if (
                checked_snapshot(snapshot) != record
                or identity(snapshot) != snapshot_token
                or identity(manifest) != manifest_token
            ):
                raise MaintenanceError("Snapshot changed during retention; refusing it.")
            snapshot.unlink()
            manifest.unlink()
            report["deleted"] += 1
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("backup", help="Create a checked, standalone owned snapshot.")
    command.add_argument("--database", required=True)
    command.add_argument("--backup-dir", required=True)
    command = commands.add_parser("restore", help="Restore a checked snapshot to a NEW path only.")
    command.add_argument("--snapshot", required=True)
    command.add_argument("--output", required=True)
    command = commands.add_parser(
        "retain-runs", help="Preview age-based run retention; --apply needs a safety backup."
    )
    retention_options(command)
    command.add_argument("--project-id", help="Limit to one project; otherwise all runs in this explicit DB.")
    command.add_argument("--backup-dir")
    command = commands.add_parser(
        "retain-backups", help="Preview/prune only checked snapshots of this database."
    )
    retention_options(command)
    command.add_argument("--backup-dir", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            report = backup(args.database, args.backup_dir)
        elif args.command == "restore":
            report = restore(args.snapshot, args.output)
        elif args.command == "retain-runs":
            report = retain_runs(args)
        else:
            report = retain_backups(args)
    except (MaintenanceError, OSError, sqlite3.Error) as error:
        print(f"maintenance error: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"command": args.command, **report}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
