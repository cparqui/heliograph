#!/usr/bin/env bash
# switch_identity.sh — rewrite .claude/settings.local.json's identity binding.
#
# Writes BOTH env.HELIOGRAPH_AGENT_NAME (canonical, heliograph-owned) and the
# derived env.HINDSIGHT_AGENT_NAME (= same value, consumed by Hindsight to scope
# the bank) in one atomic rewrite, so the two can never drift (D3 §2 / §6).
#
# Usage:
#   switch_identity.sh <name>         Switch to <name> (must hold pm role).
#   switch_identity.sh --list         List eligible (pm-holding) identities.
#   switch_identity.sh --help         Show this help.
#
# Exit codes:
#   0  success
#   1  validation failure (missing identity, missing role, etc.)
#   2  IO / settings file problem
#   3  no-op (already the active identity)
#
# After running, the user MUST restart their Claude Code session for the new
# identity binding to take effect — Claude Code reads settings at session start.

set -euo pipefail

# Shared helpers (project_slug / project_root / hindsight_api_url). Co-located
# skill script reaches the plugin-root lib/ self-relatively (D3 §3.2).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../lib/project.sh
source "$SCRIPT_DIR/../../lib/project.sh"

# project_root is worktree-resolving: run from a worktree it still edits the
# MAIN repo's settings.local.json, unlike `git rev-parse --show-toplevel`. D3 §6.
META_REPO="$(project_root)" \
  || { echo "switch_identity: not inside a git repo" >&2; exit 2; }

SETTINGS="$META_REPO/.claude/settings.local.json"
AGENTS_DIR="$META_REPO/.claude/agents"

die() { echo "switch_identity: ERROR: $*" >&2; exit 1; }
ioerr() { echo "switch_identity: ERROR: $*" >&2; exit 2; }
info() { echo "switch_identity: $*"; }

usage() {
  sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
}

cmd_list() {
  [[ -d "$AGENTS_DIR" ]] || die "no agents dir at $AGENTS_DIR"
  echo "Identities holding the pm role:"
  local found=0
  for d in "$AGENTS_DIR"/*/; do
    [[ -d "$d" ]] || continue
    local name="$(basename "$d")"
    local roles_yaml="$d/roles.yaml"
    [[ -f "$roles_yaml" ]] || continue
    if python3 -c "
import yaml, sys
with open('$roles_yaml') as f:
    d = yaml.safe_load(f) or {}
for r in d.get('roles', []) or []:
    if r.get('name') == 'pm':
        sys.exit(0)
sys.exit(1)
" 2>/dev/null; then
      echo "  - $name"
      found=$((found+1))
    fi
  done
  [[ $found -gt 0 ]] || echo "  (none — birth + onboard a pm identity first)"
}

cmd_switch() {
  local target="$1"
  [[ -n "$target" ]] || die "no name given (usage: switch_identity.sh <name>)"

  # Validation: identity exists.
  local identity_md="$AGENTS_DIR/$target/identity.md"
  local roles_yaml="$AGENTS_DIR/$target/roles.yaml"
  [[ -f "$identity_md" ]] \
    || die "identity '$target' not found — run /birth $target first"
  [[ -f "$roles_yaml" ]] \
    || die "identity '$target' has no roles.yaml — corrupted state"

  # Validation: holds pm role.
  python3 -c "
import yaml, sys
with open('$roles_yaml') as f:
    d = yaml.safe_load(f) or {}
for r in d.get('roles', []) or []:
    if r.get('name') == 'pm':
        sys.exit(0)
sys.exit(1)
" 2>/dev/null \
    || die "identity '$target' does not hold the pm role — run /onboard $target pm first"

  # Validation: bank exists. Slug via the shared helper so it matches what
  # Hindsight binds to (worktree-resolving), making the warning accurate. D3 §1.
  local project_name="$(project_slug "$META_REPO")"
  local bank_id="${target}::${project_name}"
  if command -v curl >/dev/null 2>&1; then
    local api_url="$(hindsight_api_url)"
    local bank_check
    bank_check="$(curl -s "${api_url}/v1/default/banks" 2>/dev/null || true)"
    if [[ -n "$bank_check" ]] \
       && ! echo "$bank_check" | python3 -c "
import json, sys
try:
    d = json.load(sys.stdin)
    target = '$bank_id'
    for b in d.get('banks', []) or []:
        if b.get('bank_id') == target:
            sys.exit(0)
    sys.exit(1)
except Exception:
    sys.exit(1)
" 2>/dev/null; then
      echo "switch_identity: WARN: bank '$bank_id' not found on Hindsight server — recall hooks will be empty until first retain" >&2
    fi
  fi

  # Check current.
  [[ -f "$SETTINGS" ]] \
    || ioerr "settings file not found at $SETTINGS — create it first"

  # Read the canonical var; fall back to HINDSIGHT_AGENT_NAME for settings files
  # written before the rename (one-release compatibility read). D3 §6.
  local current
  current="$(python3 -c "
import json, sys
with open('$SETTINGS') as f:
    d = json.load(f)
env = d.get('env') or {}
print(env.get('HELIOGRAPH_AGENT_NAME') or env.get('HINDSIGHT_AGENT_NAME') or '')
")"

  if [[ "$current" == "$target" ]]; then
    info "already bound to '$target' — no change"
    exit 3
  fi

  # Atomic rewrite via temp + mv.
  local tmpfile="${SETTINGS}.tmp.$$"
  python3 -c "
import json, sys
with open('$SETTINGS') as f:
    d = json.load(f)
d.setdefault('env', {})
# Canonical identity + derived export, set together so they never drift.
d['env']['HELIOGRAPH_AGENT_NAME'] = '$target'
d['env']['HINDSIGHT_AGENT_NAME'] = '$target'
with open('$tmpfile', 'w') as f:
    json.dump(d, f, indent=2)
    f.write('\n')
" || ioerr "failed to compose updated settings"

  # Sanity: tmpfile is valid JSON.
  python3 -m json.tool "$tmpfile" >/dev/null 2>&1 \
    || { rm -f "$tmpfile"; ioerr "composed settings failed JSON validation"; }

  mv "$tmpfile" "$SETTINGS" \
    || ioerr "failed to replace settings file"

  info "switched: '${current:-<unset>}' → '$target'"
  info "bank that will be used after restart: ${bank_id}"
  echo ""
  echo "    !!  Restart your Claude Code session for the change to take effect."
  echo "    !!  Run: claude -r (resume previous) or claude (fresh)"
}

# Entry point
case "${1:-}" in
  -h|--help|"") usage ;;
  --list)       cmd_list ;;
  -*)           die "unknown flag: $1" ;;
  *)            cmd_switch "$1" ;;
esac
