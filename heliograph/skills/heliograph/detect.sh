#!/usr/bin/env bash
# detect.sh — probe a target dir for heliograph-relevant state.
# Output: a JSON object on stdout.
# Usage: detect.sh --target=<dir>

set -euo pipefail

TARGET=""
for arg in "$@"; do
  case "$arg" in
    --target=*) TARGET="${arg#--target=}" ;;
    *) echo "detect.sh: unknown arg: $arg" >&2; exit 2 ;;
  esac
done

if [[ -z "$TARGET" ]]; then
  echo "detect.sh: --target=<dir> required" >&2
  exit 2
fi
if [[ ! -d "$TARGET" ]]; then
  echo "detect.sh: target dir does not exist: $TARGET" >&2
  exit 2
fi

# --- git repo ---
git_repo=false
if git -C "$TARGET" rev-parse --git-dir >/dev/null 2>&1; then
  git_repo=true
fi

# --- beads state ---
# Priority: br info success > bd-only markers > ambiguous.
# Dolt-related dirs (embeddeddolt/, .dolt/) may persist as cruft after a prior bd→br
# migration, so we DO NOT use them as a primary signal when br can read the workspace.
beads_state="none"
existing_prefix="null"
if [[ -d "$TARGET/.beads" ]]; then
  if (cd "$TARGET" && br info --json >/dev/null 2>&1); then
    beads_state="br"
    # Prefer the prefix br itself reports — authoritative.
    prefix=$(cd "$TARGET" && br info --json 2>/dev/null \
      | python3 -c 'import json,sys; print(json.load(sys.stdin).get("config",{}).get("issue_prefix",""))' 2>/dev/null)
    if [[ -n "${prefix:-}" ]]; then
      existing_prefix="\"$prefix\""
    fi
  elif [[ -d "$TARGET/.beads/embeddeddolt" || -d "$TARGET/.beads/.dolt" ]]; then
    beads_state="bd"
  elif [[ -f "$TARGET/.beads/issues.jsonl" ]] || [[ -f "$TARGET/.beads/beads.db" ]]; then
    beads_state="unknown"
  else
    beads_state="unknown"
  fi

  # Fallback prefix probe from JSONL if br info didn't yield one.
  if [[ "$existing_prefix" == "null" && -f "$TARGET/.beads/issues.jsonl" ]]; then
    prefix=$(grep -oE '"id":"[a-z]+-' "$TARGET/.beads/issues.jsonl" 2>/dev/null \
      | sed 's/^"id":"//; s/-$//' \
      | sort | uniq -c | sort -rn | head -1 \
      | awk '{print $2}')
    if [[ -n "${prefix:-}" ]]; then
      existing_prefix="\"$prefix\""
    fi
  fi
fi

# --- .claude dir ---
claude_dir="absent"
if [[ -d "$TARGET/.claude" ]]; then claude_dir="present"; fi

# --- heliograph installed at target? ---
heliograph_installed=false
if [[ -f "$TARGET/.claude/skills/heliograph/SKILL.md" ]]; then
  heliograph_installed=true
fi

cat <<EOF
{
  "target": "$TARGET",
  "git_repo": $git_repo,
  "beads_state": "$beads_state",
  "existing_prefix": $existing_prefix,
  "claude_dir": "$claude_dir",
  "heliograph_installed": $heliograph_installed
}
EOF
