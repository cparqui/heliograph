from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from campaign.cli import meta_repo_path
from ops import set_dry_run

from .model import Project


def bind(meta) -> tuple[str, int]:
    """`bind: host:port` in .heliograph/dashboard.yaml; default 127.0.0.1:7340."""
    f = meta / ".heliograph" / "dashboard.yaml"
    host, port = "127.0.0.1", 7340
    if f.exists():
        import yaml
        try:
            value = str((yaml.safe_load(f.read_text()) or {}).get("bind") or "")
            if value:
                h, _, p = value.rpartition(":")
                host, port = h.strip("[]") or host, int(p)
        except Exception as e:  # noqa: BLE001 - a bad file falls back to the loopback default
            print(f"dashboard.yaml ignored: {e}", file=sys.stderr)
    return host, port


def main() -> None:
    ap = argparse.ArgumentParser(prog="dashboard")
    ap.add_argument("--project", help="project directory (default: the current project)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve").add_argument("--dry-run", action="store_true")
    sub.add_parser("snapshot").add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.project:
        os.environ["HELIOGRAPH_META_REPO"] = str(Path(a.project).resolve())
    meta = meta_repo_path()
    if a.cmd == "snapshot":
        s = Project(meta).snapshot()
        print(json.dumps(s, indent=2, default=str) if a.json else
              "\n".join(f"{k}: {len(v)}" for k, v in s.items()))
        return
    if a.dry_run:
        set_dry_run(True)
    import uvicorn
    from .app import create_app
    host, port = bind(meta)
    uvicorn.run(create_app(meta), host=host, port=port)


if __name__ == "__main__":
    main()
