"""gitsync: bare origin + clones; never touches dirty, diverged or off-branch checkouts."""
from __future__ import annotations

import subprocess
from pathlib import Path

import gitsync


def git(path, *a):
    r = subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def commit(path, name, text="x"):
    (Path(path) / name).write_text(text)
    git(path, "add", name)
    git(path, "commit", "-m", f"add {name}")


def setup(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(origin), str(seed)], check=True, capture_output=True)
    git(seed, "checkout", "-b", "main")
    commit(seed, "a")
    git(seed, "push", "origin", "main")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", str(origin), str(clone)], check=True, capture_output=True)
    return seed, clone


def advance(seed, name="b"):
    commit(seed, name)
    git(seed, "push", "origin", "main")


def test_fast_forwards_clean_checkout(tmp_path):
    seed, clone = setup(tmp_path)
    advance(seed)
    r = gitsync.sync_repo(clone)
    assert r.status == "updated"
    assert (clone / "b").exists() and git(clone, "rev-parse", "HEAD") == git(seed, "rev-parse", "HEAD")
    assert gitsync.sync_repo(clone).status == "current"


def test_dirty_checkout_untouched(tmp_path):
    seed, clone = setup(tmp_path)
    advance(seed)
    (clone / "a").write_text("local edit")
    before = git(clone, "rev-parse", "HEAD")
    r = gitsync.sync_repo(clone)
    assert r.status == "dirty"
    assert git(clone, "rev-parse", "HEAD") == before and (clone / "a").read_text() == "local edit"


def test_untracked_files_do_not_block_and_survive(tmp_path):
    seed, clone = setup(tmp_path)
    advance(seed)
    (clone / "scratch.txt").write_text("mine")
    assert gitsync.sync_repo(clone).status == "updated"
    assert (clone / "scratch.txt").read_text() == "mine"


def test_other_branch_untouched(tmp_path):
    seed, clone = setup(tmp_path)
    advance(seed)
    git(clone, "checkout", "-b", "exp/e0")
    before = git(clone, "rev-parse", "main")
    r = gitsync.sync_repo(clone)
    assert r.status == "branch" and "exp/e0" in r.detail
    assert git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "exp/e0" and git(clone, "rev-parse", "main") == before


def test_detached_untouched(tmp_path):
    seed, clone = setup(tmp_path)
    git(clone, "checkout", "--detach")
    assert gitsync.sync_repo(clone).status == "detached"


def test_diverged_history_never_rewritten(tmp_path):
    seed, clone = setup(tmp_path)
    advance(seed)
    commit(clone, "local")
    mine = git(clone, "rev-parse", "HEAD")
    r = gitsync.sync_repo(clone)
    assert r.status == "diverged" and git(clone, "rev-parse", "HEAD") == mine


def test_local_ahead_is_left_alone(tmp_path):
    seed, clone = setup(tmp_path)
    commit(clone, "local")
    mine = git(clone, "rev-parse", "HEAD")
    assert gitsync.sync_repo(clone).status == "current" and git(clone, "rev-parse", "HEAD") == mine


def test_offline_is_not_an_error(tmp_path):
    seed, clone = setup(tmp_path)
    git(clone, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    assert gitsync.sync_repo(clone).status == "offline"


def test_start_ref_prefers_fresh_origin(tmp_path):
    seed, clone = setup(tmp_path)
    assert gitsync.fresh_start_ref(clone) is None            # up to date: local main is fine
    advance(seed)
    git(clone, "fetch", "origin")
    assert gitsync.fresh_start_ref(clone) == "origin/main"   # remote ahead
    (clone / "a").write_text("dirty")                         # dirty main: still cut from origin
    assert gitsync.fresh_start_ref(clone) == "origin/main"


def _dispatch_branch_cut(clone, epic):
    """What dispatch.sh does for a new epic branch."""
    sync = gitsync.sync_repo(clone)
    ref = gitsync.fresh_start_ref(clone) or "main"
    git(clone, "branch", epic, ref)
    return sync, ref


def test_dispatch_cuts_epic_branch_from_fresh_origin_even_when_main_is_dirty(tmp_path):
    seed, clone = setup(tmp_path)
    advance(seed)
    (clone / "a").write_text("dirty")
    sync, ref = _dispatch_branch_cut(clone, "epic/x")
    assert sync.status == "dirty" and ref == "origin/main"
    assert git(clone, "rev-parse", "epic/x") == git(seed, "rev-parse", "HEAD")


def test_dispatch_sh_uses_sync_and_start_ref():
    src = (Path(__file__).resolve().parents[2] / "heliograph/skills/dispatch/dispatch.sh").read_text()
    assert "gitsync" in src and "--start-ref" in src and 'branch --no-track "$EPIC_BRANCH" "$START_REF"' in src
