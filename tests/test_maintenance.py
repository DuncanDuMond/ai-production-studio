"""Operator CLI tests: all database content is synthetic and temporary."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import pytest

from studio.store import Store

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def sandbox():
    # Respect the caller's scratch root; never read an operator's real database.
    scratch = Path(os.environ.get("TMPDIR", tempfile.gettempdir()))
    with tempfile.TemporaryDirectory(prefix="studio-maintenance-", dir=scratch) as folder:
        yield Path(folder)


def cli(*arguments, ok=True):
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-m", "studio.maintenance", *map(str, arguments)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == (0 if ok else 2), (result.stdout, result.stderr)
    return json.loads(result.stdout) if ok else result.stderr


def make_store(folder):
    path = folder / "live.db"
    store = Store(path)
    project = store.create_project("Synthetic project", "No real data")
    store.create_document(project["id"], "Synthetic document", "retained content")
    return path, store, project["id"]


def contents(path):
    with closing(sqlite3.connect(path)) as connection:
        return {
            name: connection.execute(f'SELECT * FROM "{name}" ORDER BY id').fetchall()
            for name in ("projects", "documents", "runs")
        }


def test_backup_includes_committed_wal_and_restore_preserves_all_data(sandbox):
    database, _, project = make_store(sandbox)
    backup_dir = sandbox / "backups"
    backup_dir.mkdir()
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
            ("wal-run", project, "passed", "2000-01-01T00:00:00+00:00", 1.5, '{"synthetic":true}'),
        )
        writer.commit()
        assert Path(str(database) + "-wal").stat().st_size > 0
        expected = contents(database)
        report = cli("backup", "--database", database, "--backup-dir", backup_dir)
        snapshot = Path(report["snapshot"])
        assert snapshot.parent == backup_dir
        assert contents(snapshot) == expected
        assert Path(str(snapshot) + ".studio-backup.json").is_file()
        restored = sandbox / "restored.db"
        cli("restore", "--snapshot", snapshot, "--output", restored)
        assert contents(restored) == expected
        assert contents(database) == expected
        assert not Path(str(restored) + "-wal").exists()
        assert not Path(str(restored) + "-journal").exists()


def test_run_retention_defaults_to_preview_then_backed_up_scoped_apply(sandbox):
    database, store, project = make_store(sandbox)
    other = store.create_project("Other synthetic project", "unrelated")["id"]
    for run_id, owner, stamp in (
        ("old", project, "2000-01-01T00:00:00+00:00"),
        ("recent", project, "2999-01-01T00:00:00+00:00"),
        ("naive", project, "2000-01-01T00:00:00"),
        ("invalid", project, "not-a-date"),
        ("other-old", other, "2000-01-01T00:00:00+00:00"),
    ):
        store.save_run(
            {"id": run_id, "project_id": owner, "created_at": stamp, "status": "passed", "latency_ms": 1}
        )
    backups = sandbox / "backups"
    backups.mkdir()
    expected = contents(database)
    arguments = ("retain-runs", "--database", database, "--older-than-days", "30", "--project-id", project)
    preview = cli(*arguments)
    assert preview["dry_run"] is True
    assert preview["candidates"] == ["old"]
    assert preview["skipped_timestamps"] == 2
    assert contents(database) == expected
    assert list(backups.iterdir()) == []
    applied = cli(*arguments, "--backup-dir", backups, "--apply")
    assert applied["deleted"] == 1
    assert applied["dry_run"] is False
    snapshot = Path(applied["safety_backup"])
    assert contents(snapshot) == expected
    actual = contents(database)
    assert actual["projects"] == expected["projects"]
    assert actual["documents"] == expected["documents"]
    assert {row[0] for row in actual["runs"]} == {"recent", "naive", "invalid", "other-old"}
    restored = sandbox / "before-retention.db"
    cli("restore", "--snapshot", snapshot, "--output", restored)
    assert contents(restored) == expected


def age_snapshot(snapshot):
    marker = Path(str(snapshot) + ".studio-backup.json")
    record = json.loads(marker.read_text(encoding="utf-8"))
    record["created_at"] = "2000-01-01T00:00:00+00:00"
    marker.write_text(json.dumps(record), encoding="utf-8")


def test_backup_retention_only_prunes_checked_owned_snapshots_of_explicit_database(sandbox):
    database, _, _ = make_store(sandbox)
    backups = sandbox / "backups"
    backups.mkdir()
    old = Path(cli("backup", "--database", database, "--backup-dir", backups)["snapshot"])
    age_snapshot(old)
    young = Path(cli("backup", "--database", database, "--backup-dir", backups)["snapshot"])
    other_dir = sandbox / "other"
    other_dir.mkdir()
    other_db, _, _ = make_store(other_dir)
    other = Path(cli("backup", "--database", other_db, "--backup-dir", backups)["snapshot"])
    age_snapshot(other)
    nested_dir = backups / "nested"
    nested_dir.mkdir()
    nested = Path(cli("backup", "--database", database, "--backup-dir", nested_dir)["snapshot"])
    age_snapshot(nested)
    sidecar_snapshot = Path(cli("backup", "--database", database, "--backup-dir", backups)["snapshot"])
    age_snapshot(sidecar_snapshot)
    Path(str(sidecar_snapshot) + "-wal").write_bytes(b"unrelated sidecar sentinel")
    unrelated = backups / "operator-notes.txt"
    unrelated.write_bytes(b"never delete")
    orphan = backups / ("studio-backup-" + "a" * 32 + ".sqlite3")
    orphan.write_bytes(b"not owned")
    before = {path: path.read_bytes() for path in backups.rglob("*") if path.is_file()}
    args = ("retain-backups", "--database", database, "--backup-dir", backups, "--older-than-days", "30")
    preview = cli(*args)
    assert preview["dry_run"] is True
    assert preview["candidates"] == [str(old)]
    assert {path: path.read_bytes() for path in before} == before
    applied = cli(*args, "--apply")
    assert applied["deleted"] == 1
    assert not old.exists()
    assert not Path(str(old) + ".studio-backup.json").exists()
    for path, data in before.items():
        if path not in {old, Path(str(old) + ".studio-backup.json")}:
            assert path.read_bytes() == data
    assert all(
        path.exists() for path in (database, young, other, nested, sidecar_snapshot, unrelated, orphan)
    )


@pytest.fixture
def saved_snapshot(sandbox):
    database, store, project = make_store(sandbox)
    backups = sandbox / "backups"
    backups.mkdir()
    snapshot = Path(cli("backup", "--database", database, "--backup-dir", backups)["snapshot"])
    return database, store, project, backups, snapshot


@pytest.mark.parametrize("obstacle", ["file", "directory", "-wal", "-shm", "-journal"])
def test_restore_never_clobbers_destinations_or_sidecars(sandbox, saved_snapshot, obstacle):
    database, _, _, _, snapshot = saved_snapshot
    destination = sandbox / "restore.db"
    sentinel = destination if obstacle in {"file", "directory"} else Path(str(destination) + obstacle)
    if obstacle == "directory":
        sentinel.mkdir()
    else:
        sentinel.write_bytes(b"unrelated sentinel")
    original = contents(database)
    cli("restore", "--snapshot", snapshot, "--output", destination, ok=False)
    if obstacle == "directory":
        assert sentinel.is_dir()
    else:
        assert sentinel.read_bytes() == b"unrelated sentinel"
    if obstacle not in {"file", "directory"}:
        assert not destination.exists()
    assert contents(database) == original
    cli("restore", "--snapshot", snapshot, "--output", database, ok=False)
    assert contents(database) == original


@pytest.mark.parametrize("damage", ["checksum", "manifest", "missing-manifest", "-wal", "-shm", "-journal"])
def test_restore_rejects_unchecked_snapshots_without_creating_output(sandbox, saved_snapshot, damage):
    _, _, _, _, snapshot = saved_snapshot
    marker = Path(str(snapshot) + ".studio-backup.json")
    if damage == "checksum":
        with snapshot.open("ab") as stream:
            stream.write(b"tampered")
    elif damage == "manifest":
        marker.write_text("[]", encoding="utf-8")
    elif damage == "missing-manifest":
        marker.unlink()
    else:
        Path(str(snapshot) + damage).write_bytes(b"sidecar sentinel")
    output = sandbox / "rejected.db"
    before = {path: path.read_bytes() for path in snapshot.parent.iterdir() if path.is_file()}
    cli("restore", "--snapshot", snapshot, "--output", output, ok=False)
    assert not output.exists()
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("failure", ["missing", "corrupt", "foreign-key", "directory", "hardlink"])
def test_failed_backup_leaves_no_snapshot_or_source_changes(sandbox, failure):
    database = sandbox / "source.db"
    backups = sandbox / "backups"
    backups.mkdir()
    if failure == "corrupt":
        database.write_bytes(b"this is not SQLite")
    elif failure == "directory":
        database.mkdir()
    elif failure == "foreign-key":
        with closing(sqlite3.connect(database)) as connection:
            connection.executescript(
                "CREATE TABLE p (id PRIMARY KEY); CREATE TABLE c (id REFERENCES p(id));"
                "INSERT INTO c VALUES ('orphan');"
            )
    elif failure == "hardlink":
        real_db, _, _ = make_store(sandbox)
        os.link(real_db, database)
    before = database.read_bytes() if database.is_file() else None
    cli("backup", "--database", database, "--backup-dir", backups, ok=False)
    assert list(backups.iterdir()) == []
    if before is not None:
        assert database.read_bytes() == before
    elif failure == "missing":
        assert not database.exists()


@pytest.mark.parametrize("relative", ["database", "backup-dir", "output"])
def test_paths_are_explicit_and_absolute(sandbox, saved_snapshot, relative):
    database, _, _, backups, snapshot = saved_snapshot
    if relative == "output":
        cli("restore", "--snapshot", snapshot, "--output", "relative.db", ok=False)
    else:
        cli(
            "backup",
            "--database",
            "relative.db" if relative == "database" else database,
            "--backup-dir",
            "relative-backups" if relative == "backup-dir" else backups,
            ok=False,
        )
    assert not (ROOT / "relative.db").exists()
    assert not (ROOT / "relative-backups").exists()


def add_old_run(store, project, run_id="old"):
    store.save_run(
        {
            "id": run_id,
            "project_id": project,
            "created_at": "2000-01-01T00:00:00+00:00",
            "status": "passed",
            "latency_ms": 1,
        }
    )


@pytest.mark.parametrize("backup_problem", ["omitted", "missing", "file"])
def test_run_apply_requires_successful_safety_backup(sandbox, saved_snapshot, backup_problem):
    database, store, project, _, _ = saved_snapshot
    add_old_run(store, project)
    before = contents(database)
    args = ["retain-runs", "--database", database, "--older-than-days", "30", "--apply"]
    if backup_problem != "omitted":
        path = sandbox / "bad-backup-dir"
        if backup_problem == "file":
            path.write_bytes(b"unrelated sentinel")
        args += ["--backup-dir", path]
    cli(*args, ok=False)
    assert contents(database) == before


@pytest.mark.parametrize("command", ["retain-runs", "retain-backups"])
def test_delete_caps_abort_whole_operation_before_any_deletion(saved_snapshot, command):
    database, store, project, backups, snapshot = saved_snapshot
    add_old_run(store, project, "one")
    add_old_run(store, project, "two")
    age_snapshot(snapshot)
    second = Path(cli("backup", "--database", database, "--backup-dir", backups)["snapshot"])
    age_snapshot(second)
    before = contents(database)
    files = {path: path.read_bytes() for path in backups.iterdir()}
    args = (
        command,
        "--database",
        database,
        "--backup-dir",
        backups,
        "--older-than-days",
        "30",
        "--max-delete",
        "1",
    )
    for mode in ((), ("--apply",)):
        assert "--max-delete" in cli(*args, *mode, ok=False)
        assert contents(database) == before
        assert {path: path.read_bytes() for path in backups.iterdir()} == files


@pytest.mark.parametrize(
    "option,value",
    [
        ("--older-than-days", "0"),
        ("--older-than-days", "-1"),
        ("--older-than-days", "NaN"),
        ("--max-delete", "0"),
        ("--max-delete", "10001"),
    ],
)
def test_retention_rejects_unbounded_or_invalid_limits(saved_snapshot, option, value):
    database, _, _, _, _ = saved_snapshot
    args = ["retain-runs", "--database", database]
    if option != "--older-than-days":
        args += ["--older-than-days", "30"]
    cli(*args, option, value, ok=False)


@pytest.mark.parametrize("schema_change", ["trigger", "cascade"])
def test_retention_cannot_delete_unrelated_data_via_schema_side_effects(saved_snapshot, schema_change):
    database, store, project, backups, _ = saved_snapshot
    add_old_run(store, project)
    with closing(sqlite3.connect(database)) as connection:
        if schema_change == "trigger":
            connection.executescript(
                "CREATE TRIGGER dangerous AFTER DELETE ON runs BEGIN DELETE FROM documents; END;"
            )
        else:
            connection.executescript(
                "CREATE TABLE unrelated (id TEXT REFERENCES runs(id) ON DELETE CASCADE);"
                "INSERT INTO unrelated VALUES ('old');"
            )
    before = contents(database)
    cli(
        "retain-runs",
        "--database",
        database,
        "--older-than-days",
        "30",
        "--backup-dir",
        backups,
        "--apply",
        ok=False,
    )
    assert contents(database) == before
    if schema_change == "cascade":
        with closing(sqlite3.connect(database)) as connection:
            assert connection.execute("SELECT * FROM unrelated").fetchall() == [("old",)]


def altered_runs(database, change):
    """Modify only a synthetic Store's runs definition; keep its actual other tables."""
    with closing(sqlite3.connect(database)) as connection:
        sql = connection.execute("SELECT sql FROM sqlite_schema WHERE name='runs'").fetchone()[0]
        if change == "self-cascade":
            sql = sql.replace(
                "status TEXT NOT NULL", "status TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE"
            )
        elif change == "missing-fk":
            sql = sql.replace(" REFERENCES projects(id)", "")
        elif change == "fk-action":
            sql = sql.replace("REFERENCES projects(id)", "REFERENCES projects(id) ON DELETE CASCADE")
        elif change == "fk-target":
            sql = sql.replace("REFERENCES projects(id)", "REFERENCES documents(id)")
        elif change == "composite-pk":
            sql = sql.replace("id TEXT PRIMARY KEY", "id TEXT")
            sql = sql[:-1] + ", PRIMARY KEY(id, project_id))"
        connection.execute("DROP TABLE runs")
        connection.execute(sql)
        connection.commit()


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("change", ["self-cascade", "missing-fk", "fk-action", "fk-target", "composite-pk"])
def test_retention_refuses_non_store_keys_before_preview_or_apply(sandbox, change, apply):
    database, _, project = make_store(sandbox)
    altered_runs(database, change)
    with closing(sqlite3.connect(database)) as connection:
        # The recent run belongs to another project but references the old run.
        # A self-cascade would remove it despite both age and project scope.
        connection.execute(
            "INSERT INTO projects SELECT 'other', name, description, created_at FROM projects WHERE id=?",
            (project,),
        )
        owner = (
            connection.execute("SELECT id FROM documents").fetchone()[0] if change == "fk-target" else project
        )
        connection.executemany(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("old", owner, "old", "2000-01-01T00:00:00+00:00", 1, "{}"),
                (
                    "recent",
                    owner if change == "fk-target" else "other",
                    "old",
                    "2999-01-01T00:00:00+00:00",
                    1,
                    "{}",
                ),
            ],
        )
        connection.commit()
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    backups = sandbox / "backups"
    backups.mkdir()
    before = contents(database)
    args = [
        "retain-runs",
        "--database",
        database,
        "--older-than-days",
        "30",
        "--backup-dir",
        backups,
        "--project-id",
        project,
    ]
    if apply:
        args.append("--apply")
    assert "Unrecognized runs" in cli(*args, ok=False)
    assert contents(database) == before
    assert list(backups.iterdir()) == []


@pytest.mark.parametrize("change", ["self-cascade", "composite-pk"])
def test_retention_change_count_guard_rolls_back_ancillary_deletes(sandbox, monkeypatch, capsys, change):
    from studio import maintenance

    database, _, project = make_store(sandbox)
    altered_runs(database, change)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "INSERT INTO projects SELECT 'other', name, description, created_at FROM projects WHERE id=?",
            (project,),
        )
        connection.executemany(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("old", project, "old", "2000-01-01T00:00:00+00:00", 1, "{}"),
                (
                    "recent" if change == "self-cascade" else "old",
                    "other",
                    "old",
                    "2999-01-01T00:00:00+00:00",
                    1,
                    "{}",
                ),
            ],
        )
        connection.commit()
    before = contents(database)
    # Deliberately bypass the schema gate to exercise the independent transaction
    # guard: rowcount excludes FK cascades but includes duplicate-ID deletes.
    monkeypatch.setattr(maintenance, "run_candidates", lambda *args: (["old"], 0))
    backups = sandbox / "backups"
    backups.mkdir()
    assert (
        maintenance.main(
            [
                "retain-runs",
                "--database",
                str(database),
                "--older-than-days",
                "30",
                "--backup-dir",
                str(backups),
                "--apply",
            ]
        )
        == 2
    )
    assert "retention rolled back" in capsys.readouterr().err
    assert contents(database) == before
    snapshots = list(backups.glob("*.sqlite3"))
    assert len(snapshots) == 1
    assert contents(snapshots[0]) == before


def test_owned_name_collision_never_clobbers_snapshot_or_marker(sandbox, monkeypatch, capsys):
    from studio import maintenance

    database, _, _ = make_store(sandbox)
    snapshot = sandbox / ("studio-backup-" + "b" * 32 + ".sqlite3")
    marker = Path(str(snapshot) + ".studio-backup.json")
    marker.write_bytes(b"unrelated marker")
    monkeypatch.setattr(maintenance, "uuid4", lambda: type("FixedUUID", (), {"hex": "b" * 32})())
    assert maintenance.main(["backup", "--database", str(database), "--backup-dir", str(sandbox)]) == 2
    assert marker.read_bytes() == b"unrelated marker"
    assert not snapshot.exists()
    assert "maintenance error:" in capsys.readouterr().err
    marker.unlink()
    snapshot.write_bytes(b"unrelated snapshot")
    assert maintenance.main(["backup", "--database", str(database), "--backup-dir", str(sandbox)]) == 2
    assert snapshot.read_bytes() == b"unrelated snapshot"
    assert not marker.exists()


def test_backup_timeout_cleans_only_its_own_files(sandbox, monkeypatch, capsys):
    from studio import maintenance

    database, _, _ = make_store(sandbox)
    backups = sandbox / "backups"
    backups.mkdir()
    ticks = iter([0, maintenance.TIMEOUT + 1])
    monkeypatch.setattr(maintenance.time, "monotonic", lambda: next(ticks))
    assert maintenance.main(["backup", "--database", str(database), "--backup-dir", str(backups)]) == 2
    assert "timed out" in capsys.readouterr().err
    assert list(backups.iterdir()) == []
    assert contents(database)["documents"]


def test_run_retention_rolls_back_if_safety_snapshot_fails(saved_snapshot, monkeypatch, capsys):
    from studio import maintenance

    database, store, project, backups, _ = saved_snapshot
    add_old_run(store, project)
    before = contents(database)
    files = {path: path.read_bytes() for path in backups.iterdir()}

    def broken_copy(source, destination):
        destination.write_bytes(b"partial synthetic backup")
        raise sqlite3.DatabaseError("synthetic backup failure")

    monkeypatch.setattr(maintenance, "copy_database", broken_copy)
    assert (
        maintenance.main(
            [
                "retain-runs",
                "--database",
                str(database),
                "--older-than-days",
                "30",
                "--backup-dir",
                str(backups),
                "--apply",
            ]
        )
        == 2
    )
    assert "synthetic backup failure" in capsys.readouterr().err
    assert contents(database) == before
    assert {path: path.read_bytes() for path in backups.iterdir()} == files


def test_concurrent_writer_blocks_retention_without_partial_deletion(saved_snapshot, monkeypatch, capsys):
    from studio import maintenance

    database, store, project, backups, _ = saved_snapshot
    add_old_run(store, project)
    before = contents(database)
    files = {path: path.read_bytes() for path in backups.iterdir()}
    monkeypatch.setattr(maintenance, "TIMEOUT", 0.05)
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert (
            maintenance.main(
                [
                    "retain-runs",
                    "--database",
                    str(database),
                    "--older-than-days",
                    "30",
                    "--backup-dir",
                    str(backups),
                    "--apply",
                ]
            )
            == 2
        )
        writer.rollback()
    assert "locked" in capsys.readouterr().err
    assert contents(database) == before
    assert {path: path.read_bytes() for path in backups.iterdir()} == files


def test_retention_normalizes_timezones_and_keeps_cutoff_boundary(sandbox, monkeypatch, capsys):
    from datetime import datetime, timezone

    from studio import maintenance

    database, store, project = make_store(sandbox)
    for run_id, stamp in (
        ("before", "2000-01-01T00:00:00+01:00"),
        ("equal", "2000-01-01T00:00:00+00:00"),
        ("after", "2000-01-01T00:00:00-01:00"),
    ):
        store.save_run(
            {"id": run_id, "project_id": project, "created_at": stamp, "status": "passed", "latency_ms": 1}
        )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2000, 1, 31, tzinfo=timezone.utc)

    monkeypatch.setattr(maintenance, "datetime", Clock)
    assert maintenance.main(["retain-runs", "--database", str(database), "--older-than-days", "30"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"] == ["before"]
    assert len(contents(database)["runs"]) == 3


def test_backup_uses_uri_escaped_paths_and_excludes_uncommitted_wal(sandbox):
    special = sandbox / "space # percent % Unicode é"
    special.mkdir()
    database, _, project = make_store(special)
    with closing(sqlite3.connect(database)) as writer:
        writer.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
            ("uncommitted", project, "passed", "2000-01-01T00:00:00Z", 1, "{}"),
        )
        snapshot = Path(cli("backup", "--database", database, "--backup-dir", special)["snapshot"])
        assert contents(snapshot)["runs"] == []
        writer.rollback()


def test_backup_retention_skips_checksum_failures_and_hardlinked_manifests(saved_snapshot):
    database, _, _, backups, snapshot = saved_snapshot
    age_snapshot(snapshot)
    with snapshot.open("ab") as stream:
        stream.write(b"tampered")
    second = Path(cli("backup", "--database", database, "--backup-dir", backups)["snapshot"])
    age_snapshot(second)
    marker = Path(str(second) + ".studio-backup.json")
    os.link(marker, backups / "unrelated-hardlink.txt")
    before = {path: path.read_bytes() for path in backups.iterdir()}
    result = cli(
        "retain-backups",
        "--database",
        database,
        "--backup-dir",
        backups,
        "--older-than-days",
        "30",
        "--apply",
    )
    assert result["deleted"] == 0
    assert result["skipped"] == 2
    assert {path: path.read_bytes() for path in backups.iterdir()} == before


def test_reparse_points_are_rejected_before_connecting(sandbox, monkeypatch, capsys):
    from types import SimpleNamespace

    from studio import maintenance

    database, _, _ = make_store(sandbox)
    original = Path.lstat

    def simulated_reparse(path):
        result = original(path)
        if path == database:
            return SimpleNamespace(st_mode=result.st_mode, st_file_attributes=0x400)
        return result

    monkeypatch.setattr(Path, "lstat", simulated_reparse)
    assert maintenance.main(["backup", "--database", str(database), "--backup-dir", str(sandbox)]) == 2
    assert "reparse points" in capsys.readouterr().err
    assert not list(sandbox.glob("studio-backup-*"))


@pytest.mark.parametrize("name", ["restore.db:stream", "restore.db.", "restore.db ", "NUL", "CON.txt"])
def test_portable_paths_refuse_windows_aliases_and_alternate_streams(sandbox, name):
    from studio import maintenance

    with pytest.raises(maintenance.MaintenanceError, match="portable"):
        maintenance.explicit_path(sandbox / name)
