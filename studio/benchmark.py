"""Command-line benchmark runner for versioned evaluation datasets."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine import execute_run, retrieve_documents
from .evaluation import DatasetError, load_dataset, run_benchmark, write_report


def _build_executor(engine: str, allow_paid: bool):
    mode = "live" if engine == "live" else "local"

    def execute(case, top_k):
        result = execute_run(
            case["prompt"],
            case["documents"],
            mode=mode,
            engine=engine,
            top_k=top_k,
            reference=case.get("reference", ""),
            allow_paid=allow_paid,
        )
        retrieved = retrieve_documents(case["prompt"], case["documents"], top_k)
        return result, retrieved, None

    return execute


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m studio.benchmark",
        description="Run a versioned evaluation dataset and write JSON/Markdown reports.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate", help="Validate a dataset without running it.")
    validate.add_argument("--dataset", required=True)

    run = commands.add_parser("run", help="Run a dataset and write reports.")
    run.add_argument("--dataset", required=True)
    run.add_argument("--engine", choices=["pydantic-ai", "ollama", "live"], default="pydantic-ai")
    run.add_argument("--out", default="benchmark-run")
    run.add_argument("--baseline")
    run.add_argument("--threshold", type=float, default=0.05)
    run.add_argument("--limit", type=int)
    run.add_argument(
        "--allow-paid",
        action="store_true",
        help="Allow live provider calls; requires server live mode and explicit consent.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        dataset = load_dataset(args.dataset)
    except DatasetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.command == "validate":
        print(f"ok: {dataset['name']} v{dataset['version']} with {len(dataset['cases'])} cases")
        return 0

    if args.engine == "live" and not args.allow_paid:
        print("error: live benchmarks require --allow-paid plus server live mode and explicit consent", file=sys.stderr)
        return 2
    if args.threshold < 0:
        print("error: --threshold must be non-negative", file=sys.stderr)
        return 2

    baseline = None
    if args.baseline:
        try:
            baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"error: could not read baseline: {exc}", file=sys.stderr)
            return 2

    try:
        report = run_benchmark(
            dataset,
            _build_executor(args.engine, args.allow_paid),
            baseline=baseline,
            threshold=args.threshold,
            limit=args.limit,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    json_path, markdown_path = write_report(report, args.out)
    print(f"wrote {json_path} and {markdown_path}")
    if report["comparison"] and report["comparison"]["regressions"]:
        print("regressions: " + ", ".join(item["metric"] for item in report["comparison"]["regressions"]))
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())