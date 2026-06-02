#!/usr/bin/env bash
# project.sh — heliograph project-addressing helpers (sourced, not executed).
#
# The single runtime authority for the three project-addressing values that used
# to be hardcoded (or computed ad-hoc) across heliograph's scripts:
#
#   project_slug [dir]   The bank-id project slug. Mirrors the Hindsight plugin's
#                        _resolve_project_name exactly (git-common-dir basename,
#                        worktree-resolving) so heliograph's REST bank ops compute
#                        the SAME slug Hindsight binds the session to. Getting this
#                        wrong orphans memory — see design D3 §1.
#   project_root [dir]   The consumer repo working tree (the MAIN repo even when
#                        invoked from a linked worktree). Replaces the old
#                        `git rev-parse --show-toplevel`, which returns the worktree
#                        path inside a worktree. Design D3 §3.3.
#   hindsight_api_url    The Hindsight REST base URL, resolved once:
#                        $HINDSIGHT_API_URL → ~/.hindsight/claude-code.json
#                        → http://localhost:17006. Design D3 §2.1.
#
# Source from a co-located skill script (skills/<owner>/<x>.sh) via:
#   SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
#   source "$SCRIPT_DIR/../../lib/project.sh"
#
# Both slug/root helpers share the same git plumbing
# (`rev-parse --path-format=absolute --git-common-dir`) so they never disagree.

# Resolve the absolute path of the git common dir for <dir> (default $PWD).
# Prints the path on success; returns nonzero (prints nothing) when not in a repo.
_heliograph_git_common_dir() {
  git -C "${1:-$PWD}" rev-parse --path-format=absolute --git-common-dir 2>/dev/null
}

# project_slug [dir] — basename of the main repo working tree (worktree-resolving),
# falling back to basename(dir) outside a git repo. Identical semantics to
# Hindsight's _resolve_project_name(resolveWorktrees=true).
project_slug() {
  local cwd="${1:-$PWD}" gcd
  if gcd="$(_heliograph_git_common_dir "$cwd")" && [[ -n "$gcd" ]]; then
    basename "$(dirname "$gcd")"
  else
    basename "$(cd "$cwd" 2>/dev/null && pwd || echo "$cwd")"
  fi
}

# project_root [dir] — the main repo working tree (worktree-resolving). Returns
# nonzero when <dir> is not inside a git repo so callers can fail loudly.
project_root() {
  local cwd="${1:-$PWD}" gcd
  gcd="$(_heliograph_git_common_dir "$cwd")" && [[ -n "$gcd" ]] || return 1
  dirname "$gcd"
}

# hindsight_api_url — single source of truth for the Hindsight REST base URL.
# Precedence mirrors Hindsight's own load_config order (minus the plugin-default
# file): env override, then the user's ~/.hindsight/claude-code.json, then the
# same last-resort literal Hindsight ships. Trailing slash stripped.
hindsight_api_url() {
  if [[ -n "${HINDSIGHT_API_URL:-}" ]]; then
    printf '%s' "${HINDSIGHT_API_URL%/}"
    return 0
  fi
  local cfg="$HOME/.hindsight/claude-code.json" url=""
  if [[ -f "$cfg" ]]; then
    url="$(python3 -c "
import json
try:
    d = json.load(open('$cfg'))
    print((d.get('hindsightApiUrl') or '').rstrip('/'))
except Exception:
    print('')
" 2>/dev/null)"
  fi
  if [[ -n "$url" ]]; then
    printf '%s' "$url"
  else
    printf '%s' "http://localhost:17006"
  fi
}
