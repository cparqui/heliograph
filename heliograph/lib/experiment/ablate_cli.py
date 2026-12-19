"""``python3 -m experiment ablate --lab-root PATH --series NAME`` (dispatched by the driver's __main__)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import ablation


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="experiment ablate", description="Ablation stage for a finished series")
    ap.add_argument("--lab-root", type=Path, required=True)
    ap.add_argument("--series", required=True)
    ap.add_argument("--only", nargs="*", help="round numbers to ablate (default: all with a delta)")
    ap.add_argument("--no-holdout", action="store_true", help="skip the once-only held-out run")
    ap.add_argument("--dry-run", action="store_true", help="print the variant plan; run and write nothing")
    a = ap.parse_args(argv)
    if a.dry_run:
        plan = ablation.run_ablation(a.lab_root, a.series, only=a.only, dry_run=True)
        print(ablation.render_plan(plan))
        return 0
    res = ablation.run_ablation(a.lab_root, a.series, do_holdout=not a.no_holdout, only=a.only)
    print(ablation.render_table(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
