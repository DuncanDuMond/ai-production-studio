import sqlite3
from importlib import import_module

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path):
    module = import_module("studio.app")
    with TestClient(
        module.create_app(db_path=tmp_path / "test.db", agents_db=tmp_path / "agents.db")
    ) as value:
        yield value


DATASET = {
    "name": "agent-smoke",
    "version": 1,
    "cases": [
        {
            "id": "math",
            "prompt": "What is two plus two?",
            "documents": [
                {
                    "id": "math-doc",
                    "title": "Arithmetic",
                    "content": "Two plus two equals four.",
                }
            ],
            "reference": "Four.",
            "relevant_ids": ["math-doc"],
            "required_citation_ids": ["math-doc"],
        },
        {
            "id": "color",
            "prompt": "Name one color.",
            "documents": [
                {
                    "id": "color-doc",
                    "title": "Colors",
                    "content": "Red is a primary color.",
                }
            ],
            "reference": "Red.",
            "relevant_ids": ["color-doc"],
            "required_citation_ids": ["color-doc"],
        },
    ],
}


def test_registry_versions_approval_and_rollback(tmp_path):
    store_module = import_module("studio.agents")
    store = store_module.AgentStore(tmp_path / "agents.db")
    agent = store.create_agent(
        "Researcher",
        description="Finds sources.",
        responsibility="Research and summarize.",
        system_prompt="You are a careful researcher.",
        personality="Precise and concise.",
        model_config={"model": "test-model", "temperature": 0},
        tools=["search", "read"],
        knowledge_sources=["vault"],
    )
    assert agent["status"] == "active"
    assert agent["active_version"]["version"] == 1
    assert agent["active_version"]["status"] == "approved"
    assert agent["active_version"]["tools"] == ["search", "read"]

    versions = store.versions(agent["id"])
    assert [item["version"] for item in versions] == [1]
    assert versions[0]["status"] == "approved"

    draft = store.propose_version(agent["id"], system_prompt="You are a cautious researcher.")
    assert draft["version"] == 2
    assert draft["status"] == "draft"
    assert store.get_agent(agent["id"])["active_version_id"] == versions[0]["id"]

    active = store.approve_version(agent["id"], draft["id"])
    assert active["active_version_id"] == draft["id"]
    assert active["active_version"]["version"] == 2
    assert store.get_version(versions[0]["id"])["status"] == "superseded"

    rolled = store.rollback(agent["id"], versions[0]["id"])
    assert rolled["version"] == 3
    assert rolled["status"] == "approved"
    assert rolled["system_prompt"] == "You are a careful researcher."
    assert store.get_agent(agent["id"])["active_version_id"] == rolled["id"]
    assert store.get_agent(agent["id"])["active_version"]["system_prompt"] == "You are a careful researcher."
    assert [item["version"] for item in store.versions(agent["id"])] == [3, 2, 1]


def test_agent_validation_and_unknown_records(tmp_path):
    store_module = import_module("studio.agents")
    store = store_module.AgentStore(tmp_path / "agents.db")
    with pytest.raises(store_module.AgentValidationError):
        store.create_agent("   ")
    store.create_agent("Duplicate")
    with pytest.raises(store_module.AgentValidationError):
        store.create_agent("Duplicate")
    with pytest.raises(store_module.AgentValidationError):
        store.create_agent("Bad", model_config=["not", "an", "object"])
    with pytest.raises(store_module.AgentValidationError):
        store.create_agent("Bad tools", tools=[1])
    with pytest.raises(store_module.AgentNotFound):
        store.get_agent("missing")
    with pytest.raises(store_module.AgentNotFound):
        store.propose_version("missing")
    with pytest.raises(store_module.AgentNotFound):
        store.propose_version("missing", system_prompt="x")
    agent = store.create_agent("Valid")
    draft = store.propose_version(agent["id"], system_prompt="Draft")
    store.approve_version(agent["id"], draft["id"])
    with pytest.raises(store_module.AgentValidationError):
        store.approve_version(agent["id"], draft["id"])
    with pytest.raises(store_module.AgentNotFound):
        store.rollback(agent["id"], "missing-version")


def test_rollback_rejects_draft_and_migrates_old_schema(tmp_path):
    store_module = import_module("studio.agents")
    store = store_module.AgentStore(tmp_path / "agents.db")
    agent = store.create_agent("Draft target", system_prompt="Active")
    draft = store.propose_version(agent["id"], system_prompt="Draft")
    with pytest.raises(store_module.AgentValidationError):
        store.rollback(agent["id"], draft["id"])

    old_db = tmp_path / "old.db"
    connection = sqlite3.connect(old_db)
    connection.executescript(
        """
        CREATE TABLE agents (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            responsibility TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            active_version_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            archived_at TEXT
        );
        CREATE TABLE prompt_versions (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            system_prompt TEXT NOT NULL DEFAULT '',
            personality TEXT NOT NULL DEFAULT '',
            model_config TEXT NOT NULL DEFAULT '{}',
            tools TEXT NOT NULL DEFAULT '[]',
            knowledge_sources TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'draft',
            created_at TEXT NOT NULL,
            approved_at TEXT,
            notes TEXT NOT NULL DEFAULT '',
            UNIQUE(agent_id, version)
        );
        INSERT INTO agents VALUES ('old', 'Old', '', '', 'active', 'v1', 't', 't', NULL);
        INSERT INTO prompt_versions VALUES ('v1', 'old', 1, 'Old prompt', '', '{}', '[]', '[]', 'approved', 't', 't', '');
        """
    )
    connection.commit()
    connection.close()

    migrated = store_module.AgentStore(old_db)
    agent_row = migrated.get_agent("old")
    assert agent_row["evaluation_datasets"] == []
    assert agent_row["active_version"]["system_prompt"] == "Old prompt"


def test_evaluation_records_active_version_and_history(tmp_path):
    store_module = import_module("studio.agents")
    store = store_module.AgentStore(tmp_path / "agents.db")
    agent = store.create_agent("Evaluator", system_prompt="Answer from the provided documents.")
    draft = store.propose_version(agent["id"], system_prompt="Use only the provided documents.")
    store.approve_version(agent["id"], draft["id"])

    result = store.evaluate(
        agent["id"],
        DATASET,
        engine="pydantic-ai",
        mode="local",
        top_k=3,
        knowledge_db=tmp_path / "knowledge.db",
    )
    assert result["status"] == "passed"
    assert result["prompt_version"] == 2
    assert len(result["results"]) == 2
    assert result["totals"]["complete_cases"] == 2
    assert result["totals"]["errors"] == 0
    assert result["totals"]["cases"] == 2
    assert result["aggregate"]["faithfulness"]["not_run"] == 2

    runs = store.runs(agent["id"])
    assert len(runs) == 1
    assert runs[0]["status"] == "passed"
    assert runs[0]["result_count"] == 2
    assert store.get_run(result["run_id"])["results"][0]["case_id"] == "math"


def test_export_and_archive_delete(tmp_path):
    store_module = import_module("studio.agents")
    store = store_module.AgentStore(tmp_path / "agents.db")
    agent = store.create_agent("Archive me", system_prompt="Keep me")
    archived = store.archive_agent(agent["id"])
    assert archived["status"] == "archived"
    with pytest.raises(store_module.AgentValidationError):
        store.evaluate(agent["id"], DATASET, knowledge_db=tmp_path / "knowledge.db")

    exported = store.export_agent(agent["id"])
    assert exported["agent"]["name"] == "Archive me"
    assert exported["versions"][0]["version"] == 1
    assert store.delete_agent(agent["id"]) is True
    with pytest.raises(store_module.AgentNotFound):
        store.get_agent(agent["id"])
    assert store.delete_agent(agent["id"]) is False


def test_api_agent_workflow_and_evaluation(client):
    created = client.post(
        "/api/agents",
        json={
            "name": "API Agent",
            "description": "Test agent.",
            "system_prompt": "Be concise.",
            "personality": "Direct.",
            "model_settings": {"model": "test-model"},
            "tools": ["search"],
        },
    )
    assert created.status_code == 201
    agent = created.json()
    assert agent["active_version"]["version"] == 1

    proposed = client.post(
        f"/api/agents/{agent['id']}/versions",
        json={"system_prompt": "Be more specific.", "notes": "API draft"},
    )
    assert proposed.status_code == 201
    draft = proposed.json()
    assert draft["version"] == 2
    assert draft["status"] == "draft"

    approved = client.post(f"/api/agents/{agent['id']}/versions/{draft['id']}/approve")
    assert approved.status_code == 200
    assert approved.json()["active_version"]["version"] == 2

    rolled = client.post(f"/api/agents/{agent['id']}/rollback", json={"version_id": draft["id"]})
    assert rolled.status_code == 200
    assert rolled.json()["version"] == 3
    assert rolled.json()["status"] == "approved"

    evaluated = client.post(
        f"/api/agents/{agent['id']}/evaluate",
        json={"dataset": DATASET, "engine": "pydantic-ai", "mode": "local", "top_k": 3},
    )
    assert evaluated.status_code == 201
    result = evaluated.json()
    assert result["status"] == "passed"
    assert result["prompt_version"] == 3
    assert len(result["results"]) == 2

    runs = client.get(f"/api/agents/{agent['id']}/runs").json()["items"]
    assert len(runs) == 1
    assert client.get(f"/api/agent-runs/{result['run_id']}").json()["status"] == "passed"
    assert client.delete(f"/api/agents/{agent['id']}").status_code == 204
    assert client.get(f"/api/agents/{agent['id']}").status_code == 404


def test_api_validation_errors(client):
    created = client.post("/api/agents", json={"name": "Validation"})
    assert created.status_code == 201
    agent_id = created.json()["id"]

    assert client.post("/api/agents", json={"name": "   "}).status_code == 422
    assert client.post("/api/agents", json={"name": "Validation"}).status_code == 400
    assert (
        client.post(
            f"/api/agents/{agent_id}/versions",
            json={"system_prompt": "x", "model_settings": []},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/agents/{agent_id}/evaluate",
            json={"dataset": {"cases": {}}},
        ).status_code
        == 400
    )
    assert client.post("/api/agents/missing/versions", json={}).status_code == 404
    assert client.post("/api/agents/missing/evaluate", json={"dataset": DATASET}).status_code == 404
    bad = client.post(
        f"/api/agents/{agent_id}/evaluate",
        json={"dataset": DATASET, "top_k": 99},
    )
    assert bad.status_code == 422
