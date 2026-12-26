# Evaluation and benchmarking

Studio can run a versioned dataset of cases against a configured engine, score each case with
explicit metrics, and compare the result with a stored baseline. Deterministic metrics need no
model call. Model-graded metrics stay `not_run` unless a judge supplies scores; nothing is inferred
from a substring match and presented as semantic correctness.

## Metrics

| Metric | Grading | What it measures | Limit |
| --- | --- | --- | --- |
| `structured_output_accuracy` | Deterministic | Required fields present and typed (answer, citations, confidence by default) | Schema validity, not answer truth |
| `citation_validity` | Deterministic | Supplied citations whose id, title and content exactly match a retrieved document | Does not judge whether the claim is supported |
| `citation_coverage` | Deterministic | Required citation ids present in the answer | Only checks the ids the dataset names |
| `context_precision` | Deterministic | Relevant retrieved documents among all retrieved documents | Retrieval quality, not answer quality |
| `context_recall` | Deterministic | Relevant retrieved documents among all documents the dataset marks relevant | Depends on dataset labels |
| `instruction_adherence` | Deterministic | Required phrases present and forbidden phrases absent | Phrase checks, not full instruction following |
| `reference_overlap_proxy` | Deterministic | Token F1 against the reference answer | A proxy for overlap, not semantic correctness |
| `faithfulness` | Model-judged or `not_run` | Whether claims are supported by the supplied evidence | Requires an explicit judge; no default judge |
| `answer_relevance` | Model-judged or `not_run` | Whether the response addresses the question | Requires an explicit judge; no default judge |

`not_run` and `not_applicable` are reported separately and are never treated as zero. A metric with
no judge is not a failure of the model.

The Python API accepts a judge callable:

```python
def judge(case, answer):
    return {"faithfulness": 0.0, "answer_relevance": 0.0}  # replace with a real, authorized judge
```

No CLI judge is wired in this release, so CLI runs show those two metrics as `not_run` unless a
future command supplies one.

## Dataset format (version 1)

JSON, one object per dataset:

```json
{
  "name": "financial-research-mini",
  "version": 1,
  "description": "Synthetic smoke benchmark.",
  "cases": [
    {
      "id": "case-1",
      "prompt": "What contributed to the crisis?",
      "documents": [{"id": "d1", "title": "...", "content": "..."}],
      "reference": "Expected answer.",
      "relevant_ids": ["d1"],
      "required_citation_ids": ["d1"],
      "must_include": ["subprime"],
      "must_not_include": [],
      "top_k": 3
    }
  ]
}
```

- `id` must be unique and non-empty; `prompt` and at least one document with string id/title/content
  are required.
- `relevant_ids` drives context precision/recall; `required_citation_ids` drives coverage.
- `must_include` / `must_not_include` drive instruction adherence.
- `top_k` defaults to 3 and must be 1–10.
- The included `bench/datasets/financial-research-mini.json` is synthetic and is a smoke benchmark,
  not a finance-advice or general-quality suite.

## CLI

```console
python -m studio.benchmark validate --dataset bench/datasets/financial-research-mini.json
python -m studio.benchmark run --dataset bench/datasets/financial-research-mini.json --engine pydantic-ai --out benchmark-run
```

- `--engine` is `pydantic-ai` (simulation), `ollama` (local, needs `STUDIO_OLLAMA_*`) or `live`
  (needs `STUDIO_ENABLE_LIVE=true` and `--allow-paid`).
- `--out` receives `benchmark-report.json` and `benchmark-report.md`.
- `--baseline PATH` compares aggregate means; `--threshold` (default 0.05) sets the regression limit.
- `--limit N` runs the first N cases.
- Exit codes: `0` completed (regressions reported but not necessarily failed), `3` regressions beyond
  threshold, `2` invalid dataset, arguments, baseline or configuration.

Reports include per-case metrics, aggregate means with scored/not-run/not-applicable counts, the
baseline comparison when supplied, totals (including cost when an executor supplies one), and
limitations. The bundled CLI does not supply cost data, so cost totals are `null` and no price is
inferred.

## Regression baselines

A baseline is a previous report or a small object such as:

```json
{"aggregate": {"context_recall": {"mean": 1.0}}}
```

Compare a new run with it to detect mean degradation beyond the threshold. A regression exits `3`.
Baselines describe the same dataset version and engine configuration; mixing them without noting a
change is a comparison error, not evidence of improvement.

## Current limits

- The bundled dataset is synthetic and tiny; it exercises the harness, not model quality.
- Only deterministic metrics are available through the CLI.
- Cost efficiency is reported only when cost data exists; no price list is bundled.
- Results are specific to the dataset, model, prompt set, retrieval configuration and run date; they
  are not general claims or benchmarks for other models.
  
