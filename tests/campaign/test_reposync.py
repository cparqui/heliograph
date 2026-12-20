"""Campaign driver syncs repos at start / before stages / after the build gate; dirty parks transiently."""
from __future__ import annotations

import subprocess
from pathlib import Path

from campaign import reposync
from campaign.decisions import DecisionLog
from fake_beads import FakeBeads
from test_gitsync import advance, git, setup
from test_subgraph import Recorder, drive, epic, gate, mk, node


def syncs(cdir):
    return [e["summary"] for e in DecisionLog(cdir).entries() if e["type"] == "decision" and e["kind"] == "repo_sync"]


def world(tmp_path):
    meta = tmp_path / "meta"
    meta.mkdir()
    seed, clone = setup(tmp_path / "w")
    clone.rename(meta / "proj")
    return meta, seed, meta / "proj"


def run(meta, b, rec, items, **over):
    cdir = mk(meta, items)
    return cdir, drive(cdir, b, rec, **over)


def test_clean_repo_is_fast_forwarded_before_stage(tmp_path):
    meta, seed, proj = world(tmp_path)
    advance(seed)
    b = FakeBeads()
    epic(b, "A", extra=["repo:proj"])
    rec = Recorder()
    cdir, st = run(meta, b, rec, [node("A", "build")])
    assert st["items"]["A"]["status"] == "done"
    assert git(proj, "rev-parse", "HEAD") == git(seed, "rev-parse", "HEAD")
    assert any(s.startswith("repo_sync proj updated") for s in syncs(cdir))


def test_dirty_repo_parks_transiently_with_plain_reason_and_retries(tmp_path):
    meta, seed, proj = world(tmp_path)
    advance(seed)
    (proj / "a").write_text("edit")
    b = FakeBeads()
    epic(b, "A", extra=["repo:proj"])
    rec = Recorder()
    cdir = mk(meta, [node("A", "build")])
    st = drive(cdir, b, rec, retry={"transient": {"backoff_min": [1], "max": 1}})
    item = st["items"]["A"]
    assert rec.ran == [] and item["status"] in ("parked", "stopped") and item["kind"] == "transient"
    assert item["reason"] == "amoeba-agent has local changes, so it was not updated; commit or stash them"
    assert (proj / "a").read_text() == "edit"
    assert any("repo_sync proj dirty" in s for s in syncs(cdir))


def test_offline_is_only_logged(tmp_path):
    meta, seed, proj = world(tmp_path)
    git(proj, "remote", "set-url", "origin", str(tmp_path / "nope.git"))
    b = FakeBeads()
    epic(b, "A", extra=["repo:proj"])
    rec = Recorder()
    cdir, st = run(meta, b, rec, [node("A", "build")])
    assert rec.ran == ["A"] and any("repo_sync proj offline" in s for s in syncs(cdir))


def test_disabled_sync_does_nothing(tmp_path):
    meta, seed, proj = world(tmp_path)
    advance(seed)
    b = FakeBeads()
    epic(b, "A", extra=["repo:proj"])
    cdir, st = run(meta, b, Recorder(), [node("A", "build")], sync={"enabled": False})
    assert syncs(cdir) == [] and not (proj / "b").exists()


def test_repos_config_synced_at_start_but_dirty_one_not_needed_does_not_park(tmp_path):
    meta, seed, proj = world(tmp_path)
    other = meta / "other"
    subprocess.run(["git", "clone", "-q", str(seed.parent / "origin.git"), str(other)], check=True)
    (other / "a").write_text("edit")
    advance(seed)
    b = FakeBeads()
    epic(b, "A", extra=["repo:proj"])
    cdir, st = run(meta, b, Recorder(), [node("A", "build")], repos=["other"])
    assert st["items"]["A"]["status"] == "done"
    assert any("repo_sync other dirty" in s for s in syncs(cdir))


def test_closed_build_gate_syncs_repo(tmp_path):
    meta, seed, proj = world(tmp_path)
    b = FakeBeads()
    epic(b, "A", extra=["repo:proj"])
    gate(b, "G", labels=["gate:build-to-deploy", "repo:proj"])
    items = [node("A", "build"), node("A#g", "gate", ["A"], epic="A", of="A")]

    def h(e, ctx):
        from campaign.types import Result
        return Result("done", "ok", awaiting="G")
    cdir = mk(meta, items)
    advance(seed)                                # the "merge" happens before the gate is closed
    b.close("G", "approved: merged")
    drive(cdir, b, Recorder({"A": h}))
    assert git(proj, "rev-parse", "HEAD") == git(seed, "rev-parse", "HEAD")


def test_park_reason_constant():
    assert reposync.PARK_REASON == "amoeba-agent has local changes, so it was not updated; commit or stash them"
