"""Evaluation metrics and benchmark harness tests (synthetic data only)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from studio.evaluation import (
    DatasetError,
    aggregate,
    compare_baseline,
    evaluate_case,
    load_dataset,
    run_benchmark,
    write_report,
)

DOCUMENTS = [
    {"id": "d1", "title": "Subprime lending", "content": "Subprime mortgages were central to the housing boom."},
    {"id": "d2", "title": "Securitization", "content": "Securitization spread housing risk to investors."},
]

CASE = {
    "id": "case-1",
    "prompt": "What contributed to the crisis?",
    "documents": DOCUMENTS,
    "reference": "Subprime lending and securitization contributed to the crisis.",
    "relevant_ids": ["d1", "d2"],
    "required_citation_ids": ["d1"],
    "must_include": ["subprime"],
    "must_not_include": [],
}


def _payload(answer="Subprime lending contributed.", citations=None, confidence=0.9):
    return {
        "answer": answer,
        "citations": citations
        if citations is not None
        else [{"id": "d1", "title": "Subprime lending", "content": DOCUMENTS[0]["content"]}],
        "confidence": confidence,
    }


def _dataset(cases=None):
    return {"name": "test", "version": 1, "cases": cases or [CASE]}


def _write_dataset(path: Path, cases=None):
    path.write_text(json.dumps(_dataset(cases)), encoding="utf-8")
    return path


def test_citation_validity_requires_exact_provenance():
    scored = evaluate_case(
        CASE,
        payload=_payload(),
        retrieved=DOCUMENTS,
    )
    assert scored["metrics"]["citation_validity"]["score"] == 1.0
    assert scored["metrics"]["citation_coverage"]["score"] == 1.0

    altered = _payload(citations=[{"id": "d1", "title": "Subprime lending", "content": "altered"}])
    changed = evaluate_case(CASE, payload=altered, retrieved=DOCUMENTS)
    assert changed["metrics"]["citation_validity"]["score"] == 0.0
    assert changed["metrics"]["citation_coverage"]["score"] == 1.0


def test_context_precision_and_recall():
    scored = evaluate_case(CASE, payload=_payload(), retrieved=DOCUMENTS)
    assert scored["metrics"]["context_precision"]["score"] == 1.0
    assert scored["metrics"]["context_recall"]["score"] == 1.0

    partial = evaluate_case(CASE, payload=_payload(), retrieved=DOCUMENTS[:1])
    assert partial["metrics"]["context_precision"]["score"] == 1.0
    assert partial["metrics"]["context_recall"]["score"] == 0.5


def test_structured_output_and_instruction_adherence():
    ok = evaluate_case(CASE, payload=_payload(), retrieved=DOCUMENTS)
    assert ok["metrics"]["structured_output_accuracy"]["score"] == 1.0
    assert ok["metrics"]["instruction_adherence"]["score"] == 1.0

    missing = _payload(confidence=None)
    bad = evaluate_case(CASE, payload=missing, retrieved=DOCUMENTS)
    assert bad["metrics"]["structured_output_accuracy"]["score"] == 0.0

    off_topic = evaluate_case(
        CASE,
        payload=_payload(answer="Nothing contributed.", citations=[]),
        retrieved=DOCUMENTS,
    )
    assert off_topic["metrics"]["instruction_adherence"]["score"] == 0.0


def test_unjudged_metrics_are_not_run_not_inferred():
    scored = evaluate_case(CASE, payload=_payload(), retrieved=DOCUMENTS)
    assert scored["metrics"]["faithfulness"]["status"] == "not_run"
    assert scored["metrics"]["answer_relevance"]["status"] == "not_run"
    assert scored["metrics"]["faithfulness"]["score"] is None

    summary = aggregate([scored])
    assert summary["faithfulness"]["not_run"] == 1
    assert summary["faithfulness"]["mean"] is None
    assert summary["citation_validity"]["scored"] == 1


def test_judge_scores_are_used_when_supplied():
    scored = evaluate_case(
        CASE,
        payload=_payload(),
        retrieved=DOCUMENTS,
        judge={"faithfulness": 0.8, "answer_relevance": 0.7},
    )
    assert scored["metrics"]["faithfulness"]["score"] == 0.8
    assert scored["metrics"]["answer_relevance"]["score"] == 0.7


def test_runner_reports_totals_and_not_run_counts():
    def execute(case, top_k):
        return {"output": _payload(), "status": "passed"}, DOCUMENTS, None

    report = run_benchmark(_dataset(), execute)
    assert report["dataset"]["cases"] == 1
    assert report["totals"]["complete_cases"] == 1
    assert report["totals"]["errors"] == 0
    assert report["aggregate"]["faithfulness"]["not_run"] == 1
    assert report["aggregate"]["context_recall"]["mean"] == 1.0


def test_executor_exception_is_recorded_not_raised():
    calls = {"n": 0}

    def execute(case, top_k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return {"output": _payload(), "status": "passed"}, DOCUMENTS, None

    report = run_benchmark(_dataset([CASE, {**CASE, "id": "case-2"}]), execute)
    assert report["totals"]["errors"] == 1
    assert report["results"][0]["status"] == "error"
    assert report["results"][0]["metrics"]["faithfulness"]["status"] == "not_run"


def test_baseline_regression_is_detected():
    def execute(case, top_k):
        return {"output": _payload(), "status": "passed"}, [], None

    report = run_benchmark(_dataset(), execute)
    baseline = {"aggregate": {"context_recall": {"mean": 1.0}}}
    comparison = compare_baseline(report["aggregate"], baseline, threshold=0.05)
    assert comparison["regressions"] == [{"metric": "context_recall", "delta": -1.0}]


def test_dataset_validation_rejects_malformed_input(tmp_path):
    with pytest.raises(DatasetError):
        load_dataset(_write_dataset(tmp_path / "bad.json", [{**CASE, "id": ""}]))
    with pytest.raises(DatasetError):
        load_dataset(_bad_version(tmp_path))
    with pytest.raises(DatasetError):
        load_dataset(_write_dataset(tmp_path / "duplicate.json", [CASE, CASE]))


def _bad_version(tmp_path):
    path = tmp_path / "version.json"
    path.write_text(json.dumps({"name": "x", "version": 2, "cases": [CASE]}), encoding="utf-8")
    return path


def test_cli_validate_and_run_write_reports(tmp_path):
    dataset = _write_dataset(tmp_path / "mini.json")
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["STUDIO_DB_PATH"] = str(tmp_path / "bench.db")
    env["STUDIO_ENABLE_LIVE"] = "false"

    validated = subprocess.run(
        [sys.executable, "-m", "studio.benchmark", "validate", "--dataset", str(dataset)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert validated.returncode == 0, validated.stderr
    assert "1 cases" in validated.stdout

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "studio.benchmark",
            "run",
            "--dataset",
            str(dataset),
            "--engine",
            "pydantic-ai",
            "--out",
            str(tmp_path / "out"),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads((tmp_path / "out" / "benchmark-report.json").read_text(encoding="utf-8"))
    assert report["dataset"]["cases"] == 1
    assert set(report["aggregate"]) >= {"faithfulness", "citation_validity", "context_recall"}
    assert (tmp_path / "out" / "benchmark-report.md").is_file()


def test_write_report_creates_json_and_markdown(tmp_path):
    report = run_benchmark(_dataset(), lambda case, top_k: ({"output": _payload(), "status": "passed"}, DOCUMENTS, None))
    json_path, markdown_path = write_report(report, tmp_path / "reports")
    assert json_path.is_file() and markdown_path.is_file()
    assert "Benchmark: test" in markdown_path.read_text(encoding="utf-8")