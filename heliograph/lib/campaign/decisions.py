"""Decision log: machine-readable decisions.jsonl and human-readable log.md per campaign."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


def iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


class DecisionLog:
    def __init__(self, cdir: Path, now=time.time):
        self.dir, self.now = Path(cdir), now
        self.dir.mkdir(parents=True, exist_ok=True)

    def _append(self, entry: dict) -> None:
        with (self.dir / "decisions.jsonl").open("a") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")

    def decision(self, kind: str, summary: str, rationale: str = "", **data: Any) -> dict:
        """A choice the driver made: pull, approve, park, review, continuation..."""
        entry = {"at": iso(self.now()), "type": "decision", "kind": kind, "summary": summary,
                 "rationale": rationale, **data}
        self._append(entry)
        with (self.dir / "log.md").open("a") as f:
            f.write(f"## {entry['at']} {kind}: {summary}\n\n")
            if rationale:
                f.write(f"{rationale}\n\n")
            for k in ("candidates", "evidence", "would_change_if"):
                if data.get(k):
                    f.write(f"- {k}: {json.dumps(data[k], default=str)}\n")
            f.write("\n")
        return entry

    def event(self, name: str, data: dict) -> None:
        """Handler-level events (dispatch, wait, retry, park); jsonl only."""
        self._append({"at": iso(self.now()), "type": "event", "event": name, "data": data})

    def entries(self, since: float | None = None) -> list[dict]:
        p = self.dir / "decisions.jsonl"
        if not p.exists():
            return []
        out = [json.loads(line) for line in p.read_text().splitlines() if line.strip()]
        if since is not None:
            cut = iso(since)
            out = [e for e in out if e["at"] >= cut]
        return out
