import json
from pathlib import Path

import pytest

from studio import library


def _write_library(root: Path, *, pages=2, text=None):
    root.mkdir(parents=True)
    catalog = {
        "sources": [
            {
                "id": "0123456789abcdef",
                "filename": "synthetic-source.pdf",
                "status": "text-searchable",
                "pages": pages,
                "pages_with_substantial_text": pages,
                "text_file": "text/0123456789abcdef.json",
            }
        ]
    }
    (root / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
    payload = {"pages": text or ["first page of the book", "second page about the ritual"]}
    folder = root / "text"
    folder.mkdir()
    (folder / "0123456789abcdef.json").write_text(json.dumps(payload), encoding="utf-8")
    return root


def test_status_reports_catalog_and_missing_indexes(tmp_path, monkeypatch):
    root = _write_library(tmp_path / "lib", pages=3)
    monkeypatch.setenv(library.ENV_VAR, str(root))
    assert library.status()["sources"] == 1
    assert library.status()["status_counts"]["text-searchable"] == 1
    (root / "text" / "0123456789abcdef.json").unlink()
    result = library.status()
    assert result["missing_text_indexes"] == ["synthetic-source.pdf"]


def test_search_returns_page_snippets_and_caveats(tmp_path, monkeypatch):
    root = _write_library(tmp_path / "lib")
    monkeypatch.setenv(library.ENV_VAR, str(root))
    result = library.search("ritual", limit=10)
    assert result["matching_pages"] == 1
    assert result["returned"] == 1
    assert result["results"][0]["source_id"] == "0123456789abcdef"
    assert result["results"][0]["pdf_page"] == 2
    assert result["caveats"]


def test_search_is_bounded_and_safe(tmp_path, monkeypatch):
    root = _write_library(tmp_path / "lib")
    monkeypatch.setenv(library.ENV_VAR, str(root))
    with pytest.raises(library.LibraryError):
        library.search("", limit=1)
    with pytest.raises(library.LibraryError):
        library.search("x" * (library.MAX_QUERY_CHARS + 1), limit=1)
    with pytest.raises(library.LibraryError):
        library.search("word", limit=0)
    with pytest.raises(library.LibraryError):
        library.search("word", limit=library.MAX_RESULTS + 1)


def test_library_is_not_configured_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv(library.ENV_VAR, raising=False)
    with pytest.raises(library.LibraryError, match="not configured"):
        library.status()
