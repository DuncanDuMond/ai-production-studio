from fastapi.testclient import TestClient

from studio.app import create_app


def test_knowledge_api_crud_and_engine_run(tmp_path):
    with TestClient(create_app(db_path=tmp_path / "studio.db")) as client:
        created = client.post(
            "/api/knowledge/documents",
            json={
                "title": "Saturn",
                "text": "# Saturn\n\nSaturn has icy rings. Knowledge-only marker.",
                "source_type": "text",
            },
        )
        assert created.status_code == 201, created.text
        document_id = created.json()["document_id"]

        stats = client.get("/api/knowledge/stats")
        assert stats.status_code == 200
        assert stats.json()["documents"] == 1

        found = client.get("/api/knowledge/search", params={"query": "icy rings", "top_k": 5})
        assert found.status_code == 200
        assert found.json()["results"]
        assert found.json()["results"][0]["citation"]["id"] == document_id

        project = client.post("/api/projects", json={"name": "Knowledge run"}).json()
        document = client.post(
            f"/api/projects/{project['id']}/documents",
            json={"title": "Saturn", "content": "Saturn has icy rings."},
        )
        assert document.status_code == 201, document.text
        run = client.post(
            f"/api/projects/{project['id']}/runs",
            json={"prompt": "Saturn rings", "top_k": 1},
        )
        assert run.status_code == 201, run.text
        assert run.json()["status"] == "passed"
        assert run.json()["output"]["citations"], run.json()
        assert run.json()["output"]["citations"][0]["content"] == "Saturn has icy rings."

        assert client.delete(f"/api/knowledge/documents/{document_id}").status_code == 204
        assert client.get("/api/knowledge/search", params={"query": "Knowledge-only marker"}).json()["results"] == []


def test_knowledge_api_rejects_bad_query_and_mode(tmp_path):
    with TestClient(create_app(db_path=tmp_path / "studio.db")) as client:
        assert client.get("/api/knowledge/search", params={"query": ""}).status_code == 422
        assert (
            client.get(
                "/api/knowledge/search",
                params={"query": "anything", "mode": "semantic"},
            ).status_code
            == 200
        )
        assert client.post("/api/knowledge/documents", json={"title": "", "text": "x"}).status_code == 422