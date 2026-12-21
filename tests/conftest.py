"""Suite-wide: keep tests off the machine-wide usage ledger (~/.heliograph/usage). Tests of the ledger pass
their own `Ledger(tmp_path / ...)` or set HELIOGRAPH_USAGE_DIR themselves."""
import pytest


@pytest.fixture(autouse=True)
def _no_shared_usage_ledger(monkeypatch):
    monkeypatch.setenv("HELIOGRAPH_USAGE_DIR", "off")
