"""Agent registry, prompt versions, approvals, rollbacks and evaluation history.

Agents are single-operator records. Each agent has immutable prompt versions;
a new version starts as a draft, must be approved to become active, and rollback
creates a new approved version carrying the target configuration. Evaluations
run the active version against a versioned dataset and store the report summary
and per-case results.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

SCHEMA_VERSION = 1
MAX_NAME_CHARS = 100
MAX_DESCRIPTION_CHARS = 1000
MAX_PROMPT_CHARS = 20000
MAX_PERSONALITY_CHARS = 2000
MAX_CONFIG_CHARS = 100_000
MAX_LIST_ITEMS = 1000

DEFAULT_DB_ENV = "STUDIO_AGENTS_DB"


class AgentError(Exception):
    """Base class for agent registry errors."""


class AgentNotFound(AgentError):
    """An agent or version does not exist."""


class AgentValidationError(AgentError):
    """A request failed validation."""


def default_agents_db() -> Path:
    return Path(os.environ.get(DEFAULT_DB_ENV, "data/agents.db"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load(value: str | None, default: Any) -> Any:
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise AgentValidationError("Stored JSON is invalid.") from exc


def _text(value: Any, field: str, max_length: int, *, required: bool = False) -> str:
    if value is not None and not isinstance(value, str):
        raise AgentValidationError(f"{field} must be a string.")
    cleaned = (value or "").strip()
    if required and not cleaned:
        raise AgentValidationError(f"{field} is required.")
    if len(cleaned) > max_length:
        raise AgentValidationError(f"{field} exceeds {max_length} characters.")
    return cleaned


def _mapping(value: Any, field: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AgentValidationError(f"{field} must be a JSON object.")
    try:
        encoded = _dump(value)
    except (TypeError, ValueError) as exc:
        raise AgentValidationError(f"{field} must be JSON serializable.") from exc
    if len(encoded) > MAX_CONFIG_CHARS:
        raise AgentValidationError(f"{field} exceeds {MAX_CONFIG_CHARS} characters.")
    return value


def _string_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise AgentValidationError(f"{field} must be a list of strings.")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise AgentValidationError(f"{field} must contain only strings.")
        item = item.strip()
        if item and item not in cleaned:
            cleaned.append(item)
    if len(cleaned) > MAX_LIST_ITEMS:
        raise AgentValidationError(f"{field} exceeds {MAX_LIST_ITEMS} items.")
    return cleaned


_SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    responsibility TEXT NOT NULL DEFAULT '',
    evaluation_datasets TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    active_version_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT
);

CREATE TABLE IF NOT EXISTS prompt_versions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    system_prompt TEXT NOT NULL DEFAULT '',
    personality TEXT NOT NULL DEFAULT '',
    model_config TEXT NOT NULL DEFAULT '{}',
    tools TEXT NOT NULL DEFAULT '[]',
    knowledge_sources TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'approved', 'superseded', 'rolled_back')),
    created_at TEXT NOT NULL,
    approved_at TEXT,
    notes TEXT NOT NULL DEFAULT '',
    UNIQUE(agent_id, version)
);

CREATE TABLE IF NOT EXISTS agent_runs (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    prompt_version_id TEXT NOT NULL,
    dataset_name TEXT NOT NULL,
    dataset_version INTEGER NOT NULL,
    engine TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    results TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS prompt_versions_agent
    ON prompt_versions(agent_id, version DESC);
CREATE INDEX IF NOT EXISTS agent_runs_agent
    ON agent_runs(agent_id, created_at DESC);
"""


def _version_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "agent_id": row["agent_id"],
        "version": row["version"],
        "system_prompt": row["system_prompt"],
        "personality": row["personality"],
        "model_config": _load(row["model_config"], {}),
        "tools": _load(row["tools"], []),
        "knowledge_sources": _load(row["knowledge_sources"], []),
        "status": row["status"],
        "created_at": row["created_at"],
        "approved_at": row["approved_at"],
        "notes": row["notes"],
    }


def _agent_dict(row: sqlite3.Row | None, active_version: sqlite3.Row | None = None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "responsibility": row["responsibility"],
        "evaluation_datasets": _load(row["evaluation_datasets"], []),
        "status": row["status"],
        "active_version_id": row["active_version_id"],
        "active_version": _version_dict(active_version) if active_version else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "archived_at": row["archived_at"],
    }


class AgentStore:
    """SQLite registry for agents, prompt versions and evaluation runs."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or default_agents_db())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            connection.executescript(_SCHEMA)
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(agents)")}
            if "evaluation_datasets" not in columns:
                connection.execute(
                    "ALTER TABLE agents ADD COLUMN evaluation_datasets TEXT NOT NULL DEFAULT '[]'"
                )
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    # -- agents ----------------------------------------------------------

    def create_agent(
        self,
        name: str,
        *,
        description: str = "",
        responsibility: str = "",
        system_prompt: str = "",
        personality: str = "",
        model_config: dict[str, Any] | None = None,
        tools: Sequence[str] | None = None,
        knowledge_sources: Sequence[str] | None = None,
        evaluation_datasets: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        name = _text(name, "Name", MAX_NAME_CHARS, required=True)
        description = _text(description, "Description", MAX_DESCRIPTION_CHARS)
        responsibility = _text(responsibility, "Responsibility", MAX_DESCRIPTION_CHARS)
        system_prompt = _text(system_prompt, "System prompt", MAX_PROMPT_CHARS)
        personality = _text(personality, "Personality", MAX_PERSONALITY_CHARS)
        model_config = _mapping(model_config, "Model config")
        tools_list = _string_list(tools, "Tools")
        knowledge_list = _string_list(knowledge_sources, "Knowledge sources")
        datasets_list = _string_list(evaluation_datasets, "Evaluation datasets")

        now = _now()
        agent_id = uuid.uuid4().hex
        version_id = uuid.uuid4().hex
        try:
            with self._connection() as connection:
                connection.execute(
                    """
                    INSERT INTO agents(id, name, description, responsibility, evaluation_datasets,
                                       status, active_version_id, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'active', NULL, ?, ?)
                    """,
                    (agent_id, name, description, responsibility, _dump(datasets_list), now, now),
                )
                connection.execute(
                    """
                    INSERT INTO prompt_versions(
                        id, agent_id, version, system_prompt, personality, model_config,
                        tools, knowledge_sources, status, created_at, approved_at, notes
                    ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, 'approved', ?, ?, '')
                    """,
                    (
                        version_id,
                        agent_id,
                        system_prompt,
                        personality,
                        _dump(model_config),
                        _dump(tools_list),
                        _dump(knowledge_list),
                        now,
                        now,
                    ),
                )
                connection.execute(
                    "UPDATE agents SET active_version_id = ?, updated_at = ? WHERE id = ?",
                    (version_id, now, agent_id),
                )
        except sqlite3.IntegrityError as exc:
            raise AgentValidationError(f"Agent name '{name}' already exists.") from exc
        return self.get_agent(agent_id)

    def list_agents(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute("SELECT * FROM agents ORDER BY created_at DESC, name ASC").fetchall()
            agents = []
            for row in rows:
                active = connection.execute(
                    "SELECT * FROM prompt_versions WHERE id = ?",
                    (row["active_version_id"],),
                ).fetchone()
                agents.append(_agent_dict(row, active))
            return agents

    def get_agent(self, agent_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
            if row is None:
                raise AgentNotFound("Agent not found.")
            active = connection.execute(
                "SELECT * FROM prompt_versions WHERE id = ?", (row["active_version_id"],)
            ).fetchone()
            agent = _agent_dict(row, active)
            assert agent is not None
            return agent

    def archive_agent(self, agent_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
            if row is None:
                raise AgentNotFound("Agent not found.")
            if row["status"] == "archived":
                pass
            else:
                connection.execute(
                    "UPDATE agents SET status = 'archived', archived_at = ?, updated_at = ? WHERE id = ?",
                    (_now(), _now(), agent_id),
                )
        return self.get_agent(agent_id)

    def delete_agent(self, agent_id: str) -> bool:
        with self._connection() as connection:
            cursor = connection.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
            return cursor.rowcount > 0

    # -- prompt versions --------------------------------------------------

    def versions(self, agent_id: str) -> list[dict[str, Any]]:
        self._require_agent(agent_id)
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM prompt_versions WHERE agent_id = ? ORDER BY version DESC",
                (agent_id,),
            ).fetchall()
            return [_version_dict(row) for row in rows]

    def propose_version(
        self,
        agent_id: str,
        *,
        system_prompt: str | None = None,
        personality: str | None = None,
        model_config: dict[str, Any] | None = None,
        tools: Sequence[str] | None = None,
        knowledge_sources: Sequence[str] | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        self._require_agent(agent_id)
        system_prompt = (
            _text(system_prompt, "System prompt", MAX_PROMPT_CHARS) if system_prompt is not None else None
        )
        personality = (
            _text(personality, "Personality", MAX_PERSONALITY_CHARS) if personality is not None else None
        )
        if model_config is not None:
            model_config = _mapping(model_config, "Model config")
        if tools is not None:
            tools = _string_list(tools, "Tools")
        if knowledge_sources is not None:
            knowledge_sources = _string_list(knowledge_sources, "Knowledge sources")

        with self._connection() as connection:
            current = connection.execute(
                "SELECT * FROM prompt_versions WHERE agent_id = ? AND id = (SELECT active_version_id FROM agents WHERE id = ?)",
                (agent_id, agent_id),
            ).fetchone()
            if current is None:
                raise AgentValidationError("Agent has no active prompt version.")
            next_version = connection.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS next FROM prompt_versions WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()["next"]
            version_id = uuid.uuid4().hex
            connection.execute(
                """
                INSERT INTO prompt_versions(
                    id, agent_id, version, system_prompt, personality, model_config,
                    tools, knowledge_sources, status, created_at, approved_at, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, NULL, ?)
                """,
                (
                    version_id,
                    agent_id,
                    next_version,
                    system_prompt if system_prompt is not None else current["system_prompt"],
                    personality if personality is not None else current["personality"],
                    _dump(model_config if model_config is not None else _load(current["model_config"], {})),
                    _dump(tools if tools is not None else _load(current["tools"], [])),
                    _dump(
                        knowledge_sources
                        if knowledge_sources is not None
                        else _load(current["knowledge_sources"], [])
                    ),
                    _now(),
                    notes[:1000],
                ),
            )
        return self._get_version(version_id)

    def approve_version(self, agent_id: str, version_id: str) -> dict[str, Any]:
        self._require_agent(agent_id)
        version = self._get_version(version_id)
        if version["agent_id"] != agent_id:
            raise AgentValidationError("Prompt version does not belong to this agent.")
        if version["status"] != "draft":
            raise AgentValidationError("Only draft versions can be approved.")
        now = _now()
        with self._connection() as connection:
            connection.execute(
                "UPDATE prompt_versions SET status = 'approved', approved_at = ? WHERE id = ?",
                (now, version_id),
            )
            connection.execute(
                """
                UPDATE prompt_versions SET status = 'superseded'
                WHERE agent_id = ? AND id != ? AND status = 'approved'
                """,
                (agent_id, version_id),
            )
            connection.execute(
                "UPDATE agents SET active_version_id = ?, updated_at = ? WHERE id = ?",
                (version_id, now, agent_id),
            )
        return self.get_agent(agent_id)

    def rollback(self, agent_id: str, target_version_id: str) -> dict[str, Any]:
        self._require_agent(agent_id)
        target = self._get_version(target_version_id)
        if target["agent_id"] != agent_id:
            raise AgentValidationError("Prompt version does not belong to this agent.")
        if target["status"] == "draft":
            raise AgentValidationError("Draft versions cannot be rollback targets.")
        with self._connection() as connection:
            active = connection.execute(
                "SELECT * FROM prompt_versions WHERE id = (SELECT active_version_id FROM agents WHERE id = ?)",
                (agent_id,),
            ).fetchone()
            next_version = connection.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS next FROM prompt_versions WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()["next"]
            new_id = uuid.uuid4().hex
            now = _now()
            if active is not None:
                connection.execute(
                    "UPDATE prompt_versions SET status = 'superseded' WHERE id = ?", (active["id"],)
                )
            connection.execute(
                """
                INSERT INTO prompt_versions(
                    id, agent_id, version, system_prompt, personality, model_config,
                    tools, knowledge_sources, status, created_at, approved_at, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'approved', ?, ?, ?)
                """,
                (
                    new_id,
                    agent_id,
                    next_version,
                    target["system_prompt"],
                    target["personality"],
                    _dump(target["model_config"]),
                    _dump(target["tools"]),
                    _dump(target["knowledge_sources"]),
                    now,
                    now,
                    f"Rollback to version {target['version']}.",
                ),
            )
            connection.execute(
                "UPDATE agents SET active_version_id = ?, updated_at = ? WHERE id = ?",
                (new_id, now, agent_id),
            )
        return self._get_version(new_id)

    # -- evaluation -------------------------------------------------------

    def evaluate(
        self,
        agent_id: str,
        dataset: str | Path | dict[str, Any],
        *,
        engine: str = "pydantic-ai",
        mode: str = "local",
        top_k: int = 3,
        knowledge_db: str | Path | None = None,
        allow_paid: bool = False,
    ) -> dict[str, Any]:
        from .engine import execute_run, retrieve_documents
        from .evaluation import load_dataset, run_benchmark

        agent = self.get_agent(agent_id)
        if agent["status"] == "archived":
            raise AgentValidationError("Archived agents cannot be evaluated.")
        if agent["active_version"] is None:
            raise AgentValidationError("Agent has no active prompt version.")
        version = agent["active_version"]
        if isinstance(dataset, (str, Path)):
            dataset = load_dataset(dataset)
        if not isinstance(dataset, dict) or not isinstance(dataset.get("cases"), list):
            raise AgentValidationError("Dataset must be an object with a cases list.")
        if not dataset["cases"]:
            raise AgentValidationError("Dataset must contain at least one case.")
        if not isinstance(dataset.get("name"), str) or not dataset["name"]:
            raise AgentValidationError("Dataset name is required.")
        if not isinstance(dataset.get("version"), int):
            raise AgentValidationError("Dataset version must be an integer.")
        if not 1 <= top_k <= 10:
            raise AgentValidationError("top_k must be between 1 and 10.")
        if engine not in {"pydantic-ai", "instructor", "ollama"}:
            raise AgentValidationError("Unsupported evaluation engine.")
        if mode not in {"local", "live"}:
            raise AgentValidationError("Evaluation mode must be local or live.")

        def execute(case: dict[str, Any], case_top_k: int):
            prompt = version["system_prompt"].strip()
            user_prompt = case.get("prompt", "")
            full_prompt = f"{prompt}\n\n{user_prompt}" if prompt else user_prompt
            documents = case.get("documents", [])
            retrieved = retrieve_documents(full_prompt, documents, case_top_k)
            result = execute_run(
                full_prompt,
                documents,
                mode=mode,
                engine=engine,
                top_k=case_top_k,
                allow_paid=allow_paid,
                knowledge_db=str(knowledge_db) if knowledge_db else None,
            )
            return result, retrieved, None

        report = run_benchmark(dataset, execute)
        status = (
            "passed"
            if report["totals"]["errors"] == 0
            and report["totals"]["complete_cases"] == report["totals"]["cases"]
            else "blocked"
        )
        run_id = uuid.uuid4().hex
        now = _now()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO agent_runs(
                    id, agent_id, prompt_version_id, dataset_name, dataset_version,
                    engine, mode, status, summary, results, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    agent_id,
                    version["id"],
                    str(report["dataset"]["name"]),
                    int(report["dataset"]["version"]),
                    engine,
                    mode,
                    status,
                    _dump({"totals": report["totals"], "aggregate": report["aggregate"]}),
                    _dump(report["results"]),
                    now,
                ),
            )
        return {
            "run_id": run_id,
            "agent_id": agent_id,
            "prompt_version_id": version["id"],
            "prompt_version": version["version"],
            "dataset": report["dataset"],
            "status": status,
            "totals": report["totals"],
            "aggregate": report["aggregate"],
            "results": report["results"],
        }

    def runs(self, agent_id: str) -> list[dict[str, Any]]:
        self._require_agent(agent_id)
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM agent_runs WHERE agent_id = ? ORDER BY created_at DESC",
                (agent_id,),
            ).fetchall()
            runs = []
            for row in rows:
                runs.append(
                    {
                        "id": row["id"],
                        "agent_id": row["agent_id"],
                        "prompt_version_id": row["prompt_version_id"],
                        "dataset_name": row["dataset_name"],
                        "dataset_version": row["dataset_version"],
                        "engine": row["engine"],
                        "mode": row["mode"],
                        "status": row["status"],
                        "created_at": row["created_at"],
                        "totals": _load(row["summary"], {}).get("totals"),
                        "aggregate": _load(row["summary"], {}).get("aggregate"),
                        "result_count": len(_load(row["results"], [])),
                    }
                )
            return runs

    def get_run(self, run_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise AgentNotFound("Evaluation run not found.")
            return {
                "id": row["id"],
                "agent_id": row["agent_id"],
                "prompt_version_id": row["prompt_version_id"],
                "dataset_name": row["dataset_name"],
                "dataset_version": row["dataset_version"],
                "engine": row["engine"],
                "mode": row["mode"],
                "status": row["status"],
                "created_at": row["created_at"],
                "totals": _load(row["summary"], {}).get("totals"),
                "aggregate": _load(row["summary"], {}).get("aggregate"),
                "results": _load(row["results"], []),
            }

    def export_agent(self, agent_id: str) -> dict[str, Any]:
        agent = self.get_agent(agent_id)
        return {
            "agent": {key: value for key, value in agent.items() if key != "active_version"},
            "active_version_id": agent["active_version_id"],
            "versions": self.versions(agent_id),
            "runs": self.runs(agent_id),
        }

    # -- helpers ----------------------------------------------------------

    def _require_agent(self, agent_id: str) -> sqlite3.Row:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
            if row is None:
                raise AgentNotFound("Agent not found.")
            return row

    def _get_version(self, version_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM prompt_versions WHERE id = ?", (version_id,)).fetchone()
            if row is None:
                raise AgentNotFound("Prompt version not found.")
            return _version_dict(row)

    def get_version(self, version_id: str) -> dict[str, Any]:
        return self._get_version(version_id)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m studio.agents", description="Manage the agent registry.")
    parser.add_argument("--db", help="Agents SQLite path (default: $STUDIO_AGENTS_DB or data/agents.db)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def json_flag(command: argparse.ArgumentParser) -> None:
        command.add_argument("--json", action="store_true", help="Emit JSON")

    create = subparsers.add_parser("create", help="Create an agent with an approved initial version")
    create.add_argument("name")
    create.add_argument("--description", default="")
    create.add_argument("--responsibility", default="")
    create.add_argument("--system-prompt", default="")
    create.add_argument("--personality", default="")
    create.add_argument("--model-config", default="{}")
    create.add_argument("--tools", default="", help="Comma-separated tool names")
    create.add_argument("--knowledge-sources", default="", help="Comma-separated sources")
    create.add_argument("--evaluation-datasets", default="", help="Comma-separated dataset paths/IDs")
    json_flag(create)

    subparsers.add_parser("list", help="List agents").add_argument("--json", action="store_true")

    show = subparsers.add_parser("show", help="Show an agent and its active version")
    show.add_argument("agent_id")
    show.add_argument("--json", action="store_true")

    versions = subparsers.add_parser("versions", help="List prompt versions")
    versions.add_argument("agent_id")
    versions.add_argument("--json", action="store_true")

    propose = subparsers.add_parser("propose", help="Create a draft prompt version")
    propose.add_argument("agent_id")
    propose.add_argument("--system-prompt")
    propose.add_argument("--personality")
    propose.add_argument("--model-config")
    propose.add_argument("--tools")
    propose.add_argument("--knowledge-sources")
    propose.add_argument("--notes", default="")
    json_flag(propose)

    approve = subparsers.add_parser("approve", help="Approve a draft version by number")
    approve.add_argument("agent_id")
    approve.add_argument("version", type=int)
    json_flag(approve)

    rollback = subparsers.add_parser("rollback", help="Create a new approved version from an old one")
    rollback.add_argument("agent_id")
    rollback.add_argument("version", type=int)
    json_flag(rollback)

    evaluate = subparsers.add_parser("evaluate", help="Evaluate the active version on a dataset")
    evaluate.add_argument("agent_id")
    evaluate.add_argument("--dataset", required=True)
    evaluate.add_argument("--engine", default="pydantic-ai", choices=["pydantic-ai", "instructor", "ollama"])
    evaluate.add_argument("--mode", default="local", choices=["local", "live"])
    evaluate.add_argument("--top-k", type=int, default=3)
    evaluate.add_argument("--knowledge-db")
    evaluate.add_argument("--allow-paid", action="store_true")
    json_flag(evaluate)

    runs = subparsers.add_parser("runs", help="List evaluation runs")
    runs.add_argument("agent_id")
    runs.add_argument("--json", action="store_true")

    delete = subparsers.add_parser("delete", help="Delete an agent and its versions/runs")
    delete.add_argument("agent_id")
    delete.add_argument("--json", action="store_true")

    export = subparsers.add_parser("export", help="Export an agent, versions and run summaries")
    export.add_argument("agent_id")
    export.add_argument("--out")
    return parser


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _parse_list(value: str | None) -> list[str] | None:
    if value is None or value == "":
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_json(value: str | None, default: Any) -> Any:
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise AgentValidationError(f"Invalid JSON: {exc}") from exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    arguments = parser.parse_args(argv)
    store = AgentStore(arguments.db) if getattr(arguments, "db", None) else AgentStore()
    try:
        if arguments.command == "create":
            agent = store.create_agent(
                arguments.name,
                description=arguments.description,
                responsibility=arguments.responsibility,
                system_prompt=arguments.system_prompt,
                personality=arguments.personality,
                model_config=_parse_json(arguments.model_config, {}),
                tools=_parse_list(arguments.tools),
                knowledge_sources=_parse_list(arguments.knowledge_sources),
                evaluation_datasets=_parse_list(arguments.evaluation_datasets),
            )
            _print_json(agent) if arguments.json else print(
                f"Created agent {agent['name']} ({agent['id']}) with version "
                f"{agent['active_version']['version'] if agent['active_version'] else 0}."
            )
        elif arguments.command == "list":
            agents = store.list_agents()
            _print_json({"items": agents}) if arguments.json else print(
                "\n".join(
                    f"{agent['name']} ({agent['id']}) status={agent['status']} "
                    f"active_version={agent['active_version']['version'] if agent['active_version'] else 0}"
                    for agent in agents
                )
            )
        elif arguments.command == "show":
            agent = store.get_agent(arguments.agent_id)
            _print_json(agent) if arguments.json else print(
                json.dumps(agent, ensure_ascii=False, indent=2, sort_keys=True)
            )
        elif arguments.command == "versions":
            versions = store.versions(arguments.agent_id)
            _print_json({"items": versions}) if arguments.json else print(
                "\n".join(
                    f"v{item['version']} {item['status']} {item['id']} {item['created_at']}"
                    for item in versions
                )
            )
        elif arguments.command == "propose":
            version = store.propose_version(
                arguments.agent_id,
                system_prompt=arguments.system_prompt,
                personality=arguments.personality,
                model_config=_parse_json(arguments.model_config, None),
                tools=_parse_list(arguments.tools),
                knowledge_sources=_parse_list(arguments.knowledge_sources),
                notes=arguments.notes,
            )
            _print_json(version) if arguments.json else print(
                f"Proposed draft version {version['version']} ({version['id']})."
            )
        elif arguments.command == "approve":
            versions = store.versions(arguments.agent_id)
            match = next((item for item in versions if item["version"] == arguments.version), None)
            if match is None:
                raise AgentValidationError(f"Version {arguments.version} not found.")
            agent = store.approve_version(arguments.agent_id, match["id"])
            _print_json(agent) if arguments.json else print(
                f"Approved version {match['version']}; active version is now {match['version']}."
            )
        elif arguments.command == "rollback":
            versions = store.versions(arguments.agent_id)
            match = next((item for item in versions if item["version"] == arguments.version), None)
            if match is None:
                raise AgentValidationError(f"Version {arguments.version} not found.")
            version = store.rollback(arguments.agent_id, match["id"])
            _print_json(version) if arguments.json else print(
                f"Created rollback version {version['version']} from version {match['version']}."
            )
        elif arguments.command == "evaluate":
            result = store.evaluate(
                arguments.agent_id,
                arguments.dataset,
                engine=arguments.engine,
                mode=arguments.mode,
                top_k=arguments.top_k,
                knowledge_db=arguments.knowledge_db,
                allow_paid=arguments.allow_paid,
            )
            _print_json(result) if arguments.json else print(
                f"Run {result['run_id']} {result['status']}: "
                f"{result['totals'].get('complete_cases', 0)} complete, "
                f"{result['totals'].get('errors', 0)} errors."
            )
        elif arguments.command == "runs":
            runs = store.runs(arguments.agent_id)
            _print_json({"items": runs}) if arguments.json else print(
                "\n".join(
                    f"{run['id']} {run['status']} v{run['prompt_version_id'][:8]} "
                    f"{run['dataset_name']}@{run['dataset_version']} {run['created_at']}"
                    for run in runs
                )
            )
        elif arguments.command == "delete":
            deleted = store.delete_agent(arguments.agent_id)
            _print_json({"deleted": deleted}) if arguments.json else print(
                "Deleted." if deleted else "Not found."
            )
        elif arguments.command == "export":
            payload = store.export_agent(arguments.agent_id)
            text = json.dumps(payload, ensure_ascii=False, indent=2)
            if arguments.out:
                Path(arguments.out).write_text(text, encoding="utf-8")
                print(f"Wrote {arguments.out}")
            else:
                _print_json(payload)
        return 0
    except AgentError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"database error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
