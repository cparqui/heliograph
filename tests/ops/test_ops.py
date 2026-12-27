import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "heliograph" / "lib"
sys.path.insert(0, str(LIB))

import ops  # noqa: E402
from ops import campaigns, gates  # noqa: E402

G = {"id": "g", "title": "t", "status": "open"}


def test_stale_hash():
    h = gates.gate_hash(G)
    assert not gates.is_stale(G, h)
    assert gates.is_stale({**G, "title": "changed"}, h)
    assert gates.is_stale({**G, "status": "closed"}, h)


def test_dry_run_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv(ops.ENV, "1")
    calls = []
    gates.close(lambda *a, **k: calls.append(a), "g", "approved: x")
    campaigns.approve(calls.append, "c", "me")
    campaigns.pause(tmp_path, "x")
    assert not calls and not list(tmp_path.iterdir())


def test_no_upward_imports():
    for f in (LIB / "ops").glob("*.py"):
        assert not any(w in line for line in f.read_text().splitlines() if line.startswith(("import ", "from "))
                       for w in ("channels", "dashboard")), f
