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

${reap[@]+"${reap[@]}"} claude -p "$@" --output-format json >"$result.part" 2>"$errf"
rc=$?
mv -f "$result.part" "$result"

cost=$(jq -r '.total_cost_usd // "?"' "$result" 2>/dev/null || echo "?")
{
  jq -r '.result // empty' "$result" 2>/dev/null || cat "$result"
  if [ -s "$errf" ]; then printf '\n--- stderr (%s) ---\n' "$errf"; tail -n 20 "$errf"; fi
  printf '\n[worker exit %s, cost $%s]\n' "$rc" "$cost"
} >"$log.part"
mv -f "$log.part" "$log"
exit "$rc"
