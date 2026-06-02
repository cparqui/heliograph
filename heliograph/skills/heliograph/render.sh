#!/usr/bin/env bash
# render.sh — render a single template file with {project-name} and {prefix} substitutions.
# Usage: render.sh --src=<template> --dst=<output> --project-name=<name> --prefix=<prefix> [--mode=<chmod>] [--dry-run]
#
# Substitutions performed (all literal string replacement):
#   {{project_name}}  -> --project-name
#   {{prefix}}        -> --prefix
#   {{prefix_upper}}  -> uppercase prefix
#
# If --dry-run, prints the rendered content to stdout instead of writing.
# If destination exists and content differs, prints a unified diff to stderr and exits 3
#   (caller is responsible for prompting the user to overwrite).

set -euo pipefail

SRC=""
DST=""
PROJECT_NAME=""
PREFIX=""
MODE=""
DRY_RUN=false

for arg in "$@"; do
  case "$arg" in
    --src=*) SRC="${arg#--src=}" ;;
    --dst=*) DST="${arg#--dst=}" ;;
    --project-name=*) PROJECT_NAME="${arg#--project-name=}" ;;
    --prefix=*) PREFIX="${arg#--prefix=}" ;;
    --mode=*) MODE="${arg#--mode=}" ;;
    --dry-run) DRY_RUN=true ;;
    *) echo "render.sh: unknown arg: $arg" >&2; exit 2 ;;
  esac
done

[[ -f "$SRC" ]] || { echo "render.sh: source template not found: $SRC" >&2; exit 2; }
[[ -n "$DST" ]] || { echo "render.sh: --dst required" >&2; exit 2; }
[[ -n "$PROJECT_NAME" ]] || { echo "render.sh: --project-name required" >&2; exit 2; }
[[ -n "$PREFIX" ]] || { echo "render.sh: --prefix required" >&2; exit 2; }

PREFIX_UPPER=$(echo "$PREFIX" | tr '[:lower:]' '[:upper:]')
NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)

rendered=$(sed \
  -e "s|{{project_name}}|$PROJECT_NAME|g" \
  -e "s|{{prefix_upper}}|$PREFIX_UPPER|g" \
  -e "s|{{prefix}}|$PREFIX|g" \
  -e "s|{{now}}|$NOW|g" \
  "$SRC")

if $DRY_RUN; then
  echo "$rendered"
  exit 0
fi

# Compare against existing destination
if [[ -f "$DST" ]]; then
  if printf '%s\n' "$rendered" | diff -q - "$DST" >/dev/null 2>&1; then
    # No change. Idempotent no-op.
    exit 0
  fi
  echo "render.sh: destination exists and differs: $DST" >&2
  printf '%s\n' "$rendered" | diff -u "$DST" - >&2 || true
  exit 3
fi

mkdir -p "$(dirname "$DST")"
printf '%s\n' "$rendered" > "$DST"
if [[ -n "$MODE" ]]; then chmod "$MODE" "$DST"; fi
