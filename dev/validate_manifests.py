#!/usr/bin/env python3
"""Validate heliograph's marketplace.json and plugin.json.

Lightweight, dependency-free structural validation runnable in CI without the
`claude` CLI. Checks JSON well-formedness, required fields (per design D1 §2/§3),
source-path resolution, and a SemVer-shaped plugin version. The authoritative
check remains `claude plugin validate <path>`; this guards the manifests on every
push.
"""
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
errors: list[str] = []


def err(msg: str) -> None:
    errors.append(msg)


def load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        err(f"missing file: {path.relative_to(REPO)}")
    except json.JSONDecodeError as e:
        err(f"invalid JSON in {path.relative_to(REPO)}: {e}")
    return {}


# --- marketplace.json (repo root) ---
mkt_path = REPO / ".claude-plugin" / "marketplace.json"
mkt = load(mkt_path)
if mkt:
    for key in ("name", "owner", "plugins"):
        if key not in mkt:
            err(f"marketplace.json: missing required key '{key}'")
    if "$schema" not in mkt:
        err("marketplace.json: missing '$schema'")
    if not isinstance(mkt.get("plugins"), list) or not mkt.get("plugins"):
        err("marketplace.json: 'plugins' must be a non-empty array")
    for i, p in enumerate(mkt.get("plugins", [])):
        if "name" not in p:
            err(f"marketplace.json: plugins[{i}] missing 'name'")
        src = p.get("source")
        if not src:
            err(f"marketplace.json: plugins[{i}] missing 'source'")
            continue
        src_dir = (REPO / src).resolve()
        if not (src_dir / ".claude-plugin" / "plugin.json").is_file():
            err(f"marketplace.json: plugins[{i}] source '{src}' has no .claude-plugin/plugin.json")

# --- plugin.json (heliograph/.claude-plugin/) ---
plg_path = REPO / "heliograph" / ".claude-plugin" / "plugin.json"
plg = load(plg_path)
if plg:
    for key in ("name", "description", "version"):
        if key not in plg:
            err(f"plugin.json: missing required key '{key}'")
    ver = plg.get("version", "")
    if not re.fullmatch(r"\d+\.\d+\.\d+", ver):
        err(f"plugin.json: version '{ver}' is not SemVer MAJOR.MINOR.PATCH")

# --- cross-manifest: marketplace plugin name == plugin.json name ---
if mkt and plg:
    mkt_names = {p.get("name") for p in mkt.get("plugins", [])}
    if plg.get("name") not in mkt_names:
        err(f"plugin.json name '{plg.get('name')}' not listed in marketplace.json plugins {sorted(mkt_names)}")

if errors:
    print("MANIFEST VALIDATION FAILED:")
    for e in errors:
        print(f"  - {e}")
    sys.exit(1)
print("✓ marketplace.json and plugin.json valid")
