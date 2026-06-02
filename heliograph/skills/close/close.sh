#!/usr/bin/env bash
# close.sh — close a heliograph br epic or gate with validation + optional cleanup.
#
# Usage:
#   close.sh <id>                     Close epic (validate all children closed) or gate.
#   close.sh <id> --reason "..."      Add a closing reason (recommended for gates).
#   close.sh <id> --force             Epic only: close even if some children are not closed.
#   close.sh <id> --gc                Auto-cleanup stale worktrees + branches (no prompt).
#   close.sh <id> --no-gc             Skip stale-worktree offer entirely.
#   close.sh --help                   Show this help.
#
# Behavior depends on br type:
#   type=epic — validate all child tasks closed; close; offer worktree GC.
#   type=gate — close (no child validation); refuse "close-as-revise" patterns.
#   type=task — refuse; tasks are closed by the integrator after merge.
#
# Exit codes:
#   0  closed
#   1  validation failure (open children, wrong type, etc.)
#   2  IO / br error

set -euo pipefail

# Shared helpers (project_slug / project_root). Co-located skill script
# (skills/<owner>/) reaches the plugin-root lib/ self-relatively (D3 §3.2).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../lib/project.sh
source "$SCRIPT_DIR/../../lib/project.sh"

# project_root is worktree-resolving (returns the MAIN repo even from a linked
# worktree), unlike the old `git rev-parse --show-toplevel`. Design D3 §3.3.
META_REPO="$(project_root)" \
  || { echo "close: not inside a git repo" >&2; exit 2; }

die()   { echo "close: ERROR: $*" >&2; exit 1; }
ioerr() { echo "close: ERROR: $*" >&2; exit 2; }
info()  { echo "close: $*"; }
warn()  { echo "close: WARN: $*" >&2; }

usage() {
  sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
}

# Parse args.
ID=""
REASON=""
FORCE=0
GC_MODE="ask"   # ask | auto | skip
# Canonical identity var; HINDSIGHT_AGENT_NAME read only as a one-release
# migration fallback for pre-rename settings files (D3 §2 / D4 §D2).
ACTOR="${HELIOGRAPH_AGENT_NAME:-${HINDSIGHT_AGENT_NAME:-}}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage ;;
    --reason)  REASON="$2"; shift 2 ;;
    --force)   FORCE=1; shift ;;
    --gc)      GC_MODE="auto"; shift ;;
    --no-gc)   GC_MODE="skip"; shift ;;
    --actor)   ACTOR="$2"; shift 2 ;;
    -*)        die "unknown flag: $1" ;;
    *)         [[ -z "$ID" ]] || die "extra positional: $1"; ID="$1"; shift ;;
  esac
done

[[ -n "$ID" ]] || die "no id given (usage: close.sh <id>)"
[[ -n "$ACTOR" ]] || die "no --actor given and HELIOGRAPH_AGENT_NAME not set"

# Resolve target.
TARGET_JSON="$(br show "$ID" --json 2>/dev/null)" \
  || die "task not found: $ID"
[[ -n "$TARGET_JSON" ]] || die "task not found: $ID"

TYPE="$(echo "$TARGET_JSON" | python3 -c "
import json, sys
d = json.load(sys.stdin)
if isinstance(d, list): d = d[0] if d else {}
print(d.get('issue_type') or d.get('type', ''))")"
STATUS="$(echo "$TARGET_JSON" | python3 -c "
import json, sys
d = json.load(sys.stdin)
if isinstance(d, list): d = d[0] if d else {}
print(d.get('status', ''))")"
TITLE="$(echo "$TARGET_JSON" | python3 -c "
import json, sys
d = json.load(sys.stdin)
if isinstance(d, list): d = d[0] if d else {}
print(d.get('title', ''))")"

[[ -n "$TYPE" ]] || die "could not determine type of $ID"
if [[ "$STATUS" == "closed" ]]; then
  info "already closed: $ID — no change"
  exit 0
fi

# ---- function definitions ----

close_epic() {
  info "Closing epic: $ID ($TITLE)"

  # Enumerate children: `br list --json` doesn't include per-issue dependencies,
  # so we must use `br dep list <child-id> --json` per candidate. We scope
  # candidates to non-closed issues sharing an initiative label with the epic.
  local epic_initiative
  epic_initiative="$(echo "$TARGET_JSON" | python3 -c "
import json, sys
d = json.load(sys.stdin)
if isinstance(d, list): d = d[0] if d else {}
for L in d.get('labels', []) or []:
    if isinstance(L, str) and L.startswith('initiative:'):
        print(L); break
")"

  local candidates_json
  if [[ -n "$epic_initiative" ]]; then
    candidates_json="$(br list --label "$epic_initiative" --json 2>/dev/null || echo '{"issues":[]}')"
  else
    candidates_json="$(br list --json 2>/dev/null || echo '{"issues":[]}')"
  fi
  [[ -n "$candidates_json" ]] || candidates_json='{"issues":[]}'

  # For each non-closed candidate (excluding the epic itself), call br dep list
  # to confirm parent-child relationship, then keep status from the candidate.
  # NOTE: bash heredoc body becomes python's stdin, so we can't pipe data —
  # instead pass candidates_json via an env var.
  local children_json
  children_json="$(_BR_CANDS="$candidates_json" _BR_TARGET="$ID" python3 <<'PYEOF'
import json, os, subprocess
target = os.environ.get("_BR_TARGET", "")
raw = os.environ.get("_BR_CANDS", "")
try:
    data = json.loads(raw) if raw else {}
except json.JSONDecodeError:
    data = {}
items = data.get("issues") or data.get("items") or (data if isinstance(data, list) else [])
kids = []
for t in items:
    cid = t.get("id")
    if not cid or cid == target: continue
    status = (t.get("status") or "").lower()
    if status == "closed": continue
    try:
        deps = subprocess.run(
            ["br","dep","list",cid,"--json"],
            capture_output=True, text=True, timeout=10).stdout.strip()
        if not deps: continue
        arr = json.loads(deps)
    except Exception:
        continue
    is_child = any(
        d.get("depends_on_id") == target and d.get("type") == "parent-child"
        for d in arr
    )
    if is_child:
        kids.append({
            "id": cid,
            "status": status,
            "type": t.get("issue_type") or t.get("type",""),
            "title": (t.get("title") or "")[:60],
        })
print(json.dumps(kids))
PYEOF
)"

  local open_kids
  open_kids="$(echo "$children_json" | python3 -c "
import json, sys
kids = json.load(sys.stdin)
open_kids = [k for k in kids if k.get('status') != 'closed']
for k in open_kids:
    print(f\"{k['id']}\t{k['type']}\t{k['status']}\t{k['title'][:60]}\")
")"

  if [[ -n "$open_kids" ]]; then
    echo "Open child tasks of $ID:"
    echo "$open_kids" | awk -F'\t' '{ printf "  %-50s %-6s %-15s %s\n", $1, $2, $3, $4 }'
    if [[ $FORCE -ne 1 ]]; then
      die "epic has open children — close them first or pass --force"
    else
      warn "force-closing despite $(echo "$open_kids" | wc -l) open children"
    fi
  fi

  # Close.
  local close_args=( "$ID" --status closed --actor "$ACTOR" )
  br update "${close_args[@]}" \
    || ioerr "br update failed for $ID"
  info "epic closed."

  # Closing comment with reason (if any).
  local close_msg="Epic closed."
  [[ -n "$REASON" ]] && close_msg="$close_msg Reason: $REASON"
  if [[ $FORCE -eq 1 && -n "$open_kids" ]]; then
    close_msg="$close_msg [force-closed with $(echo "$open_kids" | wc -l) open children]"
  fi
  br comments add "$ID" --actor "$ACTOR" --message "$close_msg" >/dev/null \
    || warn "failed to add closing comment (continuing)"

  # Stale-worktree offer.
  offer_worktree_gc
}

close_gate() {
  info "Closing gate: $ID ($TITLE)"

  # Refuse close-as-revise (per revised gate-tasks.md flow).
  if [[ "$REASON" =~ ^[Rr]evise: ]]; then
    die "close-as-revise is no longer the pattern. To request revisions on a gate, add a comment (br comments add $ID --actor <name> --message 'revise: <what to change>') and reassign the gate back to the PM. Closing means approval only."
  fi

  # Close.
  br update "$ID" --status closed --actor "$ACTOR" \
    || ioerr "br update failed for $ID"
  info "gate closed."

  # Closing comment.
  local msg="${REASON:-Gate closed.}"
  br comments add "$ID" --actor "$ACTOR" --message "$msg" >/dev/null \
    || warn "failed to add closing comment (continuing)"

  # Surface downstream impact.
  local gate_slug
  gate_slug="$(echo "$TARGET_JSON" | python3 -c "
import json, sys
d = json.load(sys.stdin)
if isinstance(d, list): d = d[0] if d else {}
labels = d.get('labels', []) or []
for L in labels:
    if isinstance(L, str) and L.startswith('gate:'):
        print(L); break
")"
  if [[ -n "$gate_slug" ]]; then
    case "$gate_slug" in
      gate:plan-to-design)  info "downstream: design phase unblocked" ;;
      gate:design-to-build) info "downstream: build phase unblocked" ;;
      gate:build-to-deploy) info "downstream: deploy phase unblocked (PR-of-epic to main now in scope)" ;;
      *)                    info "downstream: $gate_slug closed" ;;
    esac
  fi
}

offer_worktree_gc() {
  [[ "$GC_MODE" == "skip" ]] && return 0

  # Find worktrees under <meta-repo>/.worktrees/ whose task_id corresponds to a closed task.
  local stale
  stale="$(git worktree list --porcelain 2>/dev/null \
    | awk '/^worktree / {wt=$2} /^branch / {b=$2; print wt"\t"b}' \
    | while IFS=$'\t' read -r wt branch; do
        [[ "$wt" == "$META_REPO"* ]] || continue
        # worktree path: .../.worktrees/<repo-slug>/<task-id>/
        local task_id
        task_id="$(basename "$wt")"
        local slug
        slug="$(basename "$(dirname "$wt")")"
        [[ "$slug" == "$(project_slug "$META_REPO")" || "$wt" == *"/.worktrees/"* ]] || continue
        # Skip non-task worktrees.
        [[ "$task_id" == "pl-"* ]] || continue
        # Check task status.
        local st
        st="$(br show "$task_id" --json 2>/dev/null \
            | python3 -c "
import json, sys
try:
    d = json.load(sys.stdin)
    if isinstance(d, list): d = d[0] if d else {}
    print(d.get('status', ''))
except Exception:
    print('')
" 2>/dev/null)"
        if [[ "$st" == "closed" ]]; then
          echo -e "${wt}\t${branch}\t${task_id}"
        fi
      done)"

  [[ -z "$stale" ]] && { info "no stale worktrees."; return 0; }

  echo "Stale worktrees (task closed):"
  echo "$stale" | awk -F'\t' '{ printf "  %s  (%s)\n", $1, $3 }'

  if [[ "$GC_MODE" != "auto" ]]; then
    info "pass --gc to remove them automatically (or run \`git worktree remove\` manually)."
    return 0
  fi

  echo "$stale" | while IFS=$'\t' read -r wt branch task_id; do
    info "removing $wt"
    git worktree remove --force "$wt" 2>&1 || warn "failed to remove $wt"
    if [[ -n "$branch" && "$branch" != "(detached)" ]]; then
      local bname="${branch#refs/heads/}"
      git branch -D "$bname" 2>/dev/null && info "deleted branch $bname" || true
    fi
  done
}

# Dispatch on type. (Functions are defined above; bash 4+ allows forward refs in &
# pipelines but we use a direct case here.)
case "$TYPE" in
  epic) close_epic ;;
  gate) close_gate ;;
  task) die "$ID is a task, not an epic or gate. Tasks are closed by the integrator after merge, not via /close." ;;
  *)    die "$ID has unknown type '$TYPE' — refusing to close" ;;
esac
