"""Bounded, read-only access to an operator's private local PDF and guide index.

Vendored from Wealth-Command-Center's `wealth_command_center/esoteric_library.py`
so the Studio exposes the same operator-owned index without a server dependency.
The library folder and its contents stay outside the repository; only the bounded
reader is vendored. No library content is bundled or logged.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections import Counter
from pathlib import Path

ENV_VAR = "STUDIO_ESOTERIC_LIBRARY"
GUIDES_ENV_VAR = "STUDIO_ESOTERIC_LIBRARY_GUIDES"
GUIDE_FILENAMES = frozenset(
    {
        "enoch-esdras-sources.md",
        "patch-tarot-supplement.md",
        "patch-tarot-holy-arcana.md",
        "patch-tarot-major-arcana.md",
        "patch-tarot-minor-coins.md",
        "patch-tarot-minor-cups.md",
        "patch-tarot-minor-swords.md",
        "patch-tarot-minor-wands.md",
        "patch-tarot-royal-arcana.md",
    }
)
MAX_QUERY_CHARS = 200
MAX_TERMS = 12
MAX_RESULTS = 25
SNIPPET_BEFORE = 100
SNIPPET_CHARS = 280
MAX_CATALOG_BYTES = 1024 * 1024
MAX_PDF_SOURCES = 256
MAX_PDF_INDEX_BYTES = 8 * 1024 * 1024
MAX_PDF_SEARCH_BYTES = 64 * 1024 * 1024
MAX_GUIDE_BYTES = 128 * 1024
MAX_HEADING_CHARS = 160
STATUSES = {"text-searchable", "partial-text", "image-only"}
_ID = re.compile(r"[0-9a-f]{16}")
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*)$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LINK = re.compile(r"!?\[([^\[\]\n]*)\]\((?:[^()\n]|\([^()\n]*\))*\)|!?\[([^\[\]\n]*)\]\[[^\[\]\n]*\]")
_LINK_DEF = re.compile(r"^ {0,3}\[[^\[\]]+\]:")
_ADDRESS = re.compile(
    r"(?:(?<![\w.+-])[a-z][a-z0-9+.-]*://|www\.|(?<!\w)[a-z]:[/\\]|\\\\|"
    r"(?<![\w/])/(?!/))[^\s<>`\])]+",
    re.I,
)
CAVEATS = (
    "Results cite physical PDF pages, which can differ from printed page numbers.",
    "Automated extraction can garble equations, columns and glyphs; verify against the PDF before quoting.",
    "Image-only and sparse pages may be missed; no result is not proof of absence.",
    "Sources are author claims and traditions, not verified science, medicine or prediction.",
)
GUIDE_CAVEAT = (
    "Guide sections are cited by filename and heading; linked and referenced material is not searched."
)


class LibraryError(ValueError):
    """Expected, user-correctable library problem; message contains no file contents."""


def library_root(root: str | os.PathLike | None = None) -> Path:
    value = root if root is not None else os.environ.get(ENV_VAR, "")
    if not value:
        raise LibraryError(f"Esoteric Library is not configured; set {ENV_VAR} to the library folder.")
    try:
        path = Path(value).expanduser()
        if not path.is_absolute() or str(path).startswith(("//", "\\\\")):
            raise LibraryError(f"{ENV_VAR} must be an absolute local path.")
        path = path.resolve()
        if str(path).startswith(("//", "\\\\")):
            raise LibraryError(f"{ENV_VAR} must be an absolute local path.")
        (path / "catalog.json").lstat()
    except FileNotFoundError:
        raise LibraryError("Esoteric Library catalog.json was not found at the configured folder.") from None
    except (OSError, RuntimeError):
        raise LibraryError("Esoteric Library folder or catalog.json is inaccessible.") from None
    return path


def _entry(path: Path, *, directory: bool = False) -> os.stat_result:
    info = path.lstat()
    regular = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not regular or getattr(info, "st_reparse_tag", 0) or (not directory and info.st_nlink > 1):
        raise LibraryError("Unsafe library entry: expected an ordinary, unlinked file or directory.")
    return info


def _read_bytes(path: Path, cap: int, *, info: os.stat_result | None = None) -> bytes:
    info = info if info is not None else _entry(path)
    if info.st_size > cap:
        raise LibraryError("file exceeds read limit")
    flags = (
        os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink > 1
            or (opened.st_ino and info.st_ino and not os.path.samestat(info, opened))
        ):
            raise LibraryError("Unsafe library entry: file changed while opening.")
        data = stream.read(cap + 1)
    if len(data) > cap:
        raise LibraryError("file exceeds read limit")
    return data


def _catalog(root: Path) -> list[dict]:
    try:
        data = json.loads(_read_bytes(root / "catalog.json", MAX_CATALOG_BYTES).decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise LibraryError("Esoteric Library catalog.json is unreadable or invalid JSON.") from None
    sources = data.get("sources") if isinstance(data, dict) else None
    if not isinstance(sources, list):
        raise LibraryError("Esoteric Library catalog.json has no sources list.")
    if len(sources) > MAX_PDF_SOURCES:
        raise LibraryError(f"Esoteric Library catalog exceeds {MAX_PDF_SOURCES} PDF sources.")
    records = []
    ids = set()
    for item in sources:
        if not isinstance(item, dict):
            raise LibraryError("Esoteric Library catalog contains a malformed source record.")
        ident, name, status = item.get("id"), item.get("filename"), item.get("status")
        pages, text_pages = item.get("pages"), item.get("pages_with_substantial_text")
        basename = name.replace("\\", "/").rsplit("/", 1)[-1] if isinstance(name, str) else ""
        if (
            not isinstance(ident, str)
            or not _ID.fullmatch(ident)
            or ident in ids
            or not basename
            or len(basename) > 255
            or not basename.isprintable()
            or not isinstance(status, str)
            or status not in STATUSES
            or type(pages) is not int
            or type(text_pages) is not int
            or not 0 <= text_pages <= pages
        ):
            raise LibraryError("Esoteric Library catalog contains a malformed source record.")
        ids.add(ident)
        records.append(
            {
                "id": ident,
                "filename": basename,
                "status": status,
                "pages": pages,
                "pages_with_substantial_text": text_pages,
                "text_file": item.get("text_file"),
            }
        )
    return records


def _text_path(root: Path, record: dict) -> Path:
    # The catalog cannot redirect a read, even to a different PDF index in the same folder.
    relative = f"text/{record['id']}.json"
    supplied = record.get("text_file")
    if not isinstance(supplied, str) or supplied.replace("\\", "/") != relative:
        raise LibraryError("Unsafe or unexpected text index path in the Esoteric Library catalog.")
    return root / relative


def _text_entry(file: Path) -> os.stat_result:
    _entry(file.parent, directory=True)
    return _entry(file)


def _enabled_guides() -> tuple[str, ...]:
    setting = os.environ.get(GUIDES_ENV_VAR, "")
    if not setting.strip():
        return ()
    names = tuple(name.strip() for name in setting.split(","))
    if (
        len(names) > len(GUIDE_FILENAMES)
        or len(set(names)) != len(names)
        or any(name not in GUIDE_FILENAMES for name in names)
    ):
        raise LibraryError(
            f"{GUIDES_ENV_VAR} must be a comma-separated list of distinct approved guide filenames."
        )
    return tuple(sorted(names))


def _guide_info(file: Path) -> tuple[os.stat_result | None, str | None]:
    try:
        info = _entry(file)
    except FileNotFoundError:
        return None, "missing guide"
    except OSError:
        return None, "unreadable guide"
    except LibraryError:
        return None, "unsafe guide entry"
    if info.st_size > MAX_GUIDE_BYTES:
        return None, "guide exceeds read limit"
    return info, None


def status(root: str | os.PathLike | None = None) -> dict:
    path = library_root(root)
    records = _catalog(path)
    missing = []
    for record in records:
        try:
            _text_entry(_text_path(path, record))
        except FileNotFoundError:
            missing.append(record["filename"])
        except OSError:
            raise LibraryError("Esoteric Library text index metadata is inaccessible.") from None
    names = _enabled_guides()
    guides = [{"filename": name, "status": _guide_info(path / name)[1] or "available"} for name in names]
    counts = {name: sum(r["status"] == name for r in records) for name in sorted(STATUSES)}
    return {
        "configured": True,
        "sources": len(records),
        "status_counts": counts,
        "missing_text_indexes": missing,
        "image_only_sources": [r["filename"] for r in records if r["status"] == "image-only"],
        "catalog": [
            {k: r[k] for k in ("id", "filename", "status", "pages", "pages_with_substantial_text")}
            for r in records
        ],
        "guides": {"enabled": bool(names), "files": guides},
        "caveats": list(CAVEATS),
        "note": "Status checks catalog and file metadata; it does not read guides, hash PDFs or validate claims.",
    }


def _terms(query: str) -> list[str]:
    if not isinstance(query, str) or not query.strip():
        raise LibraryError("Search query must be non-empty text.")
    if len(query) > MAX_QUERY_CHARS:
        raise LibraryError(f"Search query must be at most {MAX_QUERY_CHARS} characters.")
    terms = [term.casefold() for term in query.split()]
    if len(terms) > MAX_TERMS:
        raise LibraryError(f"Search query may contain at most {MAX_TERMS} words.")
    return terms


def _match_snippet(text: str, terms: list[str]) -> str | None:
    folded = text.casefold()
    if not all(term in folded for term in terms):
        return None
    start = max(0, folded.find(terms[0]) - SNIPPET_BEFORE)
    # casefold may expand a character; correct the excerpt offset only when needed.
    if start and len(folded) != len(text):
        offset = 0
        for index, char in enumerate(text):
            offset += len(char.casefold())
            if offset > start:
                start = index
                break
    return re.sub(r"\s+", " ", text[start : start + SNIPPET_CHARS]).strip()


def _guide_line(line: str) -> str:
    # Plain labels remain searchable, but link destinations, reference definitions and HTML do not.
    if _LINK_DEF.match(line):
        return ""
    line = _LINK.sub(lambda match: match[1] or match[2] or "", line)
    return _ADDRESS.sub("", re.sub(r"<[^<>]*>", "", line))


def _guide_sections(markdown: str):
    headings: list[tuple[int, str]] = []
    seen: Counter[tuple[str, ...]] = Counter()
    body: list[str] = []
    fence = ""
    for line in markdown.splitlines():
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        match = _HEADING.match(line)
        if match:
            if headings and body:
                yield tuple(title for _, title in headings), "\n".join(body)
            level = len(match[1])
            while headings and headings[-1][0] >= level:
                headings.pop()
            title = _guide_line(re.sub(r"[ \t]+#+[ \t]*$", "", match[2])).strip()[:MAX_HEADING_CHARS]
            if not title:
                title = "Untitled section"
            key = tuple(label for _, label in headings) + (title,)
            seen[key] += 1
            label = title if seen[key] == 1 else f"{title} [{seen[key]}]"
            headings.append((level, label))
            body = [title]
        elif headings:
            body.append(_guide_line(line))
    if headings and body:
        yield tuple(title for _, title in headings), "\n".join(body)


def _search_guides(
    path: Path, names: tuple[str, ...], terms: list[str], limit: int
) -> tuple[list, int, list]:
    hits, total, skipped = [], 0, []
    for name in names:
        file = path / name
        info, reason = _guide_info(file)
        if info is not None:
            try:
                guide = _read_bytes(file, MAX_GUIDE_BYTES, info=info).decode("utf-8-sig")
            except (OSError, UnicodeDecodeError):
                reason = "unreadable guide"
            except LibraryError as exc:
                reason = str(exc)
            else:
                has_sections = False
                for headings, text in _guide_sections(guide):
                    has_sections = True
                    if (snippet := _match_snippet(text, terms)) is not None:
                        total += 1
                        if len(hits) < limit:
                            hits.append(
                                {
                                    "source_type": "markdown_guide",
                                    "filename": name,
                                    "heading": " › ".join(headings),
                                    "snippet": snippet,
                                }
                            )
                if not has_sections:
                    reason = "guide has no searchable headings"
        if reason is not None:
            skipped.append({"filename": name, "reason": reason})
    return hits, total, skipped


def search(
    query: str,
    limit: int = 10,
    root: str | os.PathLike | None = None,
    source_id: str | None = None,
    *,
    include_guides: bool = False,
) -> dict:
    terms = _terms(query)
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise LibraryError(f"limit must be an integer from 1 to {MAX_RESULTS}.")
    if source_id is not None and (not isinstance(source_id, str) or not _ID.fullmatch(source_id)):
        raise LibraryError("source_id must be a 16-character catalog id.")
    if type(include_guides) is not bool:
        raise LibraryError("include_guides must be a boolean.")
    if include_guides and source_id is not None:
        raise LibraryError("include_guides cannot be combined with a PDF source_id filter.")
    path = library_root(root)
    names = _enabled_guides() if include_guides else ()
    if include_guides and not names:
        raise LibraryError(f"Markdown guides are not enabled; the owner must set {GUIDES_ENV_VAR}.")
    records = _catalog(path)
    if source_id is not None:
        records = [r for r in records if r["id"] == source_id]
        if not records:
            raise LibraryError("source_id is not in the Esoteric Library catalog.")

    hits, guide_total, skipped_guides = _search_guides(path, names, terms, limit)
    total, skipped = 0, []
    remaining = MAX_PDF_SEARCH_BYTES
    for record in records:
        file = _text_path(path, record)
        reason = None
        try:
            info = _text_entry(file)
            if info.st_size > MAX_PDF_INDEX_BYTES:
                reason = "text index exceeds read limit"
            elif info.st_size + 1 > remaining:
                reason = "PDF search read budget exceeded"
            else:
                # Reserve the full bounded read (including the overflow sentinel) even for malformed files.
                remaining -= info.st_size + 1
                raw = _read_bytes(file, info.st_size, info=info)
                pages = json.loads(raw.decode("utf-8-sig")).get("pages")
                if not isinstance(pages, list) or len(pages) != record["pages"]:
                    reason = "page count differs from catalog"
        except FileNotFoundError:
            reason = "missing text index"
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError, RecursionError):
            reason = "unreadable text index"
        if reason is not None:
            skipped.append({"filename": record["filename"], "reason": reason})
            continue
        for number, text in enumerate(pages, 1):
            if isinstance(text, str) and (snippet := _match_snippet(text, terms)) is not None:
                total += 1
                if len(hits) < limit:
                    hits.append(
                        {
                            "source_id": record["id"],
                            "filename": record["filename"],
                            "pdf_page": number,
                            "extraction_status": record["status"],
                            "snippet": snippet,
                        }
                    )
    result = {
        "query": query,
        "matching_pages": total,
        "returned": len(hits),
        "results": hits,
        "skipped_sources": skipped,
        "image_only_sources": [r["filename"] for r in records if r["status"] == "image-only"],
        "caveats": list(CAVEATS),
    }
    if include_guides:
        result.update(matching_guide_sections=guide_total, skipped_guides=skipped_guides)
        result["caveats"].append(GUIDE_CAVEAT)
    return result
