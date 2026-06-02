#!/usr/bin/env python3
# hindsight_admin.py — thin CLI over the Hindsight server's bank-admin REST API.
#
# The Claude Code Hindsight MCP plugin (hindsight-memory v0.6.x) only exposes the
# `agent_knowledge_*` surface against a single auto-derived bank per cwd. The
# heliograph workflow needs to create per-identity banks, set their mission and
# disposition, and seed directives — operations the server supports via REST
# but the MCP layer does not surface. This script bridges that gap.
#
# Base URL:  resolved by the shared resolver in project.py — HINDSIGHT_API_URL
#            env, else ~/.hindsight/claude-code.json:hindsightApiUrl, else
#            http://localhost:17006 (single source of truth across heliograph).
# Auth:      HINDSIGHT_API_TOKEN env (sent as Authorization: Bearer ...) when set
#
# Subcommands:
#   create-bank <bank_id> [--name=...] [--reflect-mission=...] [--retain-mission=...]
#               [--observations-mission=...]
#   set-config <bank_id> [--reflect-mission=...] [--retain-mission=...]
#               [--observations-mission=...] [--skepticism=N] [--literalism=N]
#               [--empathy=N]
#   create-directive <bank_id> --name=... --content=... [--priority=N]
#               [--inactive] [--tag=foo --tag=bar]
#   list-directives <bank_id>
#   reflect <bank_id> --query=... [--budget=low|medium|high] [--max-tokens=N]
#   delete-bank <bank_id>     # destructive — used only for tests/cleanup
#   list-banks
#   ping                       # health check
#
# All subcommands print the server's JSON response to stdout on success and
# exit nonzero with the server's error body on stderr on failure.

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

# Shared URL resolver lives beside this script in lib/. Import it self-relatively
# so heliograph has exactly one Hindsight-URL default, not two that drift.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from project import hindsight_api_url  # noqa: E402


def _base_url() -> str:
    return hindsight_api_url()


def _request(method: str, path: str, body: dict | None = None, timeout: int = 15) -> dict:
    url = _base_url() + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    token = os.environ.get("HINDSIGHT_API_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            if not raw:
                return {"status": resp.status}
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        body_text = e.read().decode("utf-8", errors="replace")
        sys.stderr.write(f"HTTP {e.code} {method} {url}\n{body_text}\n")
        sys.exit(2)
    except urllib.error.URLError as e:
        sys.stderr.write(f"connection error: {method} {url}: {e}\n")
        sys.exit(3)


def _bank_path(bank_id: str, suffix: str = "") -> str:
    return f"/v1/default/banks/{urllib.parse.quote(bank_id, safe='')}{suffix}"


def cmd_ping(args):
    print(json.dumps(_request("GET", "/v1/default/banks"), indent=2))


def cmd_list_banks(args):
    print(json.dumps(_request("GET", "/v1/default/banks"), indent=2))


def cmd_create_bank(args):
    body: dict = {}
    if args.name:
        body["name"] = args.name
    if args.reflect_mission:
        body["reflect_mission"] = args.reflect_mission
    if args.retain_mission:
        body["retain_mission"] = args.retain_mission
    if args.observations_mission:
        body["observations_mission"] = args.observations_mission
    print(json.dumps(_request("PUT", _bank_path(args.bank_id), body), indent=2))


def cmd_set_config(args):
    updates: dict = {}
    if args.reflect_mission is not None:
        updates["reflect_mission"] = args.reflect_mission
    if args.retain_mission is not None:
        updates["retain_mission"] = args.retain_mission
    if args.observations_mission is not None:
        updates["observations_mission"] = args.observations_mission
    if args.skepticism is not None:
        updates["disposition_skepticism"] = args.skepticism
    if args.literalism is not None:
        updates["disposition_literalism"] = args.literalism
    if args.empathy is not None:
        updates["disposition_empathy"] = args.empathy
    if not updates:
        sys.stderr.write("set-config: no updates specified\n")
        sys.exit(2)
    print(json.dumps(_request("PATCH", _bank_path(args.bank_id, "/config"), {"updates": updates}), indent=2))


def cmd_create_directive(args):
    body = {
        "name": args.name,
        "content": args.content,
        "priority": args.priority,
        "is_active": not args.inactive,
        "tags": args.tag or [],
    }
    print(json.dumps(_request("POST", _bank_path(args.bank_id, "/directives"), body), indent=2))


def cmd_list_directives(args):
    print(json.dumps(_request("GET", _bank_path(args.bank_id, "/directives")), indent=2))


def cmd_reflect(args):
    body = {"query": args.query, "budget": args.budget, "max_tokens": args.max_tokens}
    print(json.dumps(_request("POST", _bank_path(args.bank_id, "/reflect"), body), indent=2))


def cmd_delete_bank(args):
    if not args.yes:
        sys.stderr.write("delete-bank refuses without --yes (destructive).\n")
        sys.exit(2)
    print(json.dumps(_request("DELETE", _bank_path(args.bank_id)), indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hindsight_admin.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("ping", help="health check (lists banks)").set_defaults(func=cmd_ping)
    sub.add_parser("list-banks").set_defaults(func=cmd_list_banks)

    cb = sub.add_parser("create-bank")
    cb.add_argument("bank_id")
    cb.add_argument("--name")
    cb.add_argument("--reflect-mission")
    cb.add_argument("--retain-mission")
    cb.add_argument("--observations-mission")
    cb.set_defaults(func=cmd_create_bank)

    sc = sub.add_parser("set-config")
    sc.add_argument("bank_id")
    sc.add_argument("--reflect-mission")
    sc.add_argument("--retain-mission")
    sc.add_argument("--observations-mission")
    sc.add_argument("--skepticism", type=int)
    sc.add_argument("--literalism", type=int)
    sc.add_argument("--empathy", type=int)
    sc.set_defaults(func=cmd_set_config)

    cd = sub.add_parser("create-directive")
    cd.add_argument("bank_id")
    cd.add_argument("--name", required=True)
    cd.add_argument("--content", required=True)
    cd.add_argument("--priority", type=int, default=0)
    cd.add_argument("--inactive", action="store_true")
    cd.add_argument("--tag", action="append")
    cd.set_defaults(func=cmd_create_directive)

    ld = sub.add_parser("list-directives")
    ld.add_argument("bank_id")
    ld.set_defaults(func=cmd_list_directives)

    rf = sub.add_parser("reflect")
    rf.add_argument("bank_id")
    rf.add_argument("--query", required=True)
    rf.add_argument("--budget", default="low", choices=["low", "medium", "high"])
    rf.add_argument("--max-tokens", type=int, default=4096)
    rf.set_defaults(func=cmd_reflect)

    db = sub.add_parser("delete-bank")
    db.add_argument("bank_id")
    db.add_argument("--yes", action="store_true", help="confirm destructive delete")
    db.set_defaults(func=cmd_delete_bank)

    return p


def main():
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
