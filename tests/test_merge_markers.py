"""pl-heliograph-2fwg round 7: merging main must not leave conflict markers behind."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_conflict_markers_in_tracked_files():
    # Only the opening and closing markers: a bare "=======" is a legitimate heading underline.
    # The pattern is written as a repeat count so that this file does not match itself.
    found = subprocess.run(
        ["git", "grep", "-nE", r"^(<{7}|>{7}) "], cwd=ROOT, capture_output=True, text=True
    )
    assert found.returncode == 1, found.stdout + found.stderr


def test_changelog_keeps_both_sides_of_the_round_8_merge():
    # pl-heliograph-2fwg.11.1: the feature line and main both added to the top of the changelog.
    # Checked against the whole file, so that cutting a release does not break this test.
    text = (ROOT / "CHANGELOG.md").read_text()
    for entry in ("- dashboard:", "- ops:", "- sandbox: default-deny network allow list", "- usage: one rule"):
        assert entry in text, entry
