"""Evaluation metrics, versioned datasets and benchmark reporting.

Deterministic metrics need no model call. Faithfulness and answer relevance are
left as ``not_run`` unless an explicit judge supplies scores; nothing is
inferred from a substring match and presented as semantic quality.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

METRICS = (
    "faithfulness",
    "answer_relevance",
    "context_precision",
    "context_recall",
    "citation_validity",
    "citation_coverage",
    "instruction_adherence",
    "structured_output_accuracy",
    "reference_overlap_proxy",
)

DETERMINISTIC_METRICS = (
    "context_precision",
    "context_recall",
    "citation_validity",
    "citation_coverage",
    "instruction_adherence",
    "structured_output_accuracy",
    "reference_overlap_proxy",
)

MODEL_GRADED_METRICS = ("faithfulness", "answer_relevance")


class DatasetError(ValueError):
    """A benchmark dataset is missing, malformed or version-incompatible."""


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _f1(prediction: str, reference: str) -> float:
    predicted = _tokens(prediction)
    expected = _tokens(reference)
    if not predicted or not expected:
        return 0.0
    common = set(predicted) & set(expected)
    if not common:
        return 0.0
    precision = len(common) / len(predicted)
    recall = len(common) / len(expected)
    return 2 * precision * recall / (precision + recall)


def _metric(score: float | None, *, status: str = "scored", detail: str = "") -> dict:
    return {"score": None if score is None else round(float(score), 6), "status": status, "detail": detail}


def _not_run(detail: str) -> dict:
    return _metric(None, status="not_run", detail=detail)


def _not_applicable(detail: str) -> dict:
    return _metric(None, status="not_applicable", detail=detail)


def _as_citations(payload: Mapping[str, Any] | None) -> list[Any]:
    if not isinstance(payload, dict):
        return []
    citations = payload.get("citations")
    return citations if isinstance(citations, list) else []


def _documents_by_id(documents: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    return {str(doc["id"]): doc for doc in documents if isinstance(doc, Mapping) and "id" in doc}


def evaluate_case(
    case: Mapping[str, Any],
    *,
    payload: Mapping[str, Any] | None,
    retrieved: Sequence[Mapping[str, Any]],
    judge: Mapping[str, float] | None = None,
) -> dict:
    """Score one case and return its metrics with explicit statuses."""
    documents = _documents_by_id(retrieved)
    citations = _as_citations(payload)
    answer = payload.get("answer") if isinstance(payload, dict) else None
    answer_text = answer if isinstance(answer, str) else ""

    required = {str(item) for item in case.get("required_citation_ids", []) if isinstance(item, str)}
    provided_ids = {citation.get("id") for citation in citations if isinstance(citation, dict)}

    valid = 0
    for citation in citations:
        if not isinstance(citation, dict):
            continue
        document = documents.get(str(citation.get("id")))
        if document is None:
            continue
        if citation.get("title") == document.get("title") and citation.get("content") == document.get("content"):
            valid += 1

    if citations:
        citation_validity = valid / len(citations)
        citation_detail = f"{valid} of {len(citations)} supplied citations match a retrieved document exactly."
    elif required:
        citation_validity = 0.0
        citation_detail = "No citations were supplied, but the case requires citations."
    else:
        citation_validity = 1.0
        citation_detail = "No citations were supplied or required."

    if required:
        coverage = len(required & provided_ids) / len(required)
        coverage_detail = f"{len(required & provided_ids)} of {len(required)} required citations are present."
    else:
        coverage = None
        coverage_detail = "No required citations were specified for this case."

    structured_ok = (
        isinstance(payload, dict)
        and isinstance(answer_text, str)
        and bool(answer_text.strip())
        and isinstance(payload.get("citations"), list)
        and isinstance(payload.get("confidence"), (int, float))
        and not isinstance(payload.get("confidence"), bool)
    )
    required_fields = case.get("required_fields") or ["answer", "citations", "confidence"]
    missing = [field for field in required_fields if field not in payload] if isinstance(payload, dict) else required_fields
    structured_ok = structured_ok and not missing
    structured_detail = (
        "Required fields are present and well typed."
        if structured_ok
        else f"Missing or invalid fields: {', '.join(missing) if missing else 'payload is not a structured object'}."
    )

    retrieved_ids = [str(doc["id"]) for doc in retrieved if isinstance(doc, Mapping) and "id" in doc]
    relevant = {str(item) for item in case.get("relevant_ids", []) if isinstance(item, str)}
    if retrieved_ids:
        precision = len(relevant & set(retrieved_ids)) / len(retrieved_ids)
        precision_detail = f"{len(relevant & set(retrieved_ids))} of {len(retrieved_ids)} retrieved documents are relevant."
    else:
        precision = 0.0
        precision_detail = "No documents were retrieved."

    if relevant:
        recall = len(relevant & set(retrieved_ids)) / len(relevant)
        recall_detail = f"{len(relevant & set(retrieved_ids))} of {len(relevant)} relevant documents were retrieved."
    else:
        recall = 1.0
        recall_detail = "The case specifies no relevant documents."

    must_include = [str(item) for item in case.get("must_include", []) if isinstance(item, str)]
    must_not_include = [str(item) for item in case.get("must_not_include", []) if isinstance(item, str)]
    lowered = answer_text.lower()
    missing_phrases = [phrase for phrase in must_include if phrase.lower() not in lowered]
    forbidden = [phrase for phrase in must_not_include if phrase.lower() in lowered]
    if not must_include and not must_not_include:
        adherence = 1.0
        adherence_detail = "No instruction constraints were specified."
    elif not missing_phrases and not forbidden:
        adherence = 1.0
        adherence_detail = "All required phrases are present and no forbidden phrases appear."
    else:
        adherence = 0.0
        parts = []
        if missing_phrases:
            parts.append(f"missing {', '.join(missing_phrases)}")
        if forbidden:
            parts.append(f"forbidden {', '.join(forbidden)}")
        adherence_detail = "Instruction constraints failed: " + "; ".join(parts) + "."

    reference = case.get("reference")
    if isinstance(reference, str) and reference.strip() and answer_text.strip():
        overlap = _f1(answer_text, reference)
        overlap_detail = "Token F1 against the reference; a proxy, not semantic correctness."
    else:
        overlap = None
        overlap_detail = "No reference answer or no model answer to compare."

    judged = dict(judge or {})

    def judged_metric(name: str) -> dict:
        if name not in judged or judged[name] is None:
            return _not_run(f"Not run: no explicit judge supplied for {name.replace('_', ' ')}.")
        if not isinstance(judged[name], (int, float)) or isinstance(judged[name], bool):
            return _not_run(f"Judge supplied a non-numeric {name}; not scored.")
        return _metric(judged[name], detail=f"Model-judged {name.replace('_', ' ')}.")

    faithfulness = judged_metric("faithfulness")
    relevance = judged_metric("answer_relevance")

    metrics = {
        "faithfulness": faithfulness,
        "answer_relevance": relevance,
        "context_precision": _metric(precision, detail=precision_detail),
        "context_recall": _metric(recall, detail=recall_detail),
        "citation_validity": _metric(citation_validity, detail=citation_detail),
        "citation_coverage": _metric(coverage, detail=coverage_detail)
        if coverage is not None
        else _not_applicable(coverage_detail),
        "instruction_adherence": _metric(adherence, detail=adherence_detail),
        "structured_output_accuracy": _metric(1.0 if structured_ok else 0.0, detail=structured_detail),
        "reference_overlap_proxy": _metric(overlap, detail=overlap_detail)
        if overlap is not None
        else _not_run(overlap_detail),
    }
    return {"case_id": case.get("id"), "status": "ok" if isinstance(payload, dict) else "error", "metrics": metrics}


def aggregate(results: Sequence[Mapping[str, Any]]) -> dict:
    """Mean scored metric per name, with explicit not_run/not_applicable counts."""
    summary: dict[str, dict] = {}
    for metric in METRICS:
        scores = []
        not_run = 0
        not_applicable = 0
        for result in results:
            entry = (result.get("metrics") or {}).get(metric)
            if not entry:
                continue
            if entry.get("score") is None:
                if entry.get("status") == "not_applicable":
                    not_applicable += 1
                else:
                    not_run += 1
            else:
                scores.append(float(entry["score"]))
        summary[metric] = {
            "mean": round(sum(scores) / len(scores), 6) if scores else None,
            "scored": len(scores),
            "not_run": not_run,
            "not_applicable": not_applicable,
        }
    return summary


def compare_baseline(current: Mapping[str, Any], baseline: Mapping[str, Any], threshold: float) -> dict:
    """Compare aggregate means and list metrics that degraded beyond threshold."""
    raw = baseline.get("aggregate") or {}
    if isinstance(raw, dict) and "means" in raw:
        previous = raw["means"]
    else:
        previous = {
            key: (value.get("mean") if isinstance(value, dict) else value)
            for key, value in raw.items()
        }
    comparisons = []
    regressions = []
    for metric, entry in current.items():
        if metric not in previous or entry["mean"] is None or previous[metric] is None:
            continue
        delta = round(entry["mean"] - float(previous[metric]), 6)
        comparisons.append({"metric": metric, "baseline": float(previous[metric]), "current": entry["mean"], "delta": delta})
        if delta < -threshold:
            regressions.append({"metric": metric, "delta": delta})
    return {"comparisons": comparisons, "regressions": regressions}


def load_dataset(path: str | Path) -> dict:
    dataset_path = Path(path)
    try:
        data = json.loads(dataset_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DatasetError(f"Could not read dataset {dataset_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise DatasetError("Dataset must be a JSON object.")
    if data.get("version") != 1:
        raise DatasetError("Unsupported dataset version; only version 1 is accepted.")
    if not isinstance(data.get("name"), str) or not data["name"].strip():
        raise DatasetError("Dataset requires a non-empty name.")
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise DatasetError("Dataset requires at least one case.")
    seen = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"].strip():
            raise DatasetError(f"Case {index} requires a non-empty string id.")
        if case["id"] in seen:
            raise DatasetError(f"Duplicate case id: {case['id']}.")
        seen.add(case["id"])
        if not isinstance(case.get("prompt"), str) or not case["prompt"].strip():
            raise DatasetError(f"Case {case['id']} requires a non-empty prompt.")
        if not isinstance(case.get("documents"), list) or not case["documents"]:
            raise DatasetError(f"Case {case['id']} requires at least one document.")
        for document in case["documents"]:
            if not isinstance(document, dict) or not all(
                isinstance(document.get(key), str) and document[key].strip()
                for key in ("id", "title", "content")
            ):
                raise DatasetError(f"Case {case['id']} has a document with non-string id, title or content.")
    return data


def run_benchmark(
    dataset: Mapping[str, Any],
    execute: Callable[[Mapping[str, Any], int], tuple[Mapping[str, Any] | None, list[Mapping[str, Any]], float | None]],
    *,
    baseline: Mapping[str, Any] | None = None,
    threshold: float = 0.05,
    limit: int | None = None,
    judge: Callable[[Mapping[str, Any], str], Mapping[str, float]] | None = None,
) -> dict:
    """Execute cases, score them, and optionally compare with a baseline."""
    if not callable(execute):
        raise TypeError("execute must be callable.")
    if threshold < 0:
        raise ValueError("threshold must be non-negative.")
    cases = list(dataset["cases"])
    if limit is not None:
        if not 1 <= limit <= len(cases):
            raise ValueError("limit must be between 1 and the number of cases.")
        cases = cases[:limit]

    results = []
    costs = []
    for case in cases:
        top_k = int(case.get("top_k", 3))
        if not 1 <= top_k <= 10:
            raise ValueError(f"Case {case['id']} top_k must be between 1 and 10.")
        try:
            result, retrieved, cost = execute(case, top_k)
        except Exception as exc:  # Executor failures are data, not crashes.
            results.append({
                "case_id": case["id"],
                "status": "error",
                "error": str(exc),
                "metrics": {metric: _not_run("Executor raised an exception.") for metric in METRICS},
            })
            continue
        payload = (result or {}).get("output")
        judged = None
        if judge is not None and isinstance(payload, dict):
            try:
                judged = judge(case, payload.get("answer", ""))
            except Exception:
                judged = None
        scored = evaluate_case(case, payload=payload, retrieved=retrieved, judge=judged)
        results.append(scored)
        if isinstance(cost, (int, float)) and cost >= 0:
            costs.append(float(cost))

    summary = aggregate(results)
    comparison = compare_baseline(summary, baseline, threshold) if baseline else None
    complete = sum(
        1
        for result in results
        if (result.get("metrics") or {}).get("structured_output_accuracy", {}).get("score") == 1
        and (result.get("metrics") or {}).get("citation_validity", {}).get("score") == 1
    )
    return {
        "dataset": {"name": dataset["name"], "version": dataset["version"], "cases": len(cases)},
        "results": results,
        "aggregate": summary,
        "comparison": comparison,
        "totals": {
            "cases": len(cases),
            "complete_cases": complete,
            "errors": sum(1 for result in results if result.get("status") == "error"),
            "cost_usd": round(sum(costs), 6) if costs else None,
            "cost_per_complete_case_usd": round(sum(costs) / complete, 6) if costs and complete else None,
        },
        "limitations": [
            "Faithfulness and answer relevance require an explicit judge; they are not_run otherwise.",
            "reference_overlap_proxy is token F1, a proxy for overlap, not semantic correctness.",
            "Cost totals require the executor to supply a cost; no price is inferred.",
            "Benchmark results describe this dataset, model, prompt set and run date; they are not general quality claims.",
        ],
    }


def write_report(report: Mapping[str, Any], directory: str | Path) -> tuple[Path, Path]:
    """Write the JSON report and a human-readable Markdown summary."""
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    json_path = target / "benchmark-report.json"
    markdown_path = target / "benchmark-report.md"
    json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    lines = [
        f"# Benchmark: {report['dataset']['name']}",
        "",
        f"Cases: {report['dataset']['cases']}; complete: {report['totals']['complete_cases']}; "
        f"errors: {report['totals']['errors']}.",
        "",
        "| Metric | Mean | Scored | Not run | N/A |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for metric, entry in report["aggregate"].items():
        mean = "n/a" if entry["mean"] is None else f"{entry['mean']:.3f}"
        lines.append(
            f"| {metric} | {mean} | {entry['scored']} | {entry['not_run']} | {entry['not_applicable']} |"
        )
    if report.get("comparison"):
        lines.extend(["", "## Baseline comparison", "", "| Metric | Baseline | Current | Delta |", "| --- | ---: | ---: | ---: |"])
        for item in report["comparison"]["comparisons"]:
            lines.append(
                f"| {item['metric']} | {item['baseline']:.3f} | {item['current']:.3f} | {item['delta']:+.3f} |"
            )
        if report["comparison"]["regressions"]:
            lines.extend(["", "Regressions beyond threshold: " + ", ".join(
                f"{item['metric']} ({item['delta']:+.3f})" for item in report["comparison"]["regressions"]
            ) + "."])
        else:
            lines.extend(["", "No regressions beyond the configured threshold."])
    lines.extend(["", "## Limitations", ""])
    lines.extend(f"- {item}" for item in report["limitations"])
    markdown_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, markdown_path