#!/usr/bin/env bash
# file_starter.sh — generate a starter-epic JSONL and import into br.
# Usage: file_starter.sh --target=<dir> --starter=<smoke-test|dev-workflow> --prefix=<prefix> --project-name=<name> [--dry-run]

set -euo pipefail

TARGET=""
STARTER=""
PREFIX=""
PROJECT_NAME=""
DRY_RUN=false

for arg in "$@"; do
  case "$arg" in
    --target=*) TARGET="${arg#--target=}" ;;
    --starter=*) STARTER="${arg#--starter=}" ;;
    --prefix=*) PREFIX="${arg#--prefix=}" ;;
    --project-name=*) PROJECT_NAME="${arg#--project-name=}" ;;
    --dry-run) DRY_RUN=true ;;
    *) echo "file_starter.sh: unknown arg: $arg" >&2; exit 2 ;;
  esac
done

if [[ "$STARTER" == "none" || -z "$STARTER" ]]; then
  echo "file_starter: nothing to file (starter=$STARTER)" >&2
  exit 0
fi

[[ -n "$PREFIX" ]] || { echo "file_starter: --prefix required" >&2; exit 2; }
[[ -n "$PROJECT_NAME" ]] || { echo "file_starter: --project-name required" >&2; exit 2; }

# Generators are co-located beside this script under starters/ (design D1 §1,
# D3 §3.2 — self-relative, never via the ambient $CLAUDE_PLUGIN_ROOT). The old
# "$SKILL_DIR/templates/starters/" path climbed a level too high (SKILL_DIR was
# the parent skills/ dir, and there is no templates/ segment) — see B5.1.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GENERATOR="$SCRIPT_DIR/starters/${STARTER}.py"
[[ -f "$GENERATOR" ]] || { echo "file_starter: starter generator not found: $GENERATOR" >&2; exit 2; }

NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)

if $DRY_RUN; then
  echo "[dry-run] would generate starter '$STARTER' for prefix=$PREFIX project=$PROJECT_NAME" >&2
  python3 "$GENERATOR" --prefix="$PREFIX" --project-name="$PROJECT_NAME" --now="$NOW" \
    | python3 "$SCRIPT_DIR/preview_starter.py"
  exit 0
fi

[[ -d "$TARGET/.beads" ]] || { echo "file_starter: $TARGET/.beads not initialized" >&2; exit 2; }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
RENDERED="$WORK/starter.jsonl"

python3 "$GENERATOR" --prefix="$PREFIX" --project-name="$PROJECT_NAME" --now="$NOW" > "$RENDERED"

COUNT=$(wc -l < "$RENDERED" | tr -d ' ')
echo "file_starter: generated $COUNT issues; importing into $TARGET/.beads/" >&2

cat "$RENDERED" >> "$TARGET/.beads/issues.jsonl"
( cd "$TARGET" && br sync --import-only )

echo "file_starter: done — run 'br ready' from $TARGET to see new work" >&2
