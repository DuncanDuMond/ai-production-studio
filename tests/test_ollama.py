"""Local Ollama mode tests against a fake Ollama HTTP endpoint (synthetic data only)."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from studio.app import create_app
from studio.engine import execute_run


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakeOllama"

    def log_message(self, *args):
        pass

    def _send(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/tags":
            self._send({"models": [{
                "name": "test:latest",
                "model": "test:latest",
                "size": 123,
                "details": {"context_length": 8192},
                "capabilities": ["completion"],
            }]})
        elif self.path == "/api/ps":
            self._send({"models": [{"name": "test:latest", "size_vram": 4096, "memory": 8192}]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("content-length", 0))
        self.server.requests.append((self.path, self.rfile.read(length)))
        if self.path != "/api/chat":
            self._send({"error": "not found"}, 404)
            return
        self._send({
            "message": {"role": "assistant", "content": self.server.chat_content},
            "prompt_eval_count": 7,
            "eval_count": 3,
            "total_duration": 123_456_789,
        })


@pytest.fixture
def fake_ollama():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests = []
    server.chat_content = "{}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _client(tmp_path):
    return TestClient(create_app(db_path=str(tmp_path / "test.db")))


def _project(client):
    project = client.post("/api/projects", json={"name": "Synthetic", "description": "test"}).json()
    document = client.post(
        f"/api/projects/{project['id']}/documents",
        json={"title": "Synthetic doc", "content": "The quick brown fox jumps."},
    ).json()
    return project, document


def _payload(document, answer="Synthetic answer", citation=None):
    return json.dumps({
        "answer": answer,
        "citations": [citation or {
            "id": document["id"],
            "title": document["title"],
            "content": document["content"],
        }],
        "confidence": 0.5,
    })


def _run(client, project, **overrides):
    body = {"prompt": "What does the fox say?", "mode": "local", "engine": "ollama"}
    body.update(overrides)
    return client.post(f"/api/projects/{project['id']}/runs", json=body)


def _configure(monkeypatch, server, model="test:latest"):
    monkeypatch.setenv("STUDIO_OLLAMA_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("STUDIO_OLLAMA_MODEL", model)


def test_ollama_local_run_records_usage_provider_and_request(tmp_path, fake_ollama, monkeypatch):
    _configure(monkeypatch, fake_ollama)
    client = _client(tmp_path)
    project, document = _project(client)
    fake_ollama.chat_content = _payload(document)

    response = _run(client, project)

    assert response.status_code == 201
    run = response.json()
    assert run["status"] == "passed"
    assert run["provider"] == "ollama"
    assert run["usage"]["prompt_tokens"] == 7
    assert run["usage"]["completion_tokens"] == 3
    assert run["usage"]["latency_ms"] >= 0
    assert run["output"]["answer"] == "Synthetic answer"
    generate = next(step for step in run["steps"] if step["name"] == "generate")
    assert "test:latest" in generate["detail"]

    path, raw = fake_ollama.requests[-1]
    assert path == "/api/chat"
    payload = json.loads(raw)
    assert payload["model"] == "test:latest"
    assert isinstance(payload["format"], dict)
    assert [message["role"] for message in payload["messages"]] == ["system", "user"]


def test_ollama_non_json_response_is_blocked(tmp_path, fake_ollama, monkeypatch):
    _configure(monkeypatch, fake_ollama)
    client = _client(tmp_path)
    project, document = _project(client)
    fake_ollama.chat_content = "not json"

    run = _run(client, project).json()

    assert run["status"] == "blocked"
    assert run["output"] is None
    assert "not JSON" in run["error"]


def test_ollama_altered_citation_is_blocked(tmp_path, fake_ollama, monkeypatch):
    _configure(monkeypatch, fake_ollama)
    client = _client(tmp_path)
    project, document = _project(client)
    fake_ollama.chat_content = _payload(
        document, citation={"id": document["id"], "title": document["title"], "content": "altered"}
    )

    run = _run(client, project).json()

    assert run["status"] == "blocked"
    assert run["output"] is None
    assert "provenance" in run["guardrails"]["detail"]


def test_ollama_missing_model_is_blocked(tmp_path, fake_ollama, monkeypatch):
    _configure(monkeypatch, fake_ollama)
    monkeypatch.delenv("STUDIO_OLLAMA_MODEL", raising=False)
    client = _client(tmp_path)
    project, _ = _project(client)

    run = _run(client, project).json()

    assert run["status"] == "blocked"
    assert "STUDIO_OLLAMA_MODEL" in run["error"]


def test_ollama_unreachable_endpoint_is_blocked_without_fallback(tmp_path, fake_ollama, monkeypatch):
    monkeypatch.setenv("STUDIO_OLLAMA_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("STUDIO_OLLAMA_MODEL", "test:latest")
    client = _client(tmp_path)
    project, _ = _project(client)

    run = _run(client, project).json()

    assert run["status"] == "blocked"
    assert run["output"] is None
    assert "Could not reach Ollama" in run["error"]
    assert all(step["name"] != "generate" or step["status"] == "blocked" for step in run["steps"])


def test_ollama_base_url_with_userinfo_is_blocked(tmp_path, fake_ollama, monkeypatch):
    monkeypatch.setenv("STUDIO_OLLAMA_BASE_URL", "http://user:pass@127.0.0.1:11434")
    monkeypatch.setenv("STUDIO_OLLAMA_MODEL", "test:latest")
    client = _client(tmp_path)
    project, _ = _project(client)

    run = _run(client, project).json()

    assert run["status"] == "blocked"
    assert "Ollama base URL" in run["error"]


def test_local_models_endpoint_discovers_models_and_running_vram(tmp_path, fake_ollama, monkeypatch):
    _configure(monkeypatch, fake_ollama)
    client = _client(tmp_path)

    response = client.get("/api/local/models")

    assert response.status_code == 200
    body = response.json()
    assert body["reachable"] is True
    assert body["models"][0]["name"] == "test:latest"
    assert body["models"][0]["context_length"] == 8192
    assert body["running"][0]["size_vram_bytes"] == 4096


def test_local_models_endpoint_reports_unreachable(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_OLLAMA_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("STUDIO_OLLAMA_MODEL", "test:latest")
    client = _client(tmp_path)

    body = client.get("/api/local/models").json()

    assert body["reachable"] is False
    assert body["models"] == []
    assert body["running"] == []
    assert "Could not reach Ollama" in body["error"]


def test_live_mode_with_ollama_engine_is_blocked():
    result = execute_run(
        "prompt",
        [{"id": "d1", "title": "Title", "content": "Content"}],
        mode="live",
        engine="ollama",
    )

    assert result["status"] == "blocked"
    assert "local provider" in result["error"]


def test_simulation_does_not_contact_ollama(tmp_path, fake_ollama, monkeypatch):
    monkeypatch.setenv("STUDIO_OLLAMA_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("STUDIO_OLLAMA_MODEL", "test:latest")
    client = _client(tmp_path)
    project, _ = _project(client)

    run = _run(client, project, engine="pydantic-ai").json()

    assert run["status"] == "passed"
    assert run["provider"] is None
    assert run["usage"] is None
    assert fake_ollama.requests == []