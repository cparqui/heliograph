#!/usr/bin/env bash
# run_worker.sh RESULT_PATH LOG_PATH [claude args...] — run one detached `claude -p` worker (stdin = envelope).
#
# The worker runs with --output-format json; its JSON result (with total_cost_usd, read by the usage ledger to
# close the run's budget lease, see lib/campaign/USAGE.md) appears at RESULT_PATH only once it exits. Then the
# result text and a "[worker exit N, cost $X]" footer are written to LOG_PATH, which therefore stays plain text
# and is absent/empty while the worker runs (the build handler's liveness check relies on that). The worker's
# stderr is kept in ${LOG_PATH%.log}.stderr.
set -u
result=$1 log=$2
shift 2
errf="${log%.log}.stderr"

# a researcher is an experiment step: whatever it starts (servers included) is stopped when it exits
reap=()
[ -n "${HELIOGRAPH_REAP:-}" ] && reap=(python3 "$(dirname "$0")/../../lib/proc.py")
unset HELIOGRAPH_REAP

# Whatever the worker leaves uncommitted in the repos it could write to (HELIOGRAPH_CLEAN_REPOS, one per line)
# is moved to a local rescue branch, however this script ends (lib/clean.py).
clean="$(dirname "$0")/../../lib/clean.py"
snap="${result%.json}.clean" left="" repos=()
[ -n "${HELIOGRAPH_CLEAN_REPOS:-}" ] && mapfile -t repos <<<"$HELIOGRAPH_CLEAN_REPOS"
unset HELIOGRAPH_CLEAN_REPOS
[ ${#repos[@]} -gt 0 ] && python3 "$clean" snapshot "$snap" "${repos[@]}"
tidy() {
  [ -f "$snap" ] || return 0
  left=$(python3 "$clean" restore "$snap" "worker ${HELIOGRAPH_TASK_ID:-run}" 2>&1)
  [ -n "$left" ] && [ -n "${HELIOGRAPH_TASK_ID:-}" ] &&
    br comments add "$HELIOGRAPH_TASK_ID" --actor dispatch --message "$left" >/dev/null 2>&1
  return 0
}
trap tidy EXIT
trap 'exit 143' TERM INT HUP

# Running out of budget never fails a worker: wait, then resume its session. After 3 max-budget stops
# spend nothing more until the owner deletes the .waiting file. (The campaign build handler sets
# HELIOGRAPH_BUDGET_WAIT=0 and does this itself.)
mark="${result%.json}.waiting"
stops=0 spent=0 sid=""
while :; do
  if [ -z "$sid" ]; then
    ${reap[@]+"${reap[@]}"} claude -p "$@" --output-format json >"$result.part" 2>"$errf"
  else
    echo "You ran out of budget. Continue the task; do not redo finished work." |
      ${reap[@]+"${reap[@]}"} claude -p "$@" --resume "$sid" --output-format json >"$result.part" 2>"$errf"
  fi
  rc=$?
  [ "${HELIOGRAPH_BUDGET_WAIT:-1}" = 0 ] && break
  why=$(jq -r 'select(.is_error) | "\(.subtype) \(.result)"' "$result.part" 2>/dev/null)
  grep -qiE 'error_max_budget_usd|usage limit|hit your limit|rate limit' <<<"$why" || break
  sid=$(jq -r '.session_id // empty' "$result.part")
  [ -n "$sid" ] || break  # nothing to resume
  spent=$(jq -r --argjson s "$spent" '$s + (.total_cost_usd // 0)' "$result.part")
  grep -q error_max_budget_usd <<<"$why" && stops=$((stops + 1))
  if [ "$stops" -ge 3 ]; then
    msg="OWNER ACTION: worker ran out of budget $stops times; waiting until $mark is deleted"
    echo "$msg" >"$mark"
    [ -n "${HELIOGRAPH_TASK_ID:-}" ] && br comments add "$HELIOGRAPH_TASK_ID" --actor dispatch --message "$msg" >/dev/null 2>&1
    while [ -e "$mark" ]; do sleep "${HELIOGRAPH_BUDGET_POLL_S:-30}"; done
    stops=0
  else
    wait_s=${HELIOGRAPH_BUDGET_WAIT_S:-1800}
    echo "waiting for budget until $(date -d "+$wait_s seconds" '+%F %T')" >"$mark"
    sleep "$wait_s"
    rm -f "$mark"
  fi
done
if [ "$spent" != 0 ]; then  # the ledger reads total_cost_usd: include the stopped attempts
  jq -c --argjson s "$spent" '.total_cost_usd = $s + (.total_cost_usd // 0)' "$result.part" >"$result.sum" &&
    mv -f "$result.sum" "$result.part"
fi
mv -f "$result.part" "$result"

tidy
cost=$(jq -r '.total_cost_usd // "?"' "$result" 2>/dev/null || echo "?")
{
  jq -r '.result // empty' "$result" 2>/dev/null || cat "$result"
  if [ -s "$errf" ]; then printf '\n--- stderr (%s) ---\n' "$errf"; tail -n 20 "$errf"; fi
  [ -n "$left" ] && printf '\n%s\n' "$left"
  printf '\n[worker exit %s, cost $%s]\n' "$rc" "$cost"
} >"$log.part"
mv -f "$log.part" "$log"
exit "$rc"
