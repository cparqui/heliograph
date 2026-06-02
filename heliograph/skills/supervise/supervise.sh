#!/usr/bin/env bash
# supervise.sh — heliograph PM dashboard (read-only).
#
# Sections:
#   1. Open gates assigned to user (br ready --type gate --assignee)
#   2. Recently-closed gates within --days window (client-side filter)
#   3. Active epics + in-flight task counts + live work rows
#   4. Recent dispatches (last N from .claude/dispatch-logs/*.meta.json)
#
# No mutations. Read-only. The script never calls br update / close /
# comments-add and never invokes dispatch.sh.
#
# Usage:
#   supervise.sh
#   supervise.sh --user <you> --days 14
#   supervise.sh --initiative <slug>
#   supervise.sh --json
#   supervise.sh --help

set -euo pipefail

# ---------------------------------------------------------------------------
# Shared helpers (project_root). Co-located skill script reaches the plugin-root
# lib/ self-relatively (D3 §3.2) — never via the ambient $CLAUDE_PLUGIN_ROOT.
# ---------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../lib/project.sh
source "$SCRIPT_DIR/../../lib/project.sh"

# ---------------------------------------------------------------------------
# Locate the meta-repo root (the consumer project), worktree-resolving via
# project_root — NOT relative to the script (which lives in the plugin cache).
# HELIOGRAPH_META_REPO is the explicit escape hatch.
# ---------------------------------------------------------------------------
if [[ -n "${HELIOGRAPH_META_REPO:-}" ]]; then
  META_REPO="$(cd "$HELIOGRAPH_META_REPO" && pwd)"
else
  META_REPO="$(project_root)" || {
    echo "supervise.sh: not inside a git repo — run from the project root, or set HELIOGRAPH_META_REPO" >&2
    exit 2
  }
fi

# ---------------------------------------------------------------------------
# Argument parsing.
# ---------------------------------------------------------------------------
# Gate-assignee filter. Gates are assigned to the human user; default to the OS
# user ($USER) as a generic heuristic — override with --user. (No project-name
# default: the human's br assignee name is not derivable from the project.)
USER_NAME="${USER:-}"
DAYS=7
DISPATCHES=5
INITIATIVE=""
OUTPUT="text"

usage() {
  sed -n '2,18p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --user)        USER_NAME="${2:-}"; shift 2 ;;
    --user=*)      USER_NAME="${1#--user=}"; shift ;;
    --days)        DAYS="${2:-}"; shift 2 ;;
    --days=*)      DAYS="${1#--days=}"; shift ;;
    --dispatches)  DISPATCHES="${2:-}"; shift 2 ;;
    --dispatches=*) DISPATCHES="${1#--dispatches=}"; shift ;;
    --initiative)  INITIATIVE="${2:-}"; shift 2 ;;
    --initiative=*) INITIATIVE="${1#--initiative=}"; shift ;;
    --json)        OUTPUT="json"; shift ;;
    --)            shift; break ;;
    -*)            echo "supervise.sh: unknown flag: $1" >&2; exit 2 ;;
    *)             echo "supervise.sh: unexpected arg: $1" >&2; exit 2 ;;
  esac
done

# ---------------------------------------------------------------------------
# Dependency probes.
# ---------------------------------------------------------------------------
for cmd in br jq python3; do
  command -v "$cmd" >/dev/null 2>&1 \
    || { echo "supervise.sh: ERROR: '$cmd' not on PATH" >&2; exit 1; }
done

LOG_DIR="$META_REPO/.claude/dispatch-logs"

# ---------------------------------------------------------------------------
# Helper: filter --label initiative:<slug> args (only if INITIATIVE set).
# ---------------------------------------------------------------------------
init_filter_args() {
  if [[ -n "$INITIATIVE" ]]; then
    printf -- '--label\ninitiative:%s\n' "$INITIATIVE"
  fi
}

# ---------------------------------------------------------------------------
# Section 1: open gates assigned to user.
# `br ready` returns a bare JSON array (not the {issues:[]} wrapper used by
# `br list`), so we handle both shapes defensively.
# ---------------------------------------------------------------------------
fetch_open_gates() {
  local args=(ready --type gate --assignee "$USER_NAME" --json)
  if [[ -n "$INITIATIVE" ]]; then
    args+=(--label "initiative:$INITIATIVE")
  fi
  br "${args[@]}" 2>/dev/null \
    | jq 'if type=="array" then . elif .issues then .issues else [] end'
}

# ---------------------------------------------------------------------------
# Section 2: recently-closed gates (client-side --since filter).
# br has no --since; we read all closed gates and filter by closed_at.
# ---------------------------------------------------------------------------
fetch_recent_closed_gates() {
  local args=(list --type gate --status closed --all --limit 0 --json)
  if [[ -n "$INITIATIVE" ]]; then
    args+=(--label "initiative:$INITIATIVE")
  fi
  br "${args[@]}" 2>/dev/null \
    | jq --argjson days "$DAYS" '
        (.issues // .) as $rows
        | $rows
        | map(select(.closed_at != null and .closed_at != ""))
        | map(select(
            (.closed_at | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601)
            >= (now - ($days * 86400))
          ))
        | sort_by(.closed_at) | reverse
        | .[0:10]
      '
}

# ---------------------------------------------------------------------------
# Section 3a: active epics (open, type=epic).
# ---------------------------------------------------------------------------
fetch_active_epics() {
  local args=(list --type epic --status open --limit 0 --json)
  if [[ -n "$INITIATIVE" ]]; then
    args+=(--label "initiative:$INITIATIVE")
  fi
  br "${args[@]}" 2>/dev/null | jq '.issues // []'
}

# ---------------------------------------------------------------------------
# Section 3b: per-epic children via dep tree (direction=up gives dependents,
# which in heliograph's parent-child convention = children of the epic).
# Returns rows with id/status/parent_id/depth (no issue_type, that's a tree
# field omission). Depth-1 rows are the direct children.
# ---------------------------------------------------------------------------
fetch_epic_children() {
  local epic_id="$1"
  br dep tree "$epic_id" --direction up --json 2>/dev/null \
    | jq --arg epic "$epic_id" '
        map(select(.parent_id == $epic))
      '
}

# ---------------------------------------------------------------------------
# Per-child enrichment: we have id+status from dep tree but lack title +
# assignee. One `br show --format json` per row is acceptable for the
# typical N (depth-1 children of an open epic ~5-25). To stay fast, we only
# enrich the "live" rows we'll actually print (in_progress / ready_for_merge
# / blocked) — counts use the lean dep-tree data.
# ---------------------------------------------------------------------------
enrich_child() {
  local id="$1"
  br show "$id" --format json 2>/dev/null \
    | jq 'if type=="array" then .[0] else . end
          | {id, title, status, assignee, priority}'
}

# ---------------------------------------------------------------------------
# Section 4: recent dispatches (sidecars in .claude/dispatch-logs/).
# ---------------------------------------------------------------------------
fetch_recent_dispatches() {
  local n="$1"
  if [[ ! -d "$LOG_DIR" ]]; then
    echo '[]'
    return
  fi
  # Find all .meta.json files, sort by name (DISPATCH_ID is timestamp-prefixed),
  # take the last N, merge into a JSON array.
  local files
  files=$(find "$LOG_DIR" -maxdepth 1 -type f -name '*.meta.json' 2>/dev/null \
          | sort | tail -n "$n")
  if [[ -z "$files" ]]; then
    echo '[]'
    return
  fi
  # shellcheck disable=SC2086
  jq -s '.' $files
}

# ---------------------------------------------------------------------------
# Formatters: text + JSON.
# ---------------------------------------------------------------------------
human_duration() {
  # Convert seconds (positive int) to "Nd" / "Nh" / "Nm" / "Ns".
  local secs="$1"
  if (( secs < 60 )); then echo "${secs}s"
  elif (( secs < 3600 )); then echo "$((secs / 60))m"
  elif (( secs < 86400 )); then echo "$((secs / 3600))h"
  else echo "$((secs / 86400))d"
  fi
}

format_open_gates_text() {
  local json="$1"
  local n
  n=$(echo "$json" | jq 'length')
  printf '## Open gates assigned to %s\n\n' "$USER_NAME"
  if (( n == 0 )); then
    printf '  (no open gates)\n\n'
    return
  fi
  local now_epoch
  now_epoch=$(date +%s)
  echo "$json" | jq -r --argjson now "$now_epoch" '
      .[] | [
        .id,
        .title,
        ("P" + (.priority | tostring)),
        ((.created_at | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601 | ($now - .)) | tostring),
        ((.labels // []) | join(","))
      ] | @tsv
    ' | while IFS=$'\t' read -r id title prio age_secs labels; do
        local age
        age=$(human_duration "$age_secs")
        printf '  %s  %s  [%s]  age=%s\n    labels: %s\n\n' \
          "$id" "$title" "$prio" "$age" "$labels"
      done
}

format_recent_closed_text() {
  local json="$1"
  local n
  n=$(echo "$json" | jq 'length')
  printf '## Recently-closed gates (last %s days)\n\n' "$DAYS"
  if (( n == 0 )); then
    printf '  (no gates closed in window)\n\n'
    return
  fi
  echo "$json" | jq -r '
      .[] | [
        .id,
        .title,
        (.closed_at // ""),
        (.close_reason // "")
      ] | @tsv
    ' | while IFS=$'\t' read -r id title closed_at reason; do
        printf '  %s  %s\n    closed: %s  reason: %s\n\n' \
          "$id" "$title" "$closed_at" "$reason"
      done
}

format_active_epics_text() {
  local epics_json="$1"
  local n
  n=$(echo "$epics_json" | jq 'length')
  printf '## Active epics (in-flight work)\n\n'
  if (( n == 0 )); then
    printf '  (no open epics)\n\n'
    return
  fi
  echo "$epics_json" | jq -r '.[] | .id + "\t" + .title' \
    | while IFS=$'\t' read -r epic_id epic_title; do
        local children
        children=$(fetch_epic_children "$epic_id")
        local total open in_prog rfm blocked closed_n other
        total=$(echo "$children" | jq 'length')
        open=$(echo "$children" | jq '[.[] | select(.status=="open")] | length')
        in_prog=$(echo "$children" | jq '[.[] | select(.status=="in_progress")] | length')
        rfm=$(echo "$children" | jq '[.[] | select(.status=="ready_for_merge")] | length')
        blocked=$(echo "$children" | jq '[.[] | select(.status=="blocked")] | length')
        closed_n=$(echo "$children" | jq '[.[] | select(.status=="closed")] | length')
        other=$(( total - open - in_prog - rfm - blocked - closed_n ))

        printf '  %s  %s\n' "$epic_id" "$epic_title"
        printf '    in_progress: %d   ready_for_merge: %d   blocked: %d   open: %d   closed: %d' \
          "$in_prog" "$rfm" "$blocked" "$open" "$closed_n"
        if (( other > 0 )); then
          printf '   other: %d' "$other"
        fi
        printf '\n'

        # All-closed epic hint.
        if (( total > 0 && (open + in_prog + rfm + blocked) == 0 )); then
          printf '    ← all children closed; consider /close %s\n' "$epic_id"
        fi

        # Live work rows.
        local live_ids
        live_ids=$(echo "$children" \
          | jq -r '.[] | select(.status=="in_progress" or .status=="ready_for_merge" or .status=="blocked") | .id')
        if [[ -n "$live_ids" ]]; then
          printf '    live work:\n'
          while IFS= read -r tid; do
            [[ -z "$tid" ]] && continue
            local row
            row=$(enrich_child "$tid")
            local title status assignee
            title=$(echo "$row" | jq -r '.title // ""')
            status=$(echo "$row" | jq -r '.status // ""')
            assignee=$(echo "$row" | jq -r '.assignee // "(unassigned)"')
            printf '      %s  [%s]  %s\n        title: %s\n' \
              "$tid" "$status" "assignee=$assignee" "$title"
          done <<< "$live_ids"
        fi
        printf '\n'
      done
}

format_recent_dispatches_text() {
  local json="$1"
  local n
  n=$(echo "$json" | jq 'length')
  printf '## Recent dispatches (last %s)\n\n' "$DISPATCHES"
  if (( n == 0 )); then
    printf '  (no dispatch logs)\n\n'
    return
  fi
  echo "$json" | jq -r '
      .[] | [
        .dispatch_id,
        .worker,
        .role,
        .action,
        .task_id,
        .log
      ] | @tsv
    ' | while IFS=$'\t' read -r did worker role action task log; do
        local rel_log="${log#${META_REPO}/}"
        printf '  %s\n    %s:%s  action=%s  task=%s\n    log: %s\n\n' \
          "$did" "$worker" "$role" "$action" "$task" "$rel_log"
      done
}

# ---------------------------------------------------------------------------
# Gather + emit.
# ---------------------------------------------------------------------------
NOW_ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)

OPEN_GATES=$(fetch_open_gates)
RECENT_CLOSED=$(fetch_recent_closed_gates)
ACTIVE_EPICS=$(fetch_active_epics)
RECENT_DISPATCH=$(fetch_recent_dispatches "$DISPATCHES")

if [[ "$OUTPUT" == "json" ]]; then
  # For JSON output, also include per-epic child rollups inline so the
  # consumer doesn't need to re-call `br dep tree`. The python helper reads
  # the epics list from $EPICS_JSON (env), not stdin, because `python3 -`
  # consumes stdin as its source code and would shadow any pipe.
  EPICS_WITH_COUNTS=$(EPICS_JSON="$ACTIVE_EPICS" python3 -c '
import json, os, subprocess
epics = json.loads(os.environ.get("EPICS_JSON") or "[]")
out = []
for e in epics:
  eid = e.get("id")
  try:
    raw = subprocess.run(
      ["br", "dep", "tree", eid, "--direction", "up", "--json"],
      capture_output=True, text=True, check=True
    ).stdout
    rows = json.loads(raw)
    children = [r for r in rows if r.get("parent_id") == eid]
  except Exception:
    children = []
  counts = {"open":0,"in_progress":0,"ready_for_merge":0,"blocked":0,"closed":0,"other":0}
  for c in children:
    s = c.get("status") or "other"
    counts[s if s in counts else "other"] += 1
  live = [c for c in children if c.get("status") in ("in_progress","ready_for_merge","blocked")]
  out.append({
    "epic_id": eid,
    "title": e.get("title"),
    "counts": counts,
    "live_ids": [c.get("id") for c in live],
  })
print(json.dumps(out))
')
  jq -n \
    --arg now "$NOW_ISO" \
    --arg user "$USER_NAME" \
    --argjson days "$DAYS" \
    --arg initiative "$INITIATIVE" \
    --argjson open_gates "$OPEN_GATES" \
    --argjson recently_closed_gates "$RECENT_CLOSED" \
    --argjson active_epics "$EPICS_WITH_COUNTS" \
    --argjson recent_dispatches "$RECENT_DISPATCH" \
    '{
      generated_at: $now,
      user: $user,
      window_days: $days,
      initiative: (if $initiative == "" then null else $initiative end),
      open_gates: $open_gates,
      recently_closed_gates: $recently_closed_gates,
      active_epics: $active_epics,
      recent_dispatches: $recent_dispatches
    }'
  exit 0
fi

# Plain-text output.
printf '# Heliograph supervise — %s\n' "$NOW_ISO"
if [[ -n "$INITIATIVE" ]]; then
  printf '  initiative: %s\n' "$INITIATIVE"
fi
printf '  user: %s   window: %sd   dispatches: last %s\n\n' \
  "$USER_NAME" "$DAYS" "$DISPATCHES"

format_open_gates_text "$OPEN_GATES"
format_recent_closed_text "$RECENT_CLOSED"
format_active_epics_text "$ACTIVE_EPICS"
format_recent_dispatches_text "$RECENT_DISPATCH"
