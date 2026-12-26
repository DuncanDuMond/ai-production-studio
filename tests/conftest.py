import pytest


@pytest.fixture(autouse=True)
def isolated_knowledge_db(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_KNOWLEDGE_DB", str(tmp_path / "knowledge.db"))