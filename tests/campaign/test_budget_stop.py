import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))

from usage import step_floor_usd  # noqa: E402


def test_step_floor_learns_from_spend_with_model_floor():
    calls = [{"step": "plan", "model": "opus", "usd_est": v} for v in (2.0, 3.0, 4.0)]
    assert step_floor_usd(calls, "plan", "opus") == 3.0
    assert step_floor_usd([], "plan", "opus") == 1.5
    assert step_floor_usd([], "plan", "haiku") == 0.0
