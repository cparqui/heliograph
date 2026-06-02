#!/usr/bin/env python3
"""Rewrite issue ID prefixes in a br/bd JSONL issues file.

Reads stdin (one JSON object per line), writes stdout with all IDs and
references rewritten from <from-prefix>-XXX to <to-prefix>-XXX. Also:

- Adds a `legacy-id:<original-id>` label to each issue
- Rewrites id, parent_id, blocked_by[], blocks[], dependencies[]
- Leaves all other fields untouched

Usage:
  rewrite_prefix.py --from=mirmir --to=pl < issues.jsonl > rewritten.jsonl
"""

import argparse
import json
import re
import sys
from typing import Any


def make_translator(from_prefix: str, to_prefix: str):
    pattern = re.compile(r"^" + re.escape(from_prefix) + r"-([0-9a-z.]+)$")

    def translate(value: Any) -> Any:
        if isinstance(value, str):
            m = pattern.match(value)
            if m:
                return f"{to_prefix}-{m.group(1)}"
        return value

    return translate


def rewrite_issue(issue: dict, translate) -> dict:
    original_id = issue.get("id")
    if original_id and (new_id := translate(original_id)) != original_id:
        issue["id"] = new_id
        labels = issue.setdefault("labels", [])
        if isinstance(labels, list):
            legacy_label = f"legacy-id:{original_id}"
            if legacy_label not in labels:
                labels.append(legacy_label)

    if "parent_id" in issue:
        issue["parent_id"] = translate(issue["parent_id"])
    if "parent" in issue:
        issue["parent"] = translate(issue["parent"])

    for ref_field in ("blocked_by", "blocks", "dependencies", "deps"):
        if ref_field in issue and isinstance(issue[ref_field], list):
            issue[ref_field] = [translate(x) for x in issue[ref_field]]

    return issue


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--from", dest="from_prefix", required=True)
    p.add_argument("--to", dest="to_prefix", required=True)
    args = p.parse_args()

    if args.from_prefix == args.to_prefix:
        sys.stderr.write("rewrite_prefix.py: --from and --to are the same, nothing to do\n")
        return 0

    translate = make_translator(args.from_prefix, args.to_prefix)

    count = 0
    rewritten = 0
    for line in sys.stdin:
        line = line.rstrip("\n")
        if not line.strip():
            continue
        count += 1
        try:
            issue = json.loads(line)
        except json.JSONDecodeError as e:
            sys.stderr.write(f"rewrite_prefix.py: bad JSON on line {count}: {e}\n")
            return 2
        new_issue = rewrite_issue(issue, translate)
        if new_issue["id"] != issue.get("id"):
            rewritten += 1
        sys.stdout.write(json.dumps(new_issue, ensure_ascii=False) + "\n")

    sys.stderr.write(f"rewrite_prefix.py: read {count} issues, rewrote {rewritten} ids\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
