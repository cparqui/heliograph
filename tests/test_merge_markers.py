"""pl-heliograph-2fwg round 7: merging main must not leave conflict markers behind."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


MARKER = re.compile(r"^(<{7}|>{7}) ", re.M)


def marked_files(root: Path) -> list[str]:
    """For a copy without .git (the sandbox): every text file under `root`, caches aside."""
    out = []
    for f in root.rglob("*"):
        parts = f.relative_to(root).parts
        if f.is_symlink() or not f.is_file() or {".git", "__pycache__", ".pytest_cache"} & set(parts):
            continue
        data = f.read_bytes()
        if b"\0" not in data and MARKER.search(data.decode("utf-8", "replace")):
            out.append(str(f.relative_to(root)))
    return out


def test_no_conflict_markers_in_tracked_files():
    # Only the opening and closing markers: a bare "=======" is a legitimate heading underline.
    # The pattern is written as a repeat count so that this file does not match itself.
    found = subprocess.run(
        ["git", "grep", "-nE", r"^(<{7}|>{7}) "], cwd=ROOT, capture_output=True, text=True
    )
    if found.returncode == 128:     # not a git checkout
        assert marked_files(ROOT) == []
        return
    assert found.returncode == 1, found.stdout + found.stderr


def test_the_scan_without_git_finds_a_marker(tmp_path):
    (tmp_path / "bad.py").write_text("x = 1\n" + "<" * 7 + " HEAD\n")
    (tmp_path / "fine.md").write_text("Title\n" + "=" * 7 + "\n")
    assert marked_files(tmp_path) == ["bad.py"]


def test_changelog_keeps_both_sides_of_the_round_12_merge():
    # pl-heliograph-2fwg round 12: main and the feature both added at the top of Unreleased.
    # Reads the whole file, so cutting a release does not break it.
    text = (ROOT / "CHANGELOG.md").read_text()
    assert "- dashboard: a local read-only web view" in text
    assert "- ops: the Telegram bot's owner actions moved to `lib/ops/`" in text
    assert "- campaign: the feature QA loop checks the result against the design" in text
