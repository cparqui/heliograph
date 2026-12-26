"""CLI:  python3 -m sandbox up --repo PATH [--ref COMMIT] [--profile NAME]
        python3 -m sandbox down NAME"""
from __future__ import annotations

import argparse
import shlex
import sys

from .backend import SandboxError
from .config import DEFAULT_REF, ConfigError
from .lifecycle import down, up


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sandbox")
    sub = ap.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("up", help="start a sandbox and deploy a commit into it")
    u.add_argument("--repo", default=".")
    u.add_argument("--ref", default="HEAD", help="commit to deploy (default: HEAD)")
    u.add_argument("--profile")
    u.add_argument("--config-ref", default=DEFAULT_REF, help="where to read sandbox.yaml from")
    u.add_argument("--name")
    d = sub.add_parser("down", help="shut down and remove a sandbox")
    d.add_argument("name")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "down":
            if not down(a.name):
                print(f"sandbox: no sandbox named {a.name}", file=sys.stderr)
                return 1
            print(f"removed {a.name}")
            return 0
        sb = up(a.repo, commit=a.ref, profile=a.profile, config_ref=a.config_ref, name=a.name)
    except (ConfigError, SandboxError) as e:
        print(f"sandbox: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("sandbox: interrupted", file=sys.stderr)
        return 130
    i = sb.instance
    for host, _ in sb.profile.ports:
        print(f"open:    http://127.0.0.1:{host}")
    print(f"up: {i.name}\nssh:     {shlex.join(sb.backend.ssh_command(i))}\n"
          f"results: {i.results_dir}\nremove:  python3 -m sandbox down {i.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
