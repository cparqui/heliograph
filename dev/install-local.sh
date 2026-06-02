#!/usr/bin/env bash
# install-local.sh — file:// dev-loop helper for the heliograph plugin.
#
# Installs heliograph from THIS local clone (no GitHub round-trip) by adding the
# repo root as a local ("directory") marketplace, then installing the plugin
# from it. A directory marketplace serves the plugin straight from source, so
# edits are picked up on the next session (restart required to apply).
#
# Usage:
#   dev/install-local.sh                 # add local marketplace + install
#   dev/install-local.sh --reinstall     # refresh after local edits
#   dev/install-local.sh --uninstall     # remove plugin + local marketplace
#   dev/install-local.sh --validate      # validate both manifests only
#
# Notes:
#   - Marketplace name is "heliograph" (from .claude-plugin/marketplace.json).
#   - Plugin install target is "heliograph@heliograph" (plugin@marketplace).
#   - Restart your Claude Code session after install/reinstall to load the plugin.
set -euo pipefail

# Self-locate the repo root (the dir containing .claude-plugin/marketplace.json).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

MARKET="heliograph"               # marketplace.json -> name
PLUGIN="heliograph@heliograph"    # plugin@marketplace

[[ -f "$REPO_ROOT/.claude-plugin/marketplace.json" ]] || {
  echo "install-local.sh: marketplace.json not found at $REPO_ROOT/.claude-plugin/" >&2
  exit 1
}

validate() {
  echo "→ validating marketplace manifest ($REPO_ROOT)"
  claude plugin validate "$REPO_ROOT"
  echo "→ validating plugin manifest ($REPO_ROOT/heliograph)"
  claude plugin validate "$REPO_ROOT/heliograph"
  echo "✓ manifests valid"
}

add_market() {
  # Re-adding an existing marketplace is treated as an update by the CLI; tolerate it.
  echo "→ adding local marketplace: $REPO_ROOT"
  claude plugin marketplace add "$REPO_ROOT" || claude plugin marketplace update "$MARKET"
}

case "${1:-}" in
  --validate)
    validate
    ;;
  --uninstall)
    echo "→ uninstalling $PLUGIN"
    claude plugin uninstall "$PLUGIN" || true
    echo "→ removing marketplace $MARKET"
    claude plugin marketplace remove "$MARKET" || true
    echo "✓ uninstalled. Restart your session to fully unload."
    ;;
  --reinstall)
    validate
    echo "→ updating marketplace from source"
    claude plugin marketplace update "$MARKET"
    echo "→ reinstalling $PLUGIN"
    claude plugin uninstall "$PLUGIN" || true
    claude plugin install "$PLUGIN"
    echo "✓ reinstalled. Restart your Claude Code session to apply."
    ;;
  ""|--install)
    validate
    add_market
    echo "→ installing $PLUGIN"
    claude plugin install "$PLUGIN"
    echo "✓ installed from $REPO_ROOT. Restart your Claude Code session to load it."
    ;;
  -h|--help)
    sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    ;;
  *)
    echo "install-local.sh: unknown arg: $1 (try --help)" >&2
    exit 2
    ;;
esac
