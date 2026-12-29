import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "heliograph" / "lib"
sys.path.insert(0, str(LIB))

import ops  # noqa: E402
from ops import campaigns, gates, parks  # noqa: E402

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


def test_every_verb_reports_in_dry_run(tmp_path, monkeypatch):
    monkeypatch.setenv(ops.ENV, "1")
    writes = []

    def br(*a, **k):
        if a[0] == "show":
            return [G]
        writes.append(a)

    h = gates.gate_hash(G)
    merged = lambda a: '{"state": "MERGED"}'  # noqa: E731
    open_pr = lambda a: '{"state": "OPEN"}'  # noqa: E731
    results = [gates.approve(br, "g", h, "dashboard"), gates.approve(br, "g", h, "cli", gh=merged, pr=1),
               gates.revise(br, "g", h, "x"), gates.comment(br, "g", "me", "x"),
               campaigns.approve(writes.append, "c", "me"), campaigns.start(tmp_path, tmp_path, "c"),
               campaigns.pause(tmp_path, "x"), campaigns.resume(writes.append, "c"), campaigns.stop(writes.append, "c"),
               parks.retry(br, "e", "me"), parks.drop(br, "e", "me"), parks.answer(br, writes.append, "t", "me", "x")]
    assert all(r.ok and r.would for r in results)
    assert not writes and not list(tmp_path.iterdir())
    assert not gates.approve(br, "g", "00000000", "cli").ok          # stale
    assert not gates.revise(br, "g", "00000000", "x").ok
    assert not gates.approve(br, "g", h, "cli", gh=open_pr, pr=1).ok  # not merged
    assert not campaigns.approve(writes.append, "c", "me", root=tmp_path, h="00000000").ok
    assert gates.check_merged(merged, 1).ok


def test_a_list_of_prs_in_the_title_must_all_have_urls():
    from ops import gates
    g = {"title": "Merge PRs #7, #8, and #9", "description": "PR https://github.com/o/r/pull/7\n"
         "PR https://github.com/o/r/pull/8", "labels": []}
    assert gates.covered_prs(g) == [] and gates.gate_prs(g)[1] is False     # so nothing auto-approves it either
    g["title"] = "Merge PR #7, fixes issue #3"
    assert [n for _, n in gates.covered_prs(g)] == ["7", "8"]
