"""Suite-wide: keep tests off the machine-wide usage ledger (~/.heliograph/usage). Tests of the ledger pass
their own `Ledger(tmp_path / ...)` or set HELIOGRAPH_USAGE_DIR themselves."""
import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_shared_usage_ledger(monkeypatch):
    monkeypatch.setenv("HELIOGRAPH_USAGE_DIR", "off")


@pytest.fixture(autouse=True)
def _no_real_gh(monkeypatch):
    """Tests never ask the real GitHub: an open merge gate is checked for a merged PR by every driver and bot run."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "heliograph" / "lib"))
    from campaign import guide
    monkeypatch.setattr(guide, "default_gh", lambda args, cwd=None: None)


@pytest.fixture(autouse=True)
def _no_project_campaign_config(monkeypatch):
    """A shell (or campaign worker) that points HELIOGRAPH_CAMPAIGN_CONFIG at a project's config must not change what
    the tests see."""
    monkeypatch.delenv("HELIOGRAPH_CAMPAIGN_CONFIG", raising=False)
