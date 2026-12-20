import sys
from pathlib import Path

# make `lib.campaign` importable as top-level package `campaign`
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))


import pytest


@pytest.fixture(autouse=True)
def _no_real_usage_probe(monkeypatch):
    """Campaign tests must never spawn `claude`; a roomy fake reading stands in unless a test injects a probe."""
    import usage
    monkeypatch.setattr(usage, "claude_probe", lambda: {
        "five_hour": {"utilization": 0.0, "resetsAt": 1e12}, "seven_day": {"utilization": 0.0, "resetsAt": 1e12}})
