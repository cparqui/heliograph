#!/usr/bin/env bash
# campaign.sh — heliograph campaign driver CLI (pull | approve | run | tick | report | status | pause | resume | stop).
# Runs from the project root (or set HELIOGRAPH_META_REPO). Needs python3 with PyYAML.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONPATH="$SCRIPT_DIR/../../lib${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m campaign "$@"
