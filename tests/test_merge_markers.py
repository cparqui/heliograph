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



def test_changelog_keeps_both_sides_of_the_round_12_merge():
    # pl-heliograph-2fwg round 12: main and the feature both added at the top of Unreleased.
    # Reads the whole file, so cutting a release does not break it.
    text = (ROOT / "CHANGELOG.md").read_text()
    assert "- dashboard: a local read-only web view" in text
    assert "- ops: the Telegram bot's owner actions moved to `lib/ops/`" in text
    assert "- campaign: the feature QA loop checks the result against the design" in text
