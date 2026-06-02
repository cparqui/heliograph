#!/usr/bin/env bash
# migrate_bd_to_br.sh — migrate a bd-managed .beads/ workspace to br.
#
# Preconditions:
#   - <target>/.beads.bd-backup-*/ already exists (the caller has backed up)
#   - <target>/.beads is REMOVED or NOT present (the caller has cleared it)
#
# Usage: migrate_bd_to_br.sh --target=<dir> --backup=<backup-dir> --prefix=<new-prefix> [--from-prefix=<old-prefix>]
#
# On failure, exits nonzero with a message to stderr and does NOT touch the backup.

set -euo pipefail

TARGET=""
BACKUP=""
PREFIX=""
FROM_PREFIX=""

for arg in "$@"; do
  case "$arg" in
    --target=*) TARGET="${arg#--target=}" ;;
    --backup=*) BACKUP="${arg#--backup=}" ;;
    --prefix=*) PREFIX="${arg#--prefix=}" ;;
    --from-prefix=*) FROM_PREFIX="${arg#--from-prefix=}" ;;
    *) echo "migrate_bd_to_br.sh: unknown arg: $arg" >&2; exit 2 ;;
  esac
done

[[ -d "$TARGET" ]]        || { echo "migrate: --target dir missing"  >&2; exit 2; }
[[ -d "$BACKUP" ]]        || { echo "migrate: --backup dir missing"  >&2; exit 2; }
[[ -n "$PREFIX" ]]        || { echo "migrate: --prefix required"     >&2; exit 2; }
[[ ! -d "$TARGET/.beads" ]] || { echo "migrate: $TARGET/.beads still present; refusing to clobber" >&2; exit 2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

echo "migrate: exporting issues from bd backup at $BACKUP" >&2

# Strategy: bd's issues.jsonl (if present in the backup) is the closest to br's wire format.
# If absent, fall back to `bd list --json` running against the backup, which requires bd to
# discover the backup as a workspace. The simplest path is to symlink the backup into place,
# run the export, then unlink — but that's invasive. Instead we read the JSONL directly.
SOURCE_JSONL=""
if [[ -f "$BACKUP/issues.jsonl" ]]; then
  SOURCE_JSONL="$BACKUP/issues.jsonl"
elif [[ -f "$BACKUP/beads.jsonl" ]]; then
  SOURCE_JSONL="$BACKUP/beads.jsonl"
else
  echo "migrate: no issues.jsonl found in backup; cannot proceed" >&2
  echo "migrate: expected $BACKUP/issues.jsonl or $BACKUP/beads.jsonl" >&2
  exit 3
fi

cp "$SOURCE_JSONL" "$WORK/exported.jsonl"
SOURCE_COUNT=$(grep -c '"id"' "$WORK/exported.jsonl" || true)
echo "migrate: exported $SOURCE_COUNT issues from $SOURCE_JSONL" >&2

# Determine the from-prefix if not given.
if [[ -z "$FROM_PREFIX" ]]; then
  FROM_PREFIX=$(grep -oE '"id":"[a-z]+-' "$WORK/exported.jsonl" 2>/dev/null \
    | sed 's/^"id":"//; s/-$//' \
    | sort | uniq -c | sort -rn | head -1 | awk '{print $2}')
  echo "migrate: auto-detected source prefix: ${FROM_PREFIX:-<none>}" >&2
fi

# Rewrite prefix if needed.
if [[ -n "$FROM_PREFIX" && "$FROM_PREFIX" != "$PREFIX" ]]; then
  echo "migrate: rewriting prefix $FROM_PREFIX → $PREFIX" >&2
  python3 "$SCRIPT_DIR/rewrite_prefix.py" --from="$FROM_PREFIX" --to="$PREFIX" \
    < "$WORK/exported.jsonl" > "$WORK/translated.jsonl"
else
  cp "$WORK/exported.jsonl" "$WORK/translated.jsonl"
fi

TRANSLATED_COUNT=$(grep -c '"id"' "$WORK/translated.jsonl" || true)
if [[ "$TRANSLATED_COUNT" != "$SOURCE_COUNT" ]]; then
  echo "migrate: ABORT — translated issue count ($TRANSLATED_COUNT) != source ($SOURCE_COUNT)" >&2
  echo "migrate: your backup at $BACKUP is intact; nothing has been written to $TARGET/.beads" >&2
  exit 4
fi

# Initialize br workspace.
echo "migrate: br init at $TARGET" >&2
( cd "$TARGET" && br init --prefix "$PREFIX" )

# Drop the translated JSONL into the new workspace and import.
cp "$WORK/translated.jsonl" "$TARGET/.beads/issues.jsonl"
echo "migrate: br sync --import-only" >&2
( cd "$TARGET" && br sync --import-only )

# Verify.
echo "migrate: br doctor" >&2
if ! ( cd "$TARGET" && br doctor ); then
  echo "migrate: br doctor failed — backup at $BACKUP is intact" >&2
  exit 5
fi

FINAL_COUNT=$( cd "$TARGET" && br count --all 2>/dev/null | awk '/[0-9]+/ {print $1; exit}' )
echo "migrate: complete — $FINAL_COUNT issues in new workspace; backup at $BACKUP" >&2
