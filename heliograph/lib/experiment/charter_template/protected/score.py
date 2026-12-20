"""Scorer skeleton for series <SERIES>. No model is called.

    python score.py --split tune|holdout ROUND_DIR [--data PATH]

Driver interface (lib/experiment/driver.py):
  * invoked as `scorer.tune_cmd` / `scorer.holdout_cmd` from goals.yaml, with {round_dir} substituted;
  * reads the round's output (here ROUND_DIR/extractions.jsonl for tune, extractions_holdout.jsonl for holdout);
  * writes ROUND_DIR/metrics.json (tune) or metrics_holdout.json (holdout): a flat JSON object of metric name
    -> number. Every key in goals.yaml `thresholds` must be present. Keys starting `n_` are counts, not metrics;
  * tune only: may write score_detail_tune.jsonl (per-item detail). NEVER write per-item detail for holdout;
  * prints the metrics JSON; exits non-zero on bad input (a crashed scorer is a failed round, not a pass).
Nothing in this folder is edited by the workflow's agents; the driver hashes protected/ and halts on change.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA_SHA256: dict[str, str] = {}   # relative data file -> sha256, filled in by the researcher (record in CHARTER.md)


def verify(data: Path) -> None:
    for name, want in DATA_SHA256.items():
        got = hashlib.sha256((data / name).read_bytes()).hexdigest()
        if got != want:
            raise SystemExit(f"gold data changed: {name} {got} != {want}")


def score(gold: list[dict], answers: list[dict]) -> tuple[dict, list[dict]]:
    """Return (metrics, per-item detail). Must be total: empty answers score 0, never raise or divide by zero."""
    raise NotImplementedError("researcher: implement the metrics named in goals.yaml thresholds")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["tune", "holdout"], required=True)
    ap.add_argument("--data", type=Path, default=HERE / "data")
    ap.add_argument("round_dir", type=Path)
    args = ap.parse_args()
    verify(args.data)
    gold = [g for g in map(json.loads, (args.data / "gold.jsonl").read_text().splitlines()) if g["split"] == args.split]
    src = "extractions.jsonl" if args.split == "tune" else "extractions_holdout.jsonl"
    answers = [json.loads(l) for l in (args.round_dir / src).read_text().splitlines() if l.strip()]
    metrics, detail = score(gold, answers)
    (args.round_dir / ("metrics.json" if args.split == "tune" else "metrics_holdout.json")).write_text(json.dumps(metrics, indent=2))
    if args.split == "tune":
        (args.round_dir / "score_detail_tune.jsonl").write_text("".join(json.dumps(d) + "\n" for d in detail))
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
