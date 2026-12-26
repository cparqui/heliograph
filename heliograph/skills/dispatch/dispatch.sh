#!/usr/bin/env bash
# dispatch.sh — heliograph worker dispatch.
#
# Implements the 12-step flow + 9 validations from
# designs/heliograph-v1/dispatch-envelope.md.
#
# Usage:
#   dispatch.sh <task-id>                  # validate, post audit comment, launch worker
#   dispatch.sh --dry-run <task-id>        # validate + print envelope; no side effects
#   dispatch.sh --verify <task-id>         # ACTION=verify (read-only audit invocation)
#   dispatch.sh --action <name> <task-id>  # override ACTION (start|resume|revise|verify)
#   dispatch.sh --pm <name> <task-id>      # override PM identity for the audit comment
#                                          # (default: $HELIOGRAPH_AGENT_NAME, then first
#                                          #  identity in .claude/agents/ holding pm role)
#   dispatch.sh --help                     # this message
#
# Invocation context: the PM runs this from the meta-repo root (the consumer project).
# On success, the script forks `claude -p ...` into the background (setsid + disown),
# so the PM's foreground Bash call returns quickly with the DISPATCH_ID. Worker logs
# stream to .claude/dispatch-logs/<DISPATCH_ID>-<WORKER>-<TASK>.log.

set -euo pipefail

# Any command that fails without being handled says so before the script dies (set -e alone is silent).
# Failures inside subshells are reported once, by the parent.
set -E
trap 'rc=$?; [[ $BASH_SUBSHELL -gt 0 ]] || echo "dispatch.sh: ERROR: unexpected failure (exit $rc) at line $LINENO: $BASH_COMMAND" >&2' ERR

# ---------------------------------------------------------------------------
# Shared project-addressing helpers (project_slug / project_root /
# hindsight_api_url). The plugin ships them at the plugin-root lib/; a
# co-located skill script (skills/<owner>/) reaches it self-relatively at
# ../../lib/ — never via the ambient $CLAUDE_PLUGIN_ROOT (unreliable, D3 §3.2).
# ---------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../lib/project.sh
source "$SCRIPT_DIR/../../lib/project.sh"

# ---------------------------------------------------------------------------
# Locate the meta-repo root (the consumer project), worktree-resolving and
# independent of where the plugin itself is installed. The PM runs /dispatch
# from the meta-repo (or a subdir/worktree of it), so derive it from cwd via
# project_root — NOT relative to the script (which now lives in the plugin
# cache). HELIOGRAPH_META_REPO is the explicit escape hatch for non-eponymous
# or out-of-tree checkouts.
# ---------------------------------------------------------------------------
if [[ -n "${HELIOGRAPH_META_REPO:-}" ]]; then
  META_REPO="$(cd "$HELIOGRAPH_META_REPO" && pwd)"
else
  META_REPO="$(project_root)" || {
    echo "dispatch.sh: ERROR: not inside a git repo — run /dispatch from the project root, or set HELIOGRAPH_META_REPO" >&2
    exit 1
  }
fi
# The meta-repo's bank/routing slug (= Hindsight's project dimension). Computed
# once from META_REPO (the launch cwd), never from a post-cd worktree (D3 OQ4).
META_SLUG="$(project_slug "$META_REPO")"

# ---------------------------------------------------------------------------
# NFS-safe uv link mode.
#
# Worktrees live under <meta-repo>/.worktrees/ on NFS. uv's default hardlink
# mode is unreliable on NFS: when two workers populate a `.venv` concurrently
# against the same uv cache, or an earlier write is interrupted mid-link, the
# result is partially-written packages (e.g. `click` missing __init__.py ->
# "module click has no attribute echo"; `starlette` missing status.py; `motor`
# missing motor_asyncio) plus leftover `.venv/.tmpXXXX` dirs. Observed on
# pl-mirmir-06hc (brave-otter, 2026-06-01); repair was `UV_LINK_MODE=copy
# uv sync --reinstall`.
#
# Exporting here puts it in the dispatch process environment, which the
# detached `claude -p` worker inherits, and which every `uv sync` / `uv run`
# the worker invokes via its Bash tool inherits in turn. One line, protects
# every subsequent worker without each worker having to remember to set it.
# (Also re-asserted explicitly in the worker's --settings env below, belt and
# suspenders.) See designs/heliograph-v1/worktree-convention.md.
export UV_LINK_MODE=copy

# ---------------------------------------------------------------------------
# Argument parsing.
# ---------------------------------------------------------------------------
TASK_ID=""
DRY_RUN=0
ACTION_OVERRIDE=""
PM_IDENTITY_OVERRIDE=""

usage() {
  sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      usage; exit 0 ;;
    --dry-run)
      DRY_RUN=1; shift ;;
    --verify)
      ACTION_OVERRIDE="verify"; shift ;;
    --action)
      ACTION_OVERRIDE="${2:-}"; shift 2 ;;
    --action=*)
      ACTION_OVERRIDE="${1#--action=}"; shift ;;
    --pm)
      PM_IDENTITY_OVERRIDE="${2:-}"; shift 2 ;;
    --pm=*)
      PM_IDENTITY_OVERRIDE="${1#--pm=}"; shift ;;
    --)
      shift; break ;;
    -*)
      echo "dispatch.sh: unknown flag: $1" >&2
      echo "Try: dispatch.sh --help" >&2
      exit 2 ;;
    *)
      if [[ -z "$TASK_ID" ]]; then
        TASK_ID="$1"
      else
        echo "dispatch.sh: unexpected extra argument: $1" >&2
        exit 2
      fi
      shift ;;
  esac
done

if [[ -z "$TASK_ID" ]]; then
  echo "dispatch.sh: <task-id> is required" >&2
  echo "Try: dispatch.sh --help" >&2
  exit 2
fi

# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------
die() {
  echo "dispatch.sh: ERROR: $*" >&2
  exit 1
}

warn() {
  echo "dispatch.sh: WARN: $*" >&2
}

info() {
  echo "dispatch.sh: $*" >&2
}

# Read a key from JSON on stdin using python3. Prints empty string if absent.
json_get() {
  local key="$1"
  python3 -c "
import json, sys
d = json.load(sys.stdin)
if isinstance(d, list):
    d = d[0] if d else {}
print(d.get('$key', '') or '')
"
}

# Read first label matching prefix:<value> from JSON on stdin. Prints the suffix.
json_label_value() {
  local prefix="$1"
  python3 -c "
import json, sys
d = json.load(sys.stdin)
if isinstance(d, list):
    d = d[0] if d else {}
prefix = '$prefix'
for lab in d.get('labels', []) or []:
    if lab.startswith(prefix + ':'):
        print(lab[len(prefix)+1:])
        break
"
}

# True if any comment on the JSON (br show output) is a dispatch audit
# (starts with 'dispatch '). Exits 0 if found, 1 otherwise.
json_has_dispatch_comment() {
  python3 -c "
import json, sys
d = json.load(sys.stdin)
if isinstance(d, list):
    d = d[0] if d else {}
for c in d.get('comments', []) or []:
    t = (c.get('text') or '').strip()
    if t.startswith('dispatch '):
        sys.exit(0)
sys.exit(1)
"
}

# True if there is any comment on the task whose author != worker identity
# AND text doesn't start with 'dispatch ' (looks like an integrator note).
# Returns 0 if found, 1 otherwise.
json_has_integrator_comment_since_last_in_progress() {
  python3 -c "
import json, sys
d = json.load(sys.stdin)
if isinstance(d, list):
    d = d[0] if d else {}
worker = '$1'
for c in d.get('comments', []) or []:
    t = (c.get('text') or '').strip()
    a = (c.get('author') or '').strip()
    if a and a != worker and not t.startswith(('dispatch ', 'OWNER ACTION')):
        sys.exit(0)
sys.exit(1)
"
}

# Parse a role yaml file's 'tools:' list, output one tool per line.
yaml_role_tools() {
  python3 -c "
import sys, yaml
with open('$1') as f:
    d = yaml.safe_load(f)
for t in d.get('tools', []) or []:
    print(t)
"
}

# Parse a role yaml's 'dispatch_reminders:' list, output one reminder per line.
yaml_role_reminders() {
  python3 -c "
import sys, yaml
with open('$1') as f:
    d = yaml.safe_load(f)
for r in d.get('dispatch_reminders', []) or []:
    print(r)
"
}

# Parse a role yaml's 'default_directives:' list, render as markdown subsections.
# Each directive is rendered as:
#   ### <name>
#   <content trimmed>
#
# Used to inject the role's standing behaviors into the dispatch envelope so the
# worker has them in-prompt even though directives no longer live in the bank
# (per the identity-vs-role split in designs/heliograph-v1/birth-and-onboard.md).
yaml_role_directives_md() {
  python3 -c "
import sys, yaml
with open('$1') as f:
    d = yaml.safe_load(f)
parts = []
for x in d.get('default_directives', []) or []:
    name = (x.get('name') or '').strip()
    content = (x.get('content') or '').strip()
    if not name or not content:
        continue
    parts.append(f'### {name}\n{content}')
if parts:
    print('\n\n'.join(parts))
"
}

# Check identity holds role. yaml file is path; role is name. Exit 0 if yes.
yaml_identity_has_role() {
  python3 -c "
import sys, yaml
with open('$1') as f:
    d = yaml.safe_load(f)
target = '$2'
for r in d.get('roles', []) or []:
    if r.get('name') == target:
        sys.exit(0)
sys.exit(1)
"
}

# DISPATCH_ID = YYYY-MM-DDTHHMMSSZ-<4hex>
mk_dispatch_id() {
  local ts hex
  ts="$(date -u '+%Y-%m-%dT%H%M%SZ')"
  if [[ -r /dev/urandom ]]; then
    hex="$(head -c 2 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  else
    hex="$(printf '%04x' "$RANDOM" | tail -c 4)"
  fi
  echo "${ts}-${hex}"
}

# ---------------------------------------------------------------------------
# Validation #a: Task exists. Resolve task.
# ---------------------------------------------------------------------------
info "Resolving task $TASK_ID..."
TASK_JSON="$(br show "$TASK_ID" --json 2>/dev/null)" \
  || die "task not found: $TASK_ID (br show failed)"

if [[ -z "$TASK_JSON" || "$TASK_JSON" == "[]" ]]; then
  die "task not found: $TASK_ID"
fi

TASK_TITLE=$(echo "$TASK_JSON"      | json_get title)
TASK_DESCRIPTION=$(echo "$TASK_JSON" | json_get description)
TASK_STATUS=$(echo "$TASK_JSON"     | json_get status)
TASK_ASSIGNEE=$(echo "$TASK_JSON"   | json_get assignee)
TASK_PARENT=$(echo "$TASK_JSON"     | json_get parent)
TASK_REPO_SLUG=$(echo "$TASK_JSON"  | json_label_value repo)

# ---------------------------------------------------------------------------
# Validation #b: Task has an assignee.
# ---------------------------------------------------------------------------
[[ -n "$TASK_ASSIGNEE" ]] \
  || die "task has no assignee — PM must assign first (br update $TASK_ID --assignee <name>)"

WORKER="$TASK_ASSIGNEE"

# ---------------------------------------------------------------------------
# Validation #c: Identity files exist on disk.
# ---------------------------------------------------------------------------
WORKER_DIR="$META_REPO/.claude/agents/$WORKER"
[[ -f "$WORKER_DIR/identity.md" ]] \
  || die "identity '$WORKER' not found at $WORKER_DIR/identity.md — run /birth first"
[[ -f "$WORKER_DIR/roles.yaml" ]] \
  || die "identity '$WORKER' is missing roles.yaml at $WORKER_DIR/roles.yaml"

# ---------------------------------------------------------------------------
# Validation #d: Resolve role + role granted to identity.
# Roles are discoverable from the identity's roles.yaml. If the identity holds
# multiple roles, pick the first that has a matching role yaml — but this is
# the bootstrap case so most identities hold exactly one role.
# Override via --role flag could be added later if needed.
# ---------------------------------------------------------------------------
ROLE=""
# Iterate identity's roles, find first one with a matching role yaml.
ROLE=$(python3 -c "
import yaml, os, sys
with open('$WORKER_DIR/roles.yaml') as f:
    d = yaml.safe_load(f)
META = '$META_REPO'
for r in d.get('roles', []) or []:
    name = r.get('name')
    if name and os.path.isfile(os.path.join(META, '.claude/roles', name + '.yaml')):
        print(name)
        break
")
[[ -n "$ROLE" ]] \
  || die "identity '$WORKER' holds no role with a corresponding .claude/roles/<role>.yaml"

# ---------------------------------------------------------------------------
# Validation #f: Role yaml exists at .claude/roles/<role>.yaml.
# ---------------------------------------------------------------------------
ROLE_YAML="$META_REPO/.claude/roles/$ROLE.yaml"
[[ -f "$ROLE_YAML" ]] \
  || die "role yaml not found at $ROLE_YAML"

# Sanity: the role is actually granted (yaml_identity_has_role).
yaml_identity_has_role "$WORKER_DIR/roles.yaml" "$ROLE" \
  || die "identity '$WORKER' does not hold role '$ROLE' (per $WORKER_DIR/roles.yaml)"

# ---------------------------------------------------------------------------
# Resolve epic context.
# ---------------------------------------------------------------------------
[[ -n "$TASK_PARENT" ]] \
  || die "task $TASK_ID has no parent epic (br show returned no parent)"

EPIC_ID="$TASK_PARENT"
EPIC_JSON="$(br show "$EPIC_ID" --json 2>/dev/null)" \
  || die "parent epic not found: $EPIC_ID"

INITIATIVE="$(echo "$EPIC_JSON" | json_label_value initiative)"
[[ -n "$INITIATIVE" ]] \
  || die "epic $EPIC_ID has no 'initiative:<slug>' label"

# Per-epic base ref and feature mode: `base:` / `mode: feature` in the epic's ```campaign block.
BRANCHING="$(echo "$EPIC_JSON" | PYTHONPATH="$SCRIPT_DIR/../../lib" python3 -c '
import json, sys
from campaign.epic import branching
d = json.load(sys.stdin)
if isinstance(d, list):
    d = d[0] if d else {}
try:
    base, feature = branching(d.get("description"))
except ValueError as exc:
    sys.exit(f"dispatch.sh: {exc}")
print(base or "", "feature" if feature else "")
')" || die "epic $EPIC_ID has an invalid base/mode setting"
read -r BASE_BRANCH EPIC_MODE <<<"$BRANCHING" || true

# ---------------------------------------------------------------------------
# Determine ACTION.
# - explicit override wins
# - else: status=open => start
#         status=in_progress with no prior dispatch comment => start
#         status=in_progress with prior dispatch comment => revise
#         status=ready_for_merge => verify (read-only)
#         other => start (best-guess)
# ---------------------------------------------------------------------------
if [[ -n "$ACTION_OVERRIDE" ]]; then
  case "$ACTION_OVERRIDE" in
    start|resume|revise|verify) ACTION="$ACTION_OVERRIDE" ;;
    *) die "invalid --action: $ACTION_OVERRIDE (expected start|resume|revise|verify)" ;;
  esac
else
  case "$TASK_STATUS" in
    open)
      ACTION="start" ;;
    in_progress)
      if echo "$TASK_JSON" | json_has_dispatch_comment; then
        ACTION="revise"
      else
        ACTION="start"
      fi
      ;;
    ready_for_merge)
      ACTION="verify" ;;
    *)
      warn "unfamiliar task status '$TASK_STATUS' — defaulting to ACTION=start"
      ACTION="start" ;;
  esac
fi

# ---------------------------------------------------------------------------
# Repo slug: default to the meta-repo slug if no repo:<x> label found.
# ---------------------------------------------------------------------------
if [[ -z "$TASK_REPO_SLUG" ]]; then
  TASK_REPO_SLUG="$META_SLUG"
  warn "task has no 'repo:<slug>' label — assuming meta-repo ($META_SLUG)"
fi

# ---------------------------------------------------------------------------
# Inner repo path.
# ---------------------------------------------------------------------------
if [[ "$TASK_REPO_SLUG" == "$META_SLUG" ]]; then
  INNER_REPO_PATH="$META_REPO"
else
  INNER_REPO_PATH="$META_REPO/$TASK_REPO_SLUG"
fi
[[ -d "$INNER_REPO_PATH/.git" || -f "$INNER_REPO_PATH/.git" ]] \
  || die "inner repo '$TASK_REPO_SLUG' not found at $INNER_REPO_PATH (no .git)"

# ---------------------------------------------------------------------------
# Validation #g: Epic branch exists in target repo.
# For ACTION=start: create if missing, from the epic's base branch or else 'main'. For other ACTIONs: error.
# ---------------------------------------------------------------------------
EPIC_BRANCH="epic/$EPIC_ID"
if ! git -C "$INNER_REPO_PATH" show-ref --verify --quiet "refs/heads/$EPIC_BRANCH"; then
  if [[ "$ACTION" == "start" ]]; then
    # Refresh the checkout (fetch; fast-forward only when clean, on the default branch and strictly behind), then
    # cut from origin/<default> when it is ahead of local main, so a dirty or diverged main can never yield a
    # stale epic branch. No remote / offline: cut from local main as before.
    START_REF="main"
    if [[ "${HELIOGRAPH_SYNC:-1}" != 0 ]]; then
      if [[ "$DRY_RUN" == 1 ]]; then
        FRESH_REF="$(PYTHONPATH="$SCRIPT_DIR/../../lib" python3 -m gitsync --start-ref "$INNER_REPO_PATH" 2>/dev/null || true)"
      else
        SYNC_OUT="$(PYTHONPATH="$SCRIPT_DIR/../../lib" python3 -m gitsync "$INNER_REPO_PATH" 2>&1 || true)"
        info "repo sync $TASK_REPO_SLUG: ${SYNC_OUT:-no result}"
        FRESH_REF="$(PYTHONPATH="$SCRIPT_DIR/../../lib" python3 -m gitsync --start-ref "$INNER_REPO_PATH" 2>/dev/null || true)"
      fi
      [[ -n "$FRESH_REF" ]] && START_REF="$FRESH_REF"
    fi
    if [[ -n "$BASE_BRANCH" ]]; then
      # A declared base is never substituted: missing means stop, not fall back to main. Prefer origin's copy
      # only when it is strictly ahead (the integrator merges into the local branch, which may be unpushed).
      LOCAL_BASE="refs/heads/$BASE_BRANCH"
      REMOTE_BASE="refs/remotes/origin/$BASE_BRANCH"
      if git -C "$INNER_REPO_PATH" show-ref --verify --quiet "$LOCAL_BASE"; then
        START_REF="$BASE_BRANCH"
        if git -C "$INNER_REPO_PATH" merge-base --is-ancestor "$LOCAL_BASE" "$REMOTE_BASE" 2>/dev/null; then
          START_REF="origin/$BASE_BRANCH"
        fi
      elif [[ "$EPIC_MODE" != feature ]] && git -C "$INNER_REPO_PATH" show-ref --verify --quiet "$REMOTE_BASE"; then
        START_REF="origin/$BASE_BRANCH"
      else
        die "base branch $BASE_BRANCH of epic $EPIC_ID does not exist in $TASK_REPO_SLUG — create it first"
      fi
    fi
    if [[ "$DRY_RUN" == 1 ]]; then
      info "(dry-run) would create epic branch $EPIC_BRANCH off $START_REF in $TASK_REPO_SLUG"
    else
      info "creating epic branch $EPIC_BRANCH off $START_REF in $TASK_REPO_SLUG"
      git -C "$INNER_REPO_PATH" branch --no-track "$EPIC_BRANCH" "$START_REF" \
        || die "failed to create epic branch $EPIC_BRANCH (does '$START_REF' exist in $TASK_REPO_SLUG?)"
      info "epic branch $EPIC_BRANCH started from $(git -C "$INNER_REPO_PATH" rev-parse --short "$EPIC_BRANCH") ($START_REF)"
    fi
  else
    die "epic branch $EPIC_BRANCH does not exist in $TASK_REPO_SLUG (ACTION=$ACTION refuses to create)"
  fi
fi

# ---------------------------------------------------------------------------
# Worktree path + task branch.
# ---------------------------------------------------------------------------
WORKTREE="$META_REPO/.worktrees/$TASK_REPO_SLUG/$TASK_ID"
TASK_BRANCH="agent-$WORKER/task-$TASK_ID"

# ---------------------------------------------------------------------------
# Validation #h: Worktree path collision with a different task.
# If the path exists but git's worktree list doesn't know it (or it maps to
# a different branch), error out.
# ---------------------------------------------------------------------------
if [[ -e "$WORKTREE" ]]; then
  # Under pipefail a reader must consume all of its input: exiting early kills the writer with SIGPIPE.
  EXISTING_BRANCH=$(git -C "$INNER_REPO_PATH" worktree list --porcelain 2>/dev/null \
    | awk -v p="$WORKTREE" 'BEGIN{f=0} /^worktree / { f=($0 == "worktree " p) } /^branch / && f { sub(/^branch /,""); sub(/^refs\/heads\//,""); print }')
  if [[ -z "$EXISTING_BRANCH" ]]; then
    die "worktree path $WORKTREE exists but is not a registered git worktree (clean up first)"
  elif [[ "$EXISTING_BRANCH" != "$TASK_BRANCH" ]]; then
    die "worktree path $WORKTREE is occupied by branch '$EXISTING_BRANCH' (expected '$TASK_BRANCH')"
  fi
  # Same branch, same worktree — reuse it (resume/revise/verify).
  WORKTREE_EXISTS=1
else
  WORKTREE_EXISTS=0
fi

# ---------------------------------------------------------------------------
# Stale venv guard: leftover `.venv/.tmpXXXX` directories are the signature of
# an interrupted/concurrent uv link (the NFS hardlink failure mode this script
# now mitigates with UV_LINK_MODE=copy). If a reused worktree still carries
# them, its `.venv` is likely half-written — refuse to dispatch rather than
# hand the worker a broken environment. Cheap insurance; the fix is a one-liner
# the PM runs by hand. (Fresh worktrees have no `.venv` yet, so only matters on
# reuse.)
# ---------------------------------------------------------------------------
if [[ "$WORKTREE_EXISTS" == 1 && -d "$WORKTREE/.venv" ]]; then
  STALE_TMP=$(find "$WORKTREE/.venv" -maxdepth 2 -name '.tmp*' 2>/dev/null | sed -n '1,5p' || true)
  if [[ -n "$STALE_TMP" ]]; then
    warn "stale .venv/.tmp* dirs in $WORKTREE/.venv (signature of an interrupted uv link):"
    printf '%s\n' "$STALE_TMP" | sed 's/^/dispatch.sh:   /' >&2
    die "refusing to dispatch into a worktree with a likely-broken .venv. Repair with:
    rm -rf '$WORKTREE/.venv' && (cd '$WORKTREE' && UV_LINK_MODE=copy uv sync)
  or, to keep the venv:
    (cd '$WORKTREE' && UV_LINK_MODE=copy uv sync --reinstall)
  then re-run dispatch."
  fi
fi

# ---------------------------------------------------------------------------
# Build / verify worktree.
# ACTION=start: create if missing.
# ACTION!=start: warn if missing.
# ---------------------------------------------------------------------------
if [[ "$WORKTREE_EXISTS" == 0 ]]; then
  if [[ "$ACTION" == "start" ]]; then
    if [[ "$DRY_RUN" == 1 ]]; then
      info "(dry-run) would create worktree $WORKTREE on branch $TASK_BRANCH from $EPIC_BRANCH"
    else
      info "creating worktree $WORKTREE on branch $TASK_BRANCH from $EPIC_BRANCH"
      mkdir -p "$META_REPO/.worktrees/$TASK_REPO_SLUG"
      git -C "$INNER_REPO_PATH" worktree add -b "$TASK_BRANCH" "$WORKTREE" "$EPIC_BRANCH" \
        || die "git worktree add failed"
    fi
  else
    warn "worktree missing at $WORKTREE (ACTION=$ACTION expected it to exist)"
  fi
fi

# ---------------------------------------------------------------------------
# Validation #e: Hindsight bank exists.
# The server's /v1/default/banks/<id>/config endpoint returns defaults for any
# bank_id (lazy-create-like behavior), so we can't use it for existence checks.
# Instead, GET /v1/default/banks (list) and check membership.
# Hindsight API base resolved once via the shared resolver (env →
# ~/.hindsight/claude-code.json → http://localhost:17006).
# ---------------------------------------------------------------------------
# Bank slug computed from META_REPO (the launch cwd) so it matches what the
# Hindsight plugin binds the worker to — never from $TASK_REPO_SLUG (which may
# be an inner repo like 'mirmir') or a post-cd worktree cwd. See D3 OQ4 / D4 §B.
BANK_ID="${WORKER}::${META_SLUG}"
HINDSIGHT_BASE="$(hindsight_api_url)"
BANK_LIST_URL="$HINDSIGHT_BASE/v1/default/banks"

bank_list_body=""
bank_list_status=""
if command -v curl >/dev/null 2>&1; then
  bank_list_body=$(curl -s -w '\n__HTTP_STATUS__:%{http_code}' \
    ${HINDSIGHT_API_TOKEN:+-H "Authorization: Bearer $HINDSIGHT_API_TOKEN"} \
    "$BANK_LIST_URL" 2>/dev/null || true)
  bank_list_status=$(printf '%s' "$bank_list_body" | sed -n 's/.*__HTTP_STATUS__:\([0-9]\{3\}\).*/\1/p' | tail -1)
  bank_list_body=${bank_list_body%$'\n'__HTTP_STATUS__:*}
else
  bank_list_body=$(python3 -c "
import os, urllib.request, urllib.error
req = urllib.request.Request('$BANK_LIST_URL')
tok = os.environ.get('HINDSIGHT_API_TOKEN')
if tok:
    req.add_header('Authorization', 'Bearer ' + tok)
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        body = r.read().decode('utf-8')
        print(body + '\\n__HTTP_STATUS__:' + str(r.status))
except urllib.error.HTTPError as e:
    print('\\n__HTTP_STATUS__:' + str(e.code))
except Exception:
    print('\\n__HTTP_STATUS__:000')
")
  bank_list_status=$(printf '%s' "$bank_list_body" | sed -n 's/.*__HTTP_STATUS__:\([0-9]\{3\}\).*/\1/p' | tail -1)
  bank_list_body=${bank_list_body%$'\n'__HTTP_STATUS__:*}
fi

case "$bank_list_status" in
  2*) : ;;
  000|"")
    die "could not reach Hindsight at $HINDSIGHT_BASE (network error) — is the server running?" ;;
  *)
    die "Hindsight bank list returned HTTP $bank_list_status for $BANK_LIST_URL" ;;
esac

if ! printf '%s' "$bank_list_body" | python3 -c "
import json, sys
target = '$BANK_ID'
try:
    d = json.loads(sys.stdin.read())
except Exception:
    sys.exit(2)
for b in (d.get('banks') or []):
    if b.get('bank_id') == target:
        sys.exit(0)
sys.exit(1)
"; then
  die "Hindsight bank '$BANK_ID' not found — re-run /birth $WORKER"
fi

# ---------------------------------------------------------------------------
# Validation #i: For ACTION=revise — warn if no integrator comment since last
# in_progress transition. (Soft check — we look for any non-dispatch comment
# whose author != worker. Full timeline parsing is future work.)
# ---------------------------------------------------------------------------
if [[ "$ACTION" == "revise" ]]; then
  if ! echo "$TASK_JSON" | json_has_integrator_comment_since_last_in_progress "$WORKER"; then
    warn "ACTION=revise but no integrator comment found on task — proceeding with full task context only"
  fi
fi

# ---------------------------------------------------------------------------
# Resolve PM identity for the audit comment.
# Priority: --pm flag > $HELIOGRAPH_AGENT_NAME (canonical) > first identity
# holding pm role. HINDSIGHT_AGENT_NAME is read only as a one-release migration
# fallback for settings files written before the env-var rename (D3 §2 / D4 §D2).
# ---------------------------------------------------------------------------
PM_IDENTITY=""
PM_ENV_IDENTITY="${HELIOGRAPH_AGENT_NAME:-${HINDSIGHT_AGENT_NAME:-}}"
if [[ -n "$PM_IDENTITY_OVERRIDE" ]]; then
  PM_IDENTITY="$PM_IDENTITY_OVERRIDE"
elif [[ -n "$PM_ENV_IDENTITY" ]]; then
  PM_IDENTITY="$PM_ENV_IDENTITY"
else
  PM_IDENTITY=$(python3 -c "
import os, yaml, glob
agents_dir = '$META_REPO/.claude/agents'
for d in sorted(glob.glob(os.path.join(agents_dir, '*'))):
    if not os.path.isdir(d):
        continue
    r = os.path.join(d, 'roles.yaml')
    if not os.path.isfile(r):
        continue
    try:
        with open(r) as f:
            y = yaml.safe_load(f) or {}
        for role in y.get('roles', []) or []:
            if role.get('name') == 'pm':
                print(os.path.basename(d))
                exit(0)
    except Exception:
        continue
")
fi
[[ -n "$PM_IDENTITY" ]] \
  || warn "could not resolve a PM identity for the audit comment — set HELIOGRAPH_AGENT_NAME or pass --pm"

# ---------------------------------------------------------------------------
# Build allowedTools from role yaml.
# Format: space-separated list of tool names (Bash, Read, Edit, ...).
# ---------------------------------------------------------------------------
TOOLS_LIST=""
while IFS= read -r tool; do
  [[ -z "$tool" ]] && continue
  TOOLS_LIST="${TOOLS_LIST}${TOOLS_LIST:+ }${tool}"
done < <(yaml_role_tools "$ROLE_YAML")
[[ -n "$TOOLS_LIST" ]] \
  || die "role $ROLE has no tools listed in $ROLE_YAML"

# ---------------------------------------------------------------------------
# Build dispatch reminders list (markdown bullets).
# ---------------------------------------------------------------------------
REMINDERS_MD=""
while IFS= read -r reminder; do
  [[ -z "$reminder" ]] && continue
  REMINDERS_MD="${REMINDERS_MD}- ${reminder}"$'\n'
done < <(yaml_role_reminders "$ROLE_YAML")

# ---------------------------------------------------------------------------
# Build role directives block (markdown subsections, one per default_directive).
# These are the standing behaviors for the role. Live in the role yaml; injected
# into the envelope at dispatch time. Banks no longer hold role-specific
# directives (see designs/heliograph-v1/birth-and-onboard.md).
# ---------------------------------------------------------------------------
DIRECTIVES_MD="$(yaml_role_directives_md "$ROLE_YAML")"
if [[ -z "$DIRECTIVES_MD" ]]; then
  DIRECTIVES_MD="(no default_directives in role yaml)"
fi

# ---------------------------------------------------------------------------
# Recent activity block.
# ---------------------------------------------------------------------------
RECENT_ACTIVITY=""
case "$ACTION" in
  start)
    RECENT_ACTIVITY="No prior activity on this task. This is the initial dispatch." ;;
  resume)
    RECENT_ACTIVITY="Resuming a prior dispatch. Full history: \`br show $TASK_ID\`." ;;
  revise)
    LATEST_INTEGRATOR_COMMENT=$(echo "$TASK_JSON" | python3 -c "
import json, sys
d = json.load(sys.stdin)
if isinstance(d, list):
    d = d[0] if d else {}
worker = '$WORKER'
latest = None
for c in d.get('comments', []) or []:
    a = (c.get('author') or '').strip()
    t = (c.get('text') or '').strip()
    if a and a != worker and not t.startswith(('dispatch ', 'OWNER ACTION')):
        latest = c
if latest:
    print(latest.get('text', '').strip())
")
    if [[ -n "$LATEST_INTEGRATOR_COMMENT" ]]; then
      RECENT_ACTIVITY="An integrator reviewed your prior work and requested changes:"$'\n\n'"> ${LATEST_INTEGRATOR_COMMENT//$'\n'/$'\n> '}"$'\n\n'"Full task history: \`br show $TASK_ID\`. Make the requested changes and re-submit. Do not start fresh — continue on $TASK_BRANCH."
    else
      RECENT_ACTIVITY="ACTION=revise but no integrator comment was found. Read \`br show $TASK_ID\` for full history."
    fi
    ;;
  verify)
    RECENT_ACTIVITY="ACTION=verify — this is a read-only audit invocation. Report current state of the task without making changes." ;;
esac

# ---------------------------------------------------------------------------
# Initiative reference paths (best-effort; may not exist yet).
# ---------------------------------------------------------------------------
DESIGN_DIR_REL="designs/$INITIATIVE"

# ---------------------------------------------------------------------------
# Compute DISPATCH_ID + log path.
# ---------------------------------------------------------------------------
DISPATCH_ID="$(mk_dispatch_id)"
LOG_DIR="$META_REPO/.claude/dispatch-logs"
LOG_PATH="$LOG_DIR/${DISPATCH_ID}-${WORKER}-${TASK_ID}.log"

# ---------------------------------------------------------------------------
# Base branch / feature mode additions to the envelope (all empty by default).
# ---------------------------------------------------------------------------
BASE_HEADER=""
BASE_SECTION=""
if [[ -n "$BASE_BRANCH" ]]; then
  BASE_HEADER=$'\n'"BASE_BRANCH: $BASE_BRANCH"
fi
if [[ "$EPIC_MODE" == feature ]]; then
  BASE_HEADER="$BASE_HEADER"$'\n'"MODE: feature"
  BASE_SECTION="## Feature mode (overrides the role directives and reminders above)

This epic is one round of a feature. \`$EPIC_BRANCH\` was cut from \`$BASE_BRANCH\` and goes back into it.
Do NOT open a pull request. Do NOT file \`gate:build-to-deploy\` or any other merge gate. Never merge into main."
  if [[ "$ROLE" == integrator ]]; then
    BASE_SECTION="$BASE_SECTION

Once the task branches are reviewed, tested and merged into \`$EPIC_BRANCH\`, merge it into the feature branch:

1. \`git -C $INNER_REPO_PATH worktree add $META_REPO/.worktrees/$TASK_REPO_SLUG/$EPIC_ID-merge $BASE_BRANCH\`
2. In that worktree: \`git merge --no-ff $EPIC_BRANCH\`, then run the tests.
3. Remove that worktree. Keep \`$EPIC_BRANCH\`: the campaign checks that it is merged. No push is needed.

If the merge cannot be done, comment why on your task and set it to blocked."
  fi
  BASE_SECTION="$BASE_SECTION"$'\n\n'
elif [[ -n "$BASE_BRANCH" && "$ROLE" == integrator ]]; then
  BASE_SECTION="## Base branch

\`$EPIC_BRANCH\` was cut from \`$BASE_BRANCH\`: open its pull request against \`$BASE_BRANCH\`, not main."$'\n\n'
fi

# ---------------------------------------------------------------------------
# Compose envelope.
# ---------------------------------------------------------------------------
ENVELOPE=$(cat <<ENVELOPE_EOF
---
WORKER: $WORKER
ROLE: $ROLE
TASK_ID: $TASK_ID
EPIC_ID: $EPIC_ID
INITIATIVE: $INITIATIVE
REPO_SLUG: $TASK_REPO_SLUG
WORKTREE: $WORKTREE
TASK_BRANCH: $TASK_BRANCH
EPIC_BRANCH: $EPIC_BRANCH${BASE_HEADER}
ACTION: $ACTION
DISPATCH_ID: $DISPATCH_ID
---

# Task: $TASK_TITLE

You are **$WORKER**, acting in role **$ROLE**. Your Hindsight bank is \`${BANK_ID}\`.

## What you need to do

$TASK_DESCRIPTION

## References

- Initiative design dir: \`$DESIGN_DIR_REL/\`
- Envelope spec: \`designs/heliograph-v1/dispatch-envelope.md\`
- Worker identity wiring: \`designs/heliograph-v1/worker-identity-wiring.md\`
- Worktree convention: \`designs/heliograph-v1/worktree-convention.md\`
- br vocabulary: \`designs/heliograph-v1/br-vocabulary.md\`
- Your role yaml: \`.claude/roles/$ROLE.yaml\`

## Workspace

- Working directory: \`$WORKTREE\`
- Branch: \`$TASK_BRANCH\` (off \`$EPIC_BRANCH\`)
- Inner repo: \`$TASK_REPO_SLUG\`

Your first action should be: \`cd $WORKTREE\`.

## Recent activity

$RECENT_ACTIVITY

## Role directives

These are the standing behaviors for the **$ROLE** role. They apply for the duration of this dispatch. Sourced from \`.claude/roles/$ROLE.yaml\` at dispatch time.

$DIRECTIVES_MD

## Persistence + status

- Comment your progress: \`br comments add $TASK_ID --actor $WORKER --message "..."\`. The \`--actor\` flag is always your identity name ($WORKER), never the role name.
- When done: \`br update $TASK_ID --status ready_for_merge --actor $WORKER\`. Do NOT close the task — the integrator closes it after merging.
- If blocked on a human decision: file a gate task and set this task's status to blocked.
- Do not push your branch — the integrator handles push.
- Before you finish, commit your own work, including dependency changes (e.g. pyproject.toml and uv.lock), in every checkout you wrote to. Leave no modified or untracked files (never commit on main/master for this), and say so in your report. Anything left over is moved to a \`rescue/\` branch and reported to the owner.

## Role-specific reminders

${REMINDERS_MD}
${BASE_SECTION}---

Begin by \`cd\`-ing to your worktree and reading any references you need. When you finish, transition the task status as described above.
ENVELOPE_EOF
)

# ---------------------------------------------------------------------------
# Build settings JSON for --settings (env override).
# ---------------------------------------------------------------------------
# UV_LINK_MODE=copy is also exported into this process (see top of script) and
# thus inherited by the worker; we re-assert it in the worker's --settings env
# so it survives even if env inheritance through setsid is ever altered.
#
# Identity: write BOTH the canonical HELIOGRAPH_AGENT_NAME and the derived
# HINDSIGHT_AGENT_NAME (= $WORKER). heliograph reads the canonical; Hindsight
# consumes the derived to scope the worker's bank. Keeping them equal here is
# what makes `<worker>::<project>` resolve (D3 §2 / D4 §D2).
SETTINGS_JSON=$(jq -nc --arg n "$WORKER" '{env: {HELIOGRAPH_AGENT_NAME: $n, HINDSIGHT_AGENT_NAME: $n, UV_LINK_MODE: "copy"}}')

# ---------------------------------------------------------------------------
# Dry-run: print plan + envelope; exit.
# ---------------------------------------------------------------------------
if [[ "$DRY_RUN" == 1 ]]; then
  cat <<EOF
=== dispatch plan (dry-run) ===
DISPATCH_ID: $DISPATCH_ID
WORKER:      $WORKER
ROLE:        $ROLE
TASK_ID:     $TASK_ID
EPIC_ID:     $EPIC_ID
INITIATIVE:  $INITIATIVE
REPO_SLUG:   $TASK_REPO_SLUG
WORKTREE:    $WORKTREE
TASK_BRANCH: $TASK_BRANCH
EPIC_BRANCH: $EPIC_BRANCH
ACTION:      $ACTION
BANK_ID:     $BANK_ID
PM_IDENTITY: ${PM_IDENTITY:-<unset>}
LOG_PATH:    $LOG_PATH
TOOLS:       $TOOLS_LIST

=== command (NOT executed) ===
cd $META_REPO
printf '%s' '<envelope>' | claude -p \\
  --settings '$SETTINGS_JSON' \\
  --allowedTools "$TOOLS_LIST" \\
  --permission-mode acceptEdits \\
  --output-format text \\
  > $LOG_PATH 2>&1

=== envelope ===
EOF
  echo "$ENVELOPE"
  exit 0
fi

# ---------------------------------------------------------------------------
# Post PM audit comment.
# ---------------------------------------------------------------------------
mkdir -p "$LOG_DIR"

AUDIT_MSG="dispatch $ACTION → ${WORKER}:${ROLE}. dispatch_id=$DISPATCH_ID."
if [[ -n "${HELIOGRAPH_BUDGET_RESUME:-}" ]]; then
  AUDIT_MSG+=" (budget resume)"  # the campaign does not count these against its dispatch limits
fi
unset HELIOGRAPH_BUDGET_RESUME
if [[ -n "$PM_IDENTITY" ]]; then
  br comments add "$TASK_ID" --actor "$PM_IDENTITY" --message "$AUDIT_MSG" >/dev/null \
    || warn "failed to post PM audit comment (continuing)"
else
  warn "no PM identity resolved — skipping audit comment"
fi

# ---------------------------------------------------------------------------
# Launch worker subprocess (background, detached).
#
# We cd into the meta-repo so the Hindsight plugin derives the same project
# slug ($META_SLUG) at subprocess startup. The worker's first action (per
# envelope) is to cd into its worktree.
# ---------------------------------------------------------------------------
info "Launching $WORKER ($ROLE) on $TASK_ID — log: $LOG_PATH"

# Use setsid to fully detach from PM's terminal session; redirect everything to log.
# IMPORTANT: pass the envelope via stdin, NOT as the positional [prompt] arg.
# Envelopes begin with the YAML `---` header, which claude's CLI option parser
# treats as an unknown long-option flag and rejects with "error: unknown option".
# Routing the prompt through stdin (with -p meaning print-and-exit) avoids that.
#
# IMPORTANT: --permission-mode acceptEdits auto-approves Edit/Write/MultiEdit
# calls. In non-interactive mode (`claude -p`), sensitive paths like .claude/
# would otherwise block the worker silently (no interactive prompt path).
# Worker is already sandboxed to its worktree via the worktree-fence directive
# so the broader permission relaxation is acceptable here.
#
# run_worker.sh runs the worker with --output-format json: its result (total_cost_usd, read by the
# campaign's usage ledger to close the run's budget lease) lands in $RESULT_PATH when it exits, and the
# result text + "[worker exit N, cost $X]" goes to $LOG_PATH, which stays empty while the worker runs.
RESULT_PATH="${LOG_PATH%.log}.result.json"
(
  cd "$META_REPO"
  export HELIOGRAPH_TASK_ID="$TASK_ID"
  # checked after the worker exits; never the meta-repo itself, whose br state is always in flux
  HELIOGRAPH_CLEAN_REPOS="$WORKTREE"
  [[ "$INNER_REPO_PATH" != "$META_REPO" ]] && HELIOGRAPH_CLEAN_REPOS+=$'\n'"$INNER_REPO_PATH"
  export HELIOGRAPH_CLEAN_REPOS
  if [[ "$ROLE" == researcher ]]; then export HELIOGRAPH_REAP=1; else unset HELIOGRAPH_REAP; fi
  printf '%s' "$ENVELOPE" | setsid bash "$SCRIPT_DIR/run_worker.sh" "$RESULT_PATH" "$LOG_PATH" \
    --settings "$SETTINGS_JSON" \
    --allowedTools "$TOOLS_LIST" \
    --permission-mode acceptEdits \
    --max-budget-usd "${HELIOGRAPH_WORKER_BUDGET_USD:-6}" \
    >/dev/null 2>&1 &
  disown
) 2>/dev/null

# Record dispatch metadata to a sidecar for easy machine-lookup.
META_PATH="$LOG_DIR/${DISPATCH_ID}-${WORKER}-${TASK_ID}.meta.json"
jq -nc \
  --arg id "$DISPATCH_ID" \
  --arg worker "$WORKER" \
  --arg role "$ROLE" \
  --arg task "$TASK_ID" \
  --arg epic "$EPIC_ID" \
  --arg action "$ACTION" \
  --arg log "$LOG_PATH" \
  --arg bank "$BANK_ID" \
  --arg worktree "$WORKTREE" \
  --arg branch "$TASK_BRANCH" \
  '{dispatch_id: $id, worker: $worker, role: $role, task_id: $task, epic_id: $epic, action: $action, log: $log, bank: $bank, worktree: $worktree, branch: $branch}' \
  >"$META_PATH"

echo "$DISPATCH_ID"
