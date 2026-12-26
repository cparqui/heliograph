"""CLI:  python3 -m sandbox up --repo PATH [--ref COMMIT] [--profile NAME]
        python3 -m sandbox down NAME
        python3 -m sandbox up|down FEATURE-ID [--meta DIR]   # every repo and profile of a feature"""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

from .backend import SandboxError
from .config import DEFAULT_REF, ConfigError
from .lifecycle import down, up


def feature_targets(meta: str, fid: str) -> list[tuple[str, str, str, str]] | None:
    """(sandbox name, repo dir, profile, commit) of a feature; None if `fid` is not a feature."""
    path = Path(meta) / "features" / fid
    if not (path / "charter.yaml").is_file():
        return None
    from campaign import charter as fc  # late: plain sandboxes do not need the campaign code

    doc = fc.validate(path, Path(meta).resolve())
    state = path / "state.json"
    commits = (json.loads(state.read_text()).get("loop") or {}).get("commits", {}) if state.is_file() else {}
    return [(f"{fid}-{r}-{p}".lower(), str(Path(meta).resolve() / r), p, commits.get(r, f"feature/{fid}"))
            for r, spec in doc["repos"].items() for p in fc.profiles(spec)]


def show(sb) -> None:
    i = sb.instance
    for host, _ in sb.profile.ports:
        print(f"open:    http://127.0.0.1:{host}")
    print(f"up: {i.name}\nssh:     {shlex.join(sb.backend.ssh_command(i))}\nresults: {i.results_dir}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sandbox")
    sub = ap.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("up", help="start a sandbox and deploy a commit into it")
    u.add_argument("feature", nargs="?", help="deploy every repo and profile of this feature")
    u.add_argument("--meta", default=".")
    u.add_argument("--repo", default=".")
    u.add_argument("--ref", default="HEAD", help="commit to deploy (default: HEAD)")
    u.add_argument("--profile")
    u.add_argument("--config-ref", default=DEFAULT_REF, help="where to read sandbox.yaml from")
    u.add_argument("--name")
    d = sub.add_parser("down", help="shut down and remove a sandbox")
    d.add_argument("name", help="sandbox name, or feature id")
    d.add_argument("--meta", default=".")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "down":
            targets = feature_targets(a.meta, a.name)
            names = [t[0] for t in targets] if targets else [a.name]
            removed = [n for n in names if down(n)]
            if not removed:
                print(f"sandbox: no sandbox named {a.name}", file=sys.stderr)
                return 1
            for n in removed:
                print(f"removed {n}")
            return 0
        if a.feature:
            targets = feature_targets(a.meta, a.feature)
            if not targets:
                print(f"sandbox: no feature {a.feature} under {a.meta}/features", file=sys.stderr)
                return 1
            for name, repo, profile, commit in targets:
                show(up(repo, commit=commit, profile=profile, config_ref=a.config_ref, name=name))
            print(f"remove:  python3 -m sandbox down {a.feature}")
            return 0
        sb = up(a.repo, commit=a.ref, profile=a.profile, config_ref=a.config_ref, name=a.name)
    except (ConfigError, SandboxError, ValueError, RuntimeError) as e:
        print(f"sandbox: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("sandbox: interrupted", file=sys.stderr)
        return 130
    show(sb)
    print(f"remove:  python3 -m sandbox down {sb.instance.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
