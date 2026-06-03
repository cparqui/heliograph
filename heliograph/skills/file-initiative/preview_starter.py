#!/usr/bin/env python3
"""Read JSONL issues from stdin, print a one-line summary per issue to stdout."""

import json
import sys


def main() -> int:
    n = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        d = json.loads(line)
        n += 1
        kind = d.get("issue_type", "?")
        issue_id = d.get("id", "?")
        title = d.get("title", "")
        print(f"  {issue_id:<14} [{kind:<5}] {title}")
    print(f"-- {n} issues would be filed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
