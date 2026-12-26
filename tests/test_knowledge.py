import json
import subprocess

import pytest

from studio.engine import execute_run
from studio.knowledge import (
    KnowledgeError,
    KnowledgeStore,
    chunk_text,
    extract_text,
    index_directory,
    index_repository,
    index_vault,
    main,
)


def test_chunking_preserves_text_offsets_and_headings():
    text = (
        "# Alpha\n\n"
        "First paragraph about zebras and migration.\n\n"
        "## Beta\n\n"
        "Second paragraph about magnets and flux.\n"
    )
    chunks = chunk_text(text, "Notes")
    assert "".join(chunk["text"] for chunk in chunks) == text
    assert any(chunk["heading"] == "Alpha" and "zebras" in chunk["text"] for chunk in chunks)
    assert any(chunk["heading"] == "Beta" and "magnets" in chunk["text"] for chunk in chunks)
    for chunk in chunks:
        assert text[chunk["start"] : chunk["end"]] == chunk["text"]


def test_chunking_splits_long_text_without_losing_characters():
    text = " ".join(f"word{index}" for index in range(600))
    chunks = chunk_text(text, "Long", max_chars=500)
    assert len(chunks) > 1
    assert "".join(chunk["text"] for chunk in chunks) == text
    for chunk in chunks:
        assert text[chunk["start"] : chunk["end"]] == chunk["text"]


def test_index_search_and_passage_citation_metadata(tmp_path):
    store = KnowledgeStore(tmp_path / "knowledge.db")
    text = (
        "# Alpha\n\n"
        "The quick brown fox jumps over the lazy dog.\n\n"
        "## Beta\n\n"
        "Persistent passages keep character offsets intact for citations.\n"
    )
    created = store.index_document("text", "notes-1", "Notes", text)
    assert created["status"] == "indexed"
    assert created["version"] == 1

    found = store.search("character offsets", top_k=5)
    assert found["results"]
    item = found["results"][0]
    citation = item["citation"]
    assert citation["id"] == created["document_id"]
    assert citation["version"] == 1
    assert citation["content"] == text[citation["start_offset"] : citation["end_offset"]]
    assert citation["heading"] in {"Alpha", "Beta"}


def test_search_filter_by_document_and_unavailable_semantic_mode(tmp_path):
    store = KnowledgeStore(tmp_path / "knowledge.db")
    first = store.index_document("text", "doc-a", "A", "Zebra crossings are painted on roads.")
    store.index_document("text", "doc-b", "B", "Magnetism pulls iron objects toward a pole.")

    filtered = store.search("zebra", top_k=10, document_ids=[first["document_id"]])
    assert filtered["results"]
    assert all(item["source_ref"] == "doc-a" for item in filtered["results"])

    semantic = store.search("zebra", mode="semantic")
    assert semantic["results"] == []
    assert semantic["semantic_available"] is False


def test_unchanged_version_and_document_versioning(tmp_path):
    store = KnowledgeStore(tmp_path / "knowledge.db")
    old_text = "Alpha beta gamma delta. Quixold version wording lives only here."
    new_text = "Alpha beta gamma delta. Quixnew version wording lives only here."

    first = store.index_document("text", "doc-1", "Notes", old_text)
    assert store.index_document("text", "doc-1", "Notes", old_text)["status"] == "unchanged"

    second = store.index_document("text", "doc-1", "Notes", new_text)
    assert second["status"] == "indexed"
    assert second["version"] == 2
    assert store.search("Quixold", top_k=10)["results"] == []
    assert store.search("Quixnew", top_k=10)["results"]

    versions = store.versions(first["document_id"])
    assert [item["version"] for item in versions] == [2, 1]
    assert versions[0]["is_current"] == 1
    assert versions[1]["is_current"] == 0


def test_exact_duplicate_is_skipped_and_linked(tmp_path):
    store = KnowledgeStore(tmp_path / "knowledge.db")
    text = "Exact duplicate content shared by two sources."
    first = store.index_document("text", "source-a", "A", text)
    duplicate = store.index_document("file", "source-b", "B", text)
    assert duplicate["status"] == "duplicate"
    assert duplicate["duplicate_of"] == first["document_id"]


def test_near_duplicate_is_indexed_and_linked(tmp_path):
    store = KnowledgeStore(tmp_path / "knowledge.db")
    base = "The quick brown fox jumps over the lazy dog during a quiet evening walk. " * 20
    first = store.index_document("text", "doc-a", "A", base)
    near = store.index_document("text", "doc-b", "B", base.replace("lazy", "sleepy"))
    assert near["status"] == "indexed"
    links = store.links(first["document_id"])
    assert any(link["kind"] == "near_duplicate" for link in links)


def test_delete_removes_document_and_search_results(tmp_path):
    store = KnowledgeStore(tmp_path / "knowledge.db")
    created = store.index_document("text", "doc-1", "Notes", "Delete me with a unique search term.")
    assert store.search("unique search term", top_k=10)["results"]
    assert store.delete_document(created["document_id"]) is True
    assert store.search("unique search term", top_k=10)["results"] == []
    assert store.delete_document(created["document_id"]) is False


def test_persistence_across_store_instances(tmp_path):
    database = tmp_path / "knowledge.db"
    KnowledgeStore(database).index_document("text", "doc-1", "Notes", "Persisted search term for later.")
    reopened = KnowledgeStore(database)
    assert reopened.search("persisted search term", top_k=10)["results"]


def test_extract_text_formats_and_unsupported_type(tmp_path):
    markdown = tmp_path / "notes.md"
    markdown.write_text("# Title\n\nBody text.", encoding="utf-8", newline="\n")
    assert extract_text(markdown) == "# Title\n\nBody text."

    html = tmp_path / "page.html"
    html.write_text(
        "<html><head><style>.x{}</style></head><body><h1>Hi</h1><p>There</p>"
        "<script>secret()</script></body></html>",
        encoding="utf-8",
        newline="\n",
    )
    text = extract_text(html)
    assert "Hi" in text and "There" in text and "secret" not in text

    csv_file = tmp_path / "data.csv"
    csv_file.write_text("name,value\nalpha,1\n", encoding="utf-8", newline="\n")
    assert extract_text(csv_file) == "name,value\nalpha,1\n"

    unsupported = tmp_path / "file.bin"
    unsupported.write_bytes(b"not text")
    with pytest.raises(KnowledgeError, match="Unsupported file type"):
        extract_text(unsupported)

    pdf = tmp_path / "document.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%minimal\n")
    try:
        extract_text(pdf)
    except KnowledgeError as exc:
        if "pypdf" in str(exc):
            return
        raise
    pytest.skip("pypdf is installed; PDF extraction succeeded")


def test_directory_indexing_respects_excludes_and_suffixes(tmp_path):
    root = tmp_path / "files"
    (root / "sub").mkdir(parents=True)
    (root / "a.md").write_text("Alpha document.", encoding="utf-8", newline="\n")
    (root / "b.txt").write_text("Beta document.", encoding="utf-8", newline="\n")
    (root / "sub" / "c.csv").write_text("name,value\nx,1\n", encoding="utf-8", newline="\n")
    (root / "image.png").write_bytes(b"png")
    hidden = root / ".hidden"
    hidden.mkdir()
    (hidden / "d.md").write_text("Hidden document.", encoding="utf-8", newline="\n")

    store = KnowledgeStore(tmp_path / "knowledge.db")
    result = index_directory(
        store,
        root,
        excludes=[".hidden/**"],
        suffixes={".md", ".txt", ".csv"},
    )
    assert result["files"] == 3
    refs = {item["source_ref"] for item in result["results"] if item["status"] == "indexed"}
    assert refs == {"a.md", "b.txt", "sub/c.csv"}


def test_obsidian_vault_is_indexed_selectively(tmp_path):
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / ".obsidian" / "config.json").write_text("{}", encoding="utf-8")
    (vault / "note.md").write_text("# Vault note\n\nObsidian content here.", encoding="utf-8", newline="\n")
    attachments = vault / "attachments"
    attachments.mkdir()
    (attachments / "image.png").write_bytes(b"png")

    store = KnowledgeStore(tmp_path / "knowledge.db")
    result = index_vault(store, vault)
    assert result["files"] == 1
    docs = store.documents()
    assert len(docs) == 1
    assert docs[0]["source_type"] == "obsidian"
    assert docs[0]["source_ref"] == "note.md"


def test_repository_indexing_from_local_git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# Repo\n\nRepository indexed for knowledge tests.", encoding="utf-8", newline="\n")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    store = KnowledgeStore(tmp_path / "knowledge.db")
    result = index_repository(
        store,
        str(repo),
        ref="main",
        cache_dir=tmp_path / "cache",
    )
    assert result["files"] >= 1
    assert any(item["source_ref"] == "README.md" for item in result["results"])


def test_repository_allowlist_can_reject_a_url(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_KNOWLEDGE_REPO_ALLOWLIST", "https://allowed.example/")
    store = KnowledgeStore(tmp_path / "knowledge.db")
    with pytest.raises(KnowledgeError, match="not allowed"):
        index_repository(store, "https://evil.example/repo.git")


def test_embedding_failure_is_reported_and_lexical_search_still_works(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_EMBEDDING_BASE_URL", "http://127.0.0.1:1/embeddings")
    monkeypatch.setenv("STUDIO_EMBEDDING_MODEL", "test-model")
    store = KnowledgeStore(tmp_path / "knowledge.db")
    created = store.index_document("text", "doc-1", "Notes", "Lexical fallback still works here.")
    assert any("Semantic embeddings unavailable" in warning for warning in created["warnings"])
    found = store.search("lexical fallback", top_k=5)
    assert found["results"]
    assert found["semantic_available"] is False


def test_cli_index_and_search_json(tmp_path, capsys):
    database = tmp_path / "cli.db"
    document = tmp_path / "doc.md"
    document.write_text("# CLI\n\nUnique cli phrase for search.", encoding="utf-8", newline="\n")

    assert main(["--db", str(database), "file", str(document), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "indexed"

    assert main(["--db", str(database), "search", "unique cli phrase", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["results"]
    assert result["results"][0]["citation"]["content"]


def test_engine_uses_persistent_knowledge_index_and_keeps_document_citations(tmp_path):
    documents = [
        {"id": "doc-a", "title": "Apples", "content": "Apples are red fruit."},
        {"id": "doc-b", "title": "Saturn", "content": "Saturn has icy rings."},
    ]
    result = execute_run(
        "Saturn rings",
        documents,
        top_k=1,
        knowledge_db=str(tmp_path / "engine.db"),
    )
    assert result["status"] == "passed", result
    assert result["output"]["citations"] == [documents[1]]