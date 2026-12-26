"""Persistent, chunked knowledge retrieval for Studio.

The knowledge store keeps documents in SQLite, splits them into passages with
character offsets, and indexes passages with SQLite FTS5. Retrieval can combine
lexical BM25 results with optional embedding-based semantic results using
reciprocal rank fusion. Embeddings are opt-in through an OpenAI-compatible
endpoint; without one, hybrid retrieval falls back to lexical search and says so.

Ingestion supports Markdown, plain text, CSV, HTML and, when the optional
packages are installed, PDF and DOCX. Obsidian vaults and explicitly supplied
Git repositories can be indexed selectively. Exact duplicates are skipped;
near-duplicates are indexed and linked. Each update keeps the prior version for
export but removes its passages from search.
"""

from __future__ import annotations

import argparse
import array
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable, Sequence

SCHEMA_VERSION = 1
DEFAULT_CHUNK_CHARS = 1200
NEAR_DUPLICATE_SCORE = 0.85
MAX_TEXT_CHARS = 2_000_000
MAX_NEAR_DUPLICATE_CHARS = 200_000
MAX_DIRECTORY_FILES = 2000
MAX_SEARCH_RESULTS = 100

SUPPORTED_SUFFIXES = {
    ".md",
    ".markdown",
    ".txt",
    ".text",
    ".csv",
    ".json",
    ".yaml",
    ".yml",
    ".html",
    ".htm",
    ".pdf",
    ".docx",
}

ATTACHMENT_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".pdf",
    ".docx",
    ".xlsx",
}


class KnowledgeError(Exception):
    """A knowledge operation failed for a user-correctable reason."""


def default_knowledge_db() -> Path:
    return Path(os.environ.get("STUDIO_KNOWLEDGE_DB", "data/knowledge.db"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _decode(data: bytes, source: Path) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise KnowledgeError(f"Could not decode {source.name} as UTF-8 or cp1252.")


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Sequence[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip += 1
        elif tag in {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1
        elif tag in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def _html_to_text(html: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(html)
    text = "".join(parser.parts)
    return re.sub(r"\n{3,}", "\n\n", text)


def extract_text(path: str | Path) -> str:
    """Extract text from a supported file, raising KnowledgeError otherwise."""
    source = Path(path)
    if not source.is_file():
        raise KnowledgeError(f"File not found: {source}")
    suffix = source.suffix.lower()
    data = source.read_bytes()
    if suffix in {".md", ".markdown", ".txt", ".text", ".csv", ".json", ".yaml", ".yml"}:
        return _decode(data, source)
    if suffix in {".html", ".htm"}:
        return _html_to_text(_decode(data, source))
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise KnowledgeError(
                "PDF extraction requires the optional 'pypdf' package: pip install pypdf"
            ) from exc
        try:
            reader = PdfReader(str(source))
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception as exc:
            raise KnowledgeError(f"Could not read PDF {source.name}: {exc}") from exc
    if suffix == ".docx":
        try:
            from docx import Document
        except ImportError as exc:
            raise KnowledgeError(
                "DOCX extraction requires the optional 'python-docx' package: pip install python-docx"
            ) from exc
        try:
            document = Document(str(source))
            return "\n".join(paragraph.text for paragraph in document.paragraphs)
        except Exception as exc:
            raise KnowledgeError(f"Could not read DOCX {source.name}: {exc}") from exc
    supported = ", ".join(sorted(SUPPORTED_SUFFIXES))
    raise KnowledgeError(f"Unsupported file type {suffix or '(none)'} for {source.name}. Supported: {supported}")


def _is_heading(line: str) -> bool:
    stripped = line.strip()
    if not stripped.startswith("#") or len(stripped) > 120:
        return False
    hashes = len(stripped) - len(stripped.lstrip("#"))
    return 1 <= hashes <= 6 and (hashes == len(stripped) or stripped[hashes] == " ")


def _split_long_block(block: dict[str, Any], max_chars: int) -> list[dict[str, Any]]:
    text = block["text"]
    start = block["start"]
    heading = block["heading"]
    parts: list[dict[str, Any]] = []
    position = 0
    while position < len(text):
        remaining = len(text) - position
        if remaining <= max_chars:
            parts.append(
                {"text": text[position:], "start": start + position, "end": start + len(text), "heading": heading}
            )
            break
        window = text[position : position + max_chars]
        cut = max(
            window.rfind(". "),
            window.rfind("! "),
            window.rfind("? "),
            window.rfind("\n"),
            window.rfind(" "),
        )
        if cut < max_chars // 2:
            cut = max_chars - 1
        if cut <= 0:
            cut = max_chars
        parts.append(
            {"text": text[position : position + cut], "start": start + position, "end": start + position + cut, "heading": heading}
        )
        position += cut
    return parts


def _blocks(text: str) -> list[dict[str, Any]]:
    lines = text.splitlines(keepends=True)
    blocks: list[dict[str, Any]] = []
    heading = ""
    buffer: list[str] = []
    buffer_start = 0
    position = 0

    def flush(end: int) -> None:
        nonlocal buffer, buffer_start
        if buffer:
            blocks.append(
                {"text": "".join(buffer), "start": buffer_start, "end": end, "heading": heading}
            )
            buffer = []

    for line in lines:
        line_start = position
        position += len(line)
        stripped = line.strip()
        if _is_heading(line):
            if buffer:
                flush(line_start)
            heading = stripped.lstrip("#").strip()
            buffer = [line]
            buffer_start = line_start
        elif not stripped:
            # Keep separators inside the block so chunks concatenate exactly
            # to the source, and keep a lone heading with its paragraph.
            buffer.append(line)
            if buffer and len(buffer) > 1 and not (len(buffer) == 2 and _is_heading(buffer[0])):
                flush(position)
        else:
            if not buffer:
                buffer_start = line_start
            buffer.append(line)
    flush(position)
    return blocks


def chunk_text(
    text: str,
    title: str = "",
    max_chars: int = DEFAULT_CHUNK_CHARS,
) -> list[dict[str, Any]]:
    """Split text into passage chunks with original character offsets.

    Chunks concatenate exactly to the input (no overlap by default) and retain
    the nearest preceding Markdown heading as passage metadata.
    """
    if max_chars < 200:
        raise ValueError("max_chars must be at least 200")
    prepared: list[dict[str, Any]] = []
    for block in _blocks(text):
        if len(block["text"]) <= max_chars:
            prepared.append(block)
        else:
            prepared.extend(_split_long_block(block, max_chars))

    chunks: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    size = 0

    def emit() -> None:
        nonlocal current, size
        if not current:
            return
        chunks.append(
            {
                "text": "".join(part["text"] for part in current),
                "start": current[0]["start"],
                "end": current[-1]["end"],
                "heading": current[0]["heading"],
            }
        )
        current = []
        size = 0

    for block in prepared:
        if current and block["heading"] and current[0]["heading"] != block["heading"]:
            # Do not let one passage span two sections; the heading is the
            # citation anchor and should belong to one chunk.
            emit()
        if current and size + len(block["text"]) > max_chars:
            emit()
        if not current:
            current = [block]
            size = len(block["text"])
        else:
            current.append(block)
            size += len(block["text"])
    emit()
    return chunks


def _tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower(), flags=re.UNICODE)


def _shingles(text: str, size: int = 5) -> set[tuple[str, ...]]:
    tokens = _tokens(text)
    if not tokens:
        return set()
    if len(tokens) < size:
        return {tuple(tokens)}
    return {tuple(tokens[index : index + size]) for index in range(len(tokens) - size + 1)}


def _jaccard(left: set, right: set) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _near_duplicate_score(left_text: str, right_text: str) -> float:
    """Return a 0..1 near-duplicate score.

    Token-sequence similarity catches a changed word in repetitive text, where
    shingle sets collapse. Shingle Jaccard is the fallback for very large files
    where sequence alignment would be too slow.
    """
    import difflib

    left_tokens = _tokens(left_text)
    right_tokens = _tokens(right_text)
    if not left_tokens or not right_tokens:
        return 0.0
    if len(left_tokens) <= 5000 and len(right_tokens) <= 5000:
        return difflib.SequenceMatcher(None, left_tokens, right_tokens, autojunk=False).ratio()
    left_shingles = _shingles(left_text)
    right_shingles = _shingles(right_text)
    return _jaccard(left_shingles, right_shingles)


def _fts_expression(query: str) -> str | None:
    tokens = [token for token in _tokens(query) if len(token) > 1][:32]
    if not tokens:
        return None
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def _redact_secret(value: str) -> str:
    scheme, separator, rest = value.partition("://")
    if not separator:
        return value
    authority, slash, tail = rest.partition("/")
    if "@" in authority:
        authority = "***@" + authority.rpartition("@")[2]
    return f"{scheme}://{authority}{slash}{tail}"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS documents_source_active
    ON documents(source_type, source_ref) WHERE deleted_at IS NULL;

CREATE TABLE IF NOT EXISTS document_versions (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    is_current INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE(document_id, version)
);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id TEXT NOT NULL REFERENCES document_versions(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    heading TEXT,
    text TEXT NOT NULL,
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    UNIQUE(version_id, ordinal)
);
CREATE INDEX IF NOT EXISTS chunks_version ON chunks(version_id);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, content='chunks', content_rowid='id');

CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TABLE IF NOT EXISTS embeddings (
    chunk_id TEXT PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS embedding_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    model TEXT,
    dim INTEGER,
    status TEXT NOT NULL,
    detail TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS links (
    parent_id TEXT NOT NULL,
    related_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    score REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (parent_id, related_id, kind)
);
"""


def _embedder() -> "_Embedder | None":
    base = os.environ.get("STUDIO_EMBEDDING_BASE_URL", "").strip().rstrip("/")
    model = os.environ.get("STUDIO_EMBEDDING_MODEL", "").strip()
    if not base or not model:
        return None
    return _Embedder(base, model, os.environ.get("STUDIO_EMBEDDING_API_KEY", "").strip())


class _Embedder:
    def __init__(self, base_url: str, model: str, api_key: str) -> None:
        import httpx

        self._httpx = httpx
        self.base_url = base_url
        self.model = model
        self.api_key = api_key

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {"model": self.model, "input": list(texts)}
        try:
            response = self._httpx.post(
                f"{self.base_url}/embeddings",
                json=payload,
                headers=headers,
                timeout=30,
                trust_env=False,
            )
            response.raise_for_status()
            data = response.json().get("data")
            if not isinstance(data, list) or not data:
                raise KnowledgeError("Embedding response contained no data.")
            vectors = [item.get("embedding") for item in data]
            if not all(isinstance(vector, list) for vector in vectors):
                raise KnowledgeError("Embedding response did not contain vectors.")
            dimension = len(vectors[0])
            if any(len(vector) != dimension for vector in vectors):
                raise KnowledgeError("Embedding response returned inconsistent dimensions.")
            return vectors
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeError(f"Embedding request failed: {exc}") from exc


def _pack_vector(vector: Sequence[float]) -> bytes:
    return array.array("f", vector).tobytes()


def _unpack_vector(blob: bytes) -> array.array:
    values = array.array("f")
    values.frombytes(blob)
    return values


def _cosine(left: array.array, right: array.array) -> float:
    if len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = sum(a * a for a in left) ** 0.5
    right_norm = sum(b * b for b in right) ** 0.5
    if not left_norm or not right_norm:
        return 0.0
    return dot / (left_norm * right_norm)


class KnowledgeStore:
    """SQLite-backed document and passage index."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or default_knowledge_db())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            connection.executescript(_SCHEMA)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.execute(
                "INSERT OR IGNORE INTO embedding_state(id, status, updated_at) VALUES (1, 'disabled', ?)",
                (_now(),),
            )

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

    @property
    def embedder(self) -> _Embedder | None:
        return _embedder()

    def _add_link(
        self,
        connection: sqlite3.Connection,
        first: str,
        second: str,
        kind: str,
        score: float,
    ) -> None:
        now = _now()
        for parent, related in {(first, second), (second, first)}:
            connection.execute(
                "INSERT OR IGNORE INTO links(parent_id, related_id, kind, score, created_at) VALUES (?, ?, ?, ?, ?)",
                (parent, related, kind, score, now),
            )

    def index_document(
        self,
        source_type: str,
        source_ref: str,
        title: str,
        text: str,
        *,
        allow_duplicates: bool = False,
    ) -> dict[str, Any]:
        source_type = (source_type or "").strip()
        source_ref = (source_ref or "").strip()
        title = (title or "").strip()
        if not source_type:
            raise KnowledgeError("source_type is required.")
        if not source_ref:
            raise KnowledgeError("source_ref is required.")
        if not title:
            raise KnowledgeError("title is required.")
        if not isinstance(text, str):
            raise KnowledgeError("text must be a string.")
        if len(text) > MAX_TEXT_CHARS:
            raise KnowledgeError(f"Document exceeds {MAX_TEXT_CHARS} characters.")

        digest = _sha256(text)
        now = _now()
        warnings: list[str] = []
        with self._connection() as connection:
            document = connection.execute(
                "SELECT * FROM documents WHERE source_type = ? AND source_ref = ? AND deleted_at IS NULL",
                (source_type, source_ref),
            ).fetchone()
            latest = None
            if document:
                latest = connection.execute(
                    "SELECT * FROM document_versions WHERE document_id = ? AND is_current = 1",
                    (document["id"],),
                ).fetchone()

            if latest and latest["content_sha256"] == digest and latest["title"] == title:
                return {
                    "status": "unchanged",
                    "document_id": document["id"],
                    "version": latest["version"],
                    "chunk_count": self._chunk_count(connection, latest["id"]),
                    "duplicate_of": None,
                    "source_type": source_type,
                    "source_ref": source_ref,
                    "warnings": [],
                }

            if not allow_duplicates:
                duplicate = connection.execute(
                    """
                    SELECT d.id AS document_id, v.version AS version
                    FROM document_versions v
                    JOIN documents d ON d.id = v.document_id
                    WHERE v.content_sha256 = ? AND v.is_current = 1
                      AND d.deleted_at IS NULL AND d.id != ?
                    ORDER BY v.version DESC LIMIT 1
                    """,
                    (digest, document["id"] if document else ""),
                ).fetchone()
                if duplicate:
                    if document:
                        self._add_link(
                            connection, document["id"], duplicate["document_id"], "duplicate", 1.0
                        )
                    return {
                        "status": "duplicate",
                        "document_id": duplicate["document_id"],
                        "version": duplicate["version"],
                        "chunk_count": self._chunk_count(connection, self._current_version_id(connection, duplicate["document_id"])),
                        "duplicate_of": duplicate["document_id"],
                        "source_type": source_type,
                        "source_ref": source_ref,
                        "warnings": [],
                    }

            is_new = document is None
            if is_new:
                document_id = uuid.uuid4().hex
                connection.execute(
                    "INSERT INTO documents(id, source_type, source_ref, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (document_id, source_type, source_ref, title, now, now),
                )
                version = 1
                previous_version_id = None
            else:
                document_id = document["id"]
                version = (latest["version"] if latest else 0) + 1
                previous_version_id = latest["id"] if latest else None
                connection.execute(
                    "UPDATE documents SET title = ?, updated_at = ? WHERE id = ?",
                    (title, now, document_id),
                )
                if previous_version_id:
                    connection.execute(
                        "UPDATE document_versions SET is_current = 0 WHERE id = ?", (previous_version_id,)
                    )

            version_id = uuid.uuid4().hex
            connection.execute(
                """
                INSERT INTO document_versions(id, document_id, version, content_sha256, title, text, is_current, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (version_id, document_id, version, digest, title, text, now),
            )

            chunks = chunk_text(text, title)
            chunk_ids: list[int] = []
            for index, chunk in enumerate(chunks):
                cursor = connection.execute(
                    """
                    INSERT INTO chunks(version_id, ordinal, heading, text, start_offset, end_offset)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (version_id, index, chunk["heading"] or None, chunk["text"], chunk["start"], chunk["end"]),
                )
                chunk_ids.append(int(cursor.lastrowid))

            embedder = self.embedder
            if embedder is not None:
                try:
                    vectors = embedder.embed([chunk["text"] for chunk in chunks])
                    dimension = len(vectors[0])
                    connection.executemany(
                        "INSERT OR REPLACE INTO embeddings(chunk_id, model, dim, vector, updated_at) VALUES (?, ?, ?, ?, ?)",
                        [
                            (chunk_ids[index], embedder.model, dimension, _pack_vector(vector), now)
                            for index, vector in enumerate(vectors)
                        ],
                    )
                    connection.execute(
                        "UPDATE embedding_state SET model = ?, dim = ?, status = 'ready', detail = NULL, updated_at = ? WHERE id = 1",
                        (embedder.model, dimension, now),
                    )
                except Exception as exc:
                    connection.execute(
                        "UPDATE embedding_state SET status = 'unavailable', detail = ?, updated_at = ? WHERE id = 1",
                        (str(exc)[:1000], now),
                    )
                    warnings.append(f"Semantic embeddings unavailable: {exc}")

            self._link_near_duplicates(connection, document_id, text, exclude=previous_version_id)

            return {
                "status": "indexed",
                "document_id": document_id,
                "version": version,
                "chunk_count": len(chunks),
                "duplicate_of": None,
                "source_type": source_type,
                "source_ref": source_ref,
                "warnings": warnings,
            }

    @staticmethod
    def _current_version_id(connection: sqlite3.Connection, document_id: str) -> str:
        row = connection.execute(
            "SELECT id FROM document_versions WHERE document_id = ? AND is_current = 1",
            (document_id,),
        ).fetchone()
        return row["id"] if row else ""

    @staticmethod
    def _chunk_count(connection: sqlite3.Connection, version_id: str) -> int:
        return connection.execute(
            "SELECT COUNT(*) AS count FROM chunks WHERE version_id = ?", (version_id,)
        ).fetchone()["count"]

    def _link_near_duplicates(
        self,
        connection: sqlite3.Connection,
        document_id: str,
        text: str,
        *,
        exclude: str | None,
    ) -> None:
        if len(text) > MAX_NEAR_DUPLICATE_CHARS:
            return
        rows = connection.execute(
            """
            SELECT d.id AS document_id, v.id AS version_id, v.text
            FROM documents d
            JOIN document_versions v ON v.document_id = d.id AND v.is_current = 1
            WHERE d.deleted_at IS NULL AND d.id != ?
            ORDER BY d.updated_at DESC LIMIT 500
            """,
            (document_id,),
        ).fetchall()
        for row in rows:
            if row["version_id"] == exclude:
                continue
            score = _near_duplicate_score(text, row["text"])
            if score >= NEAR_DUPLICATE_SCORE:
                self._add_link(connection, document_id, row["document_id"], "near_duplicate", round(score, 4))

    def _version_row(self, connection: sqlite3.Connection, version_id: str) -> sqlite3.Row | None:
        return connection.execute(
            """
            SELECT v.id, v.document_id, v.version, v.title, v.text, v.content_sha256, v.created_at,
                   d.source_type, d.source_ref, d.title AS document_title
            FROM document_versions v
            JOIN documents d ON d.id = v.document_id
            WHERE v.id = ?
            """,
            (version_id,),
        ).fetchone()

    def get_version_text(self, version_id: str) -> str:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT text FROM document_versions WHERE id = ?", (version_id,)
            ).fetchone()
        if row is None:
            raise KnowledgeError("Version not found.")
        return row["text"]

    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        mode: str = "hybrid",
        document_ids: Sequence[str] | None = None,
        include_versions: bool = False,
        candidate_limit: int = 50,
    ) -> dict[str, Any]:
        query = (query or "").strip()
        if not query:
            raise KnowledgeError("query is required.")
        if mode not in {"lexical", "semantic", "hybrid"}:
            raise KnowledgeError("mode must be lexical, semantic or hybrid.")
        if not 1 <= top_k <= MAX_SEARCH_RESULTS:
            raise KnowledgeError("top_k must be between 1 and 100.")
        if document_ids is not None:
            document_ids = list(document_ids)
            if not document_ids:
                return {"query": query, "mode": mode, "semantic_available": False, "results": []}
        if candidate_limit < top_k:
            candidate_limit = top_k * 4

        with self._connection() as connection:
            expression = _fts_expression(query) if mode in {"lexical", "hybrid"} else None
            lexical_rows: list[sqlite3.Row] = []
            if expression:
                clauses = ["chunks_fts MATCH ?"]
                parameters: list[Any] = [expression]
                if document_ids is not None:
                    clauses.append(f"d.id IN ({','.join('?' for _ in document_ids)})")
                    parameters.extend(document_ids)
                if not include_versions:
                    clauses.append("v.is_current = 1")
                lexical_rows = connection.execute(
                    f"""
                    SELECT c.id AS chunk_id, bm25(chunks_fts, 10.0) AS lexical_score
                    FROM chunks_fts
                    JOIN chunks c ON c.id = chunks_fts.rowid
                    JOIN document_versions v ON v.id = c.version_id
                    JOIN documents d ON d.id = v.document_id
                    WHERE {' AND '.join(clauses)}
                    ORDER BY bm25(chunks_fts, 10.0)
                    LIMIT ?
                    """,
                    (*parameters, candidate_limit),
                ).fetchall()

            semantic_rows: list[sqlite3.Row] = []
            semantic_available = False
            if mode in {"semantic", "hybrid"}:
                embedder = self.embedder
                if embedder is not None:
                    state = connection.execute("SELECT * FROM embedding_state WHERE id = 1").fetchone()
                    if state and state["status"] == "ready" and state["model"] == embedder.model:
                        try:
                            query_vector = embedder.embed([query])[0]
                            semantic_rows = self._semantic_rows(connection, query_vector, document_ids, include_versions, candidate_limit)
                            semantic_available = True
                        except Exception:
                            semantic_available = False

            lexical_rank = {row["chunk_id"]: rank for rank, row in enumerate(lexical_rows, start=1)}
            semantic_rank = {row["chunk_id"]: rank for rank, row in enumerate(semantic_rows, start=1)}
            fused: dict[str, float] = {}
            for chunk_id, rank in lexical_rank.items():
                fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (60 + rank)
            for chunk_id, rank in semantic_rank.items():
                fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (60 + rank)

            ordered_ids = sorted(fused, key=fused.get, reverse=True)[:top_k]
            if not ordered_ids:
                return {
                    "query": query,
                    "mode": mode,
                    "semantic_available": semantic_available,
                    "results": [],
                }

            placeholders = ",".join("?" for _ in ordered_ids)
            rows = connection.execute(
                f"""
                SELECT c.id AS chunk_id, c.version_id, c.ordinal, c.heading, c.text,
                       c.start_offset, c.end_offset,
                       d.id AS document_id, d.source_type, d.source_ref,
                       v.title AS version_title, v.version
                FROM chunks c
                JOIN document_versions v ON v.id = c.version_id
                JOIN documents d ON d.id = v.document_id
                WHERE c.id IN ({placeholders})
                """,
                ordered_ids,
            ).fetchall()
            by_id = {row["chunk_id"]: row for row in rows}
            results = []
            for chunk_id in ordered_ids:
                row = by_id.get(chunk_id)
                if row is None:
                    continue
                results.append(
                    {
                        "chunk_id": row["chunk_id"],
                        "document_id": row["document_id"],
                        "version_id": row["version_id"],
                        "version": row["version"],
                        "title": row["version_title"],
                        "source_type": row["source_type"],
                        "source_ref": row["source_ref"],
                        "heading": row["heading"],
                        "text": row["text"],
                        "start_offset": row["start_offset"],
                        "end_offset": row["end_offset"],
                        "score": round(fused[chunk_id], 8),
                        "lexical_rank": lexical_rank.get(chunk_id),
                        "semantic_rank": semantic_rank.get(chunk_id),
                        "citation": {
                            "id": row["document_id"],
                            "title": row["version_title"],
                            "content": row["text"],
                            "chunk_id": row["chunk_id"],
                            "version": row["version"],
                            "source_type": row["source_type"],
                            "source_ref": row["source_ref"],
                            "heading": row["heading"],
                            "start_offset": row["start_offset"],
                            "end_offset": row["end_offset"],
                        },
                    }
                )
            return {
                "query": query,
                "mode": mode,
                "semantic_available": semantic_available,
                "results": results,
            }

    def _semantic_rows(
        self,
        connection: sqlite3.Connection,
        query_vector: Sequence[float],
        document_ids: Sequence[str] | None,
        include_versions: bool,
        limit: int,
    ) -> list[dict[str, Any]]:
        query_array = _unpack_vector(_pack_vector(query_vector))
        clauses = ["e.model = (SELECT model FROM embedding_state WHERE id = 1)"]
        parameters: list[Any] = []
        if document_ids is not None:
            clauses.append(f"d.id IN ({','.join('?' for _ in document_ids)})")
            parameters.extend(document_ids)
        if not include_versions:
            clauses.append("v.is_current = 1")
        rows = connection.execute(
            f"""
            SELECT c.id AS chunk_id, e.vector
            FROM embeddings e
            JOIN chunks c ON c.id = e.chunk_id
            JOIN document_versions v ON v.id = c.version_id
            JOIN documents d ON d.id = v.document_id
            WHERE {' AND '.join(clauses)}
            """,
            parameters,
        ).fetchall()
        scored: list[tuple[float, str]] = []
        for row in rows:
            score = _cosine(query_array, _unpack_vector(row["vector"]))
            scored.append((score, row["chunk_id"]))
        scored.sort(reverse=True)
        return [{"chunk_id": chunk_id} for _, chunk_id in scored[:limit]]

    def documents(self, *, include_deleted: bool = False) -> list[dict[str, Any]]:
        with self._connection() as connection:
            clauses = "" if include_deleted else "WHERE d.deleted_at IS NULL"
            rows = connection.execute(
                f"""
                SELECT d.id, d.source_type, d.source_ref, d.title, d.created_at, d.updated_at,
                       (SELECT COUNT(*) FROM document_versions v WHERE v.document_id = d.id) AS version_count,
                       (SELECT v.version FROM document_versions v WHERE v.document_id = d.id ORDER BY v.version DESC LIMIT 1) AS latest_version,
                       (SELECT COUNT(*) FROM chunks c JOIN document_versions v ON v.id = c.version_id WHERE v.document_id = d.id AND v.is_current = 1) AS chunk_count
                FROM documents d
                {clauses}
                ORDER BY d.updated_at DESC
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def versions(self, document_id: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT v.id, v.version, v.content_sha256, v.title, v.created_at, v.is_current,
                       (SELECT COUNT(*) FROM chunks c WHERE c.version_id = v.id) AS chunk_count
                FROM document_versions v
                WHERE v.document_id = ?
                ORDER BY v.version DESC
                """,
                (document_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def links(self, document_id: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT l.kind, l.score, l.created_at,
                       d.id AS related_id, d.source_type, d.source_ref, d.title
                FROM links l
                JOIN documents d ON d.id = CASE WHEN l.parent_id = ? THEN l.related_id ELSE l.parent_id END
                WHERE l.parent_id = ? OR l.related_id = ?
                ORDER BY l.created_at DESC
                """,
                (document_id, document_id, document_id),
            ).fetchall()
            return [dict(row) for row in rows]

    def delete_document(self, document_id: str) -> bool:
        with self._connection() as connection:
            cursor = connection.execute("DELETE FROM documents WHERE id = ?", (document_id,))
            return cursor.rowcount > 0

    def stats(self) -> dict[str, Any]:
        with self._connection() as connection:
            documents = connection.execute("SELECT COUNT(*) AS count FROM documents WHERE deleted_at IS NULL").fetchone()["count"]
            chunks = connection.execute(
                """
                SELECT COUNT(*) AS count FROM chunks c
                JOIN document_versions v ON v.id = c.version_id
                JOIN documents d ON d.id = v.document_id
                WHERE d.deleted_at IS NULL AND v.is_current = 1
                """
            ).fetchone()["count"]
            state = connection.execute("SELECT status, model, detail FROM embedding_state WHERE id = 1").fetchone()
            return {
                "documents": documents,
                "chunks": chunks,
                "embeddings": {
                    "status": state["status"] if state else "disabled",
                    "model": state["model"] if state else None,
                    "detail": state["detail"] if state else None,
                },
            }

    def export_document(self, document_id: str, *, version: int | None = None) -> dict[str, Any]:
        with self._connection() as connection:
            document = connection.execute(
                "SELECT * FROM documents WHERE id = ? AND deleted_at IS NULL", (document_id,)
            ).fetchone()
            if document is None:
                raise KnowledgeError("Document not found.")
            if version is None:
                selected = connection.execute(
                    "SELECT * FROM document_versions WHERE document_id = ? AND is_current = 1",
                    (document_id,),
                ).fetchone()
            else:
                selected = connection.execute(
                    "SELECT * FROM document_versions WHERE document_id = ? AND version = ?",
                    (document_id, version),
                ).fetchone()
            if selected is None:
                raise KnowledgeError("Version not found.")
            chunks = connection.execute(
                """
                SELECT id, ordinal, heading, text, start_offset, end_offset
                FROM chunks WHERE version_id = ? ORDER BY ordinal
                """,
                (selected["id"],),
            ).fetchall()
            return {
                "document": {key: document[key] for key in ("id", "source_type", "source_ref", "title", "created_at", "updated_at")},
                "version": {
                    "id": selected["id"],
                    "version": selected["version"],
                    "content_sha256": selected["content_sha256"],
                    "title": selected["title"],
                    "created_at": selected["created_at"],
                    "text": selected["text"],
                },
                "chunks": [dict(row) for row in chunks],
                "links": self.links(document_id),
            }


def index_file(
    store: KnowledgeStore,
    path: str | Path,
    *,
    title: str | None = None,
    source_type: str = "file",
    source_ref: str | None = None,
) -> dict[str, Any]:
    source = Path(path)
    text = extract_text(source)
    ref = source_ref or str(source)
    return store.index_document(
        source_type=source_type,
        source_ref=ref,
        title=title or source.stem,
        text=text,
    )


def index_directory(
    store: KnowledgeStore,
    root: str | Path,
    *,
    source_type: str = "directory",
    excludes: Iterable[str] = (),
    suffixes: set[str] | None = None,
    limit: int = MAX_DIRECTORY_FILES,
) -> dict[str, Any]:
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise KnowledgeError(f"Directory not found: {root_path}")
    wanted = {suffix.lower() for suffix in (suffixes or SUPPORTED_SUFFIXES)}
    patterns = tuple(excludes)
    files = [
        path
        for path in sorted(root_path.rglob("*"))
        if path.is_file()
        and path.suffix.lower() in wanted
        and not _excluded(path, root_path, patterns)
    ]
    if len(files) > limit:
        raise KnowledgeError(f"Refusing to index {len(files)} files; limit is {limit}.")
    results = []
    failed = []
    for path in files:
        try:
            results.append(
                index_file(
                    store,
                    path,
                    title=path.stem,
                    source_type=source_type,
                    source_ref=path.relative_to(root_path).as_posix(),
                )
            )
        except KnowledgeError as exc:
            failed.append({"source_ref": path.relative_to(root_path).as_posix(), "error": str(exc)})
    return {
        "root": str(root_path),
        "files": len(files),
        "indexed": sum(1 for item in results if item["status"] == "indexed"),
        "unchanged": sum(1 for item in results if item["status"] == "unchanged"),
        "duplicate": sum(1 for item in results if item["status"] == "duplicate"),
        "failed": failed,
        "results": results,
    }


def _excluded(path: Path, root: Path, patterns: Sequence[str]) -> bool:
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        relative = path.as_posix()
    for pattern in patterns:
        if _match_pattern(relative, pattern):
            return True
    return False


def _match_pattern(relative: str, pattern: str) -> bool:
    import fnmatch

    if pattern.endswith("/**"):
        return relative == pattern[:-3] or relative.startswith(pattern[:-3] + "/")
    if pattern.startswith("**/"):
        return fnmatch.fnmatch(relative, pattern[3:]) or fnmatch.fnmatch(Path(relative).name, pattern[3:])
    return fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(Path(relative).name, pattern)


def index_vault(
    store: KnowledgeStore,
    vault_path: str | Path,
    *,
    excludes: Iterable[str] = (".obsidian/**", "**/.obsidian/**", "**/attachments/**"),
    include: Iterable[str] = ("*.md", "*.markdown", "*.txt"),
) -> dict[str, Any]:
    vault = Path(vault_path).resolve()
    if not vault.is_dir():
        raise KnowledgeError(f"Vault not found: {vault}")
    suffixes = {Path(pattern).suffix.lower() for pattern in include if Path(pattern).suffix}
    return index_directory(
        store,
        vault,
        source_type="obsidian",
        excludes=excludes,
        suffixes=suffixes or {".md", ".markdown", ".txt"},
    )


def index_repository(
    store: KnowledgeStore,
    repo_url: str,
    *,
    ref: str = "main",
    subdir: str = ".",
    cache_dir: str | Path | None = None,
    excludes: Iterable[str] = (".git/**", "**/.git/**", "**/node_modules/**", "**/venv/**", "**/.venv/**"),
) -> dict[str, Any]:
    raw = (repo_url or "").strip()
    if not raw:
        raise KnowledgeError("repo_url is required.")
    local_path = Path(raw)
    if local_path.is_dir():
        repo_dir = local_path
        name = repo_dir.resolve().name or "repository"
    else:
        url = _redact_secret(raw)
        if not url.startswith(("https://", "http://", "git@", "file://")):
            raise KnowledgeError("repo_url must be a local directory or an https/http, git@ or file:// URL.")
        allowlist = os.environ.get("STUDIO_KNOWLEDGE_REPO_ALLOWLIST", "").strip()
        if allowlist:
            normalized = url.rstrip("/").lower()
            if not any(
                pattern.strip().lower() in normalized
                for pattern in allowlist.split(",")
                if pattern.strip()
            ):
                raise KnowledgeError("Repository is not allowed by STUDIO_KNOWLEDGE_REPO_ALLOWLIST.")
        cache = Path(cache_dir or os.environ.get("STUDIO_KNOWLEDGE_CACHE", ".cache/knowledge"))
        cache.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", url.rstrip("/").split("/")[-1].replace(".git", ""))[:80] or "repository"
        repo_dir = cache / name
        if repo_dir.exists():
            _git(repo_dir, ["fetch", "--depth", "1", "origin", ref])
            _git(repo_dir, ["reset", "--hard", "FETCH_HEAD"])
        else:
            _git(cache, ["clone", "--depth", "1", "--branch", ref, url, str(repo_dir)])
    root = (repo_dir / subdir).resolve()
    if not root.is_dir():
        raise KnowledgeError(f"Subdirectory not found in repository: {subdir}")
    return index_directory(
        store,
        root,
        source_type="repository",
        excludes=excludes,
    )


def _git(cwd: Path, arguments: Sequence[str]) -> str:
    try:
        result = subprocess.run(
            ["git", *arguments],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "git command failed").strip()
        raise KnowledgeError(f"git failed: {_redact_secret(detail)[-1000:]}") from exc
    except Exception as exc:
        raise KnowledgeError(f"git failed: {exc}") from exc
    return result.stdout


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m studio.knowledge", description="Index and search Studio knowledge.")
    parser.add_argument("--db", help="Knowledge SQLite path (default: $STUDIO_KNOWLEDGE_DB or data/knowledge.db)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_index_options(command: argparse.ArgumentParser) -> None:
        command.add_argument("--json", action="store_true", help="Emit JSON")

    file_parser = subparsers.add_parser("file", help="Index one supported file")
    file_parser.add_argument("path")
    file_parser.add_argument("--title")
    file_parser.add_argument("--source-type", default="file")
    add_index_options(file_parser)

    directory_parser = subparsers.add_parser("directory", help="Index a directory tree")
    directory_parser.add_argument("path")
    directory_parser.add_argument("--source-type", default="directory")
    directory_parser.add_argument("--exclude", action="append", default=[], help="Glob path to exclude (repeatable)")
    directory_parser.add_argument("--limit", type=int, default=MAX_DIRECTORY_FILES)
    add_index_options(directory_parser)

    vault_parser = subparsers.add_parser("vault", help="Index an Obsidian vault (read-only, selective)")
    vault_parser.add_argument("path")
    vault_parser.add_argument("--exclude", action="append", default=[], help="Extra glob path to exclude")
    add_index_options(vault_parser)

    repository_parser = subparsers.add_parser("repository", help="Clone and index an explicitly supplied Git repository")
    repository_parser.add_argument("url")
    repository_parser.add_argument("--ref", default="main")
    repository_parser.add_argument("--subdir", default=".")
    repository_parser.add_argument("--cache-dir")
    repository_parser.add_argument("--exclude", action="append", default=[])
    add_index_options(repository_parser)

    search_parser = subparsers.add_parser("search", help="Search the knowledge base")
    search_parser.add_argument("query")
    search_parser.add_argument("--top-k", type=int, default=5)
    search_parser.add_argument("--mode", choices=["lexical", "semantic", "hybrid"], default="hybrid")
    search_parser.add_argument("--json", action="store_true")

    documents_parser = subparsers.add_parser("documents", help="List indexed documents")
    documents_parser.add_argument("--json", action="store_true")

    versions_parser = subparsers.add_parser("versions", help="List versions of a document")
    versions_parser.add_argument("document_id")
    versions_parser.add_argument("--json", action="store_true")

    links_parser = subparsers.add_parser("links", help="Show duplicate/near-duplicate links")
    links_parser.add_argument("document_id")
    links_parser.add_argument("--json", action="store_true")

    delete_parser = subparsers.add_parser("delete", help="Delete a document and all its versions")
    delete_parser.add_argument("document_id")
    delete_parser.add_argument("--json", action="store_true")

    stats_parser = subparsers.add_parser("stats", help="Show index statistics")
    stats_parser.add_argument("--json", action="store_true")

    export_parser = subparsers.add_parser("export", help="Export a document version with chunk offsets")
    export_parser.add_argument("document_id")
    export_parser.add_argument("--version", type=int)
    export_parser.add_argument("--out", help="Write JSON here instead of stdout")
    export_parser.add_argument("--json", action="store_true")
    return parser


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    store = KnowledgeStore(arguments.db) if getattr(arguments, "db", None) else KnowledgeStore()
    try:
        if arguments.command == "file":
            result = index_file(store, arguments.path, title=arguments.title, source_type=arguments.source_type)
            _print_json(result) if arguments.json else print(
                f"{result['status']}: document {result['document_id']} version {result['version']} "
                f"({result['chunk_count']} chunks)"
            )
        elif arguments.command == "directory":
            result = index_directory(
                store,
                arguments.path,
                source_type=arguments.source_type,
                excludes=arguments.exclude,
                limit=arguments.limit,
            )
            _print_json(result) if arguments.json else print(
                f"Indexed {result['indexed']} unchanged {result['unchanged']} duplicate {result['duplicate']} "
                f"failed {len(result['failed'])} of {result['files']} files."
            )
        elif arguments.command == "vault":
            result = index_directory(
                store,
                arguments.path,
                source_type="obsidian",
                title="Obsidian vault",
                excludes=(".obsidian/**", "**/.obsidian/**", "**/attachments/**", *arguments.exclude),
                suffixes={".md", ".markdown", ".txt"},
            )
            _print_json(result) if arguments.json else print(
                f"Vault: indexed {result['indexed']} unchanged {result['unchanged']} "
                f"duplicate {result['duplicate']} of {result['files']} files."
            )
        elif arguments.command == "repository":
            result = index_repository(
                store,
                arguments.url,
                ref=arguments.ref,
                subdir=arguments.subdir,
                cache_dir=arguments.cache_dir,
                excludes=arguments.exclude,
            )
            _print_json(result) if arguments.json else print(
                f"Repository: indexed {result['indexed']} unchanged {result['unchanged']} "
                f"duplicate {result['duplicate']} of {result['files']} files."
            )
        elif arguments.command == "search":
            result = store.search(arguments.query, top_k=arguments.top_k, mode=arguments.mode)
            if arguments.json:
                _print_json(result)
            else:
                if not result["results"]:
                    print("No results.")
                    if not result["semantic_available"] and arguments.mode == "semantic":
                        print("Semantic search is unavailable: no embedding model is configured or ready.")
                for rank, item in enumerate(result["results"], start=1):
                    citation = item["citation"]
                    print(
                        f"{rank}. [{item['score']:.4f}] {item['title']} "
                        f"(chunk {item['chunk_id']}, offset {item['start_offset']}-{item['end_offset']})"
                    )
                    print(f"   {citation['heading'] or '(no heading)'}")
                    print(f"   {citation['content'][:500].replace(chr(10), ' ')}")
        elif arguments.command == "documents":
            items = store.documents()
            _print_json({"items": items}) if arguments.json else print(
                "\n".join(
                    f"{item['id']} v{item['latest_version']} chunks={item['chunk_count']} {item['source_type']}:{item['source_ref']}"
                    for item in items
                )
            )
        elif arguments.command == "versions":
            items = store.versions(arguments.document_id)
            _print_json({"items": items}) if arguments.json else print(
                "\n".join(
                    f"v{item['version']} current={bool(item['is_current'])} chunks={item['chunk_count']} {item['created_at']}"
                    for item in items
                )
            )
        elif arguments.command == "links":
            items = store.links(arguments.document_id)
            _print_json({"items": items}) if arguments.json else print(
                "\n".join(f"{item['kind']} {item['related_id']} score={item['score']}" for item in items) or "No links."
            )
        elif arguments.command == "delete":
            deleted = store.delete_document(arguments.document_id)
            _print_json({"deleted": deleted}) if arguments.json else print("Deleted." if deleted else "Not found.")
        elif arguments.command == "stats":
            _print_json(store.stats()) if arguments.json else print(json.dumps(store.stats(), indent=2, sort_keys=True))
        elif arguments.command == "export":
            payload = store.export_document(arguments.document_id, version=arguments.version)
            text = json.dumps(payload, ensure_ascii=False, indent=2)
            if arguments.out:
                Path(arguments.out).write_text(text, encoding="utf-8")
                print(f"Wrote {arguments.out}")
            elif arguments.json:
                _print_json(payload)
            else:
                print(payload["version"]["text"])
        return 0
    except KnowledgeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"database error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())