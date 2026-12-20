"""Keep a project checkout current with its remote without ever risking local work.

sync_repo() fetches, then fast-forwards the checkout only when that is provably safe: it is on the default branch,
its working tree is clean and origin/<default> is a fast-forward of HEAD. Otherwise it changes nothing and says why.
It never forces, resets, stashes, switches branches or touches untracked files.

CLI (used by dispatch.sh):  python3 -m gitsync <repo-path>   -> prints "<status> <detail>"; exit 0 unless the path is no repo.
"""
from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

FETCH_TIMEOUT_S = 60


@dataclass
class SyncResult:
    status: str   # updated | current | offline | dirty | diverged | branch | detached | no-remote | error
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.status} {self.detail}".strip()


def _git(path: Path, *args: str, timeout: float | None = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=timeout,
                          env={**__import__("os").environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})


def default_branch(path: Path) -> str | None:
    """Name of origin's default branch (from origin/HEAD, else origin/main, else origin/master)."""
    p = _git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if p.returncode == 0 and p.stdout.strip().startswith("origin/"):
        return p.stdout.strip()[len("origin/"):]
    for cand in ("main", "master"):
        if _git(path, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{cand}").returncode == 0:
            return cand
    return None


def sync_repo(path: str | Path, default_branch_name: str | None = None) -> SyncResult:
    path = Path(path)
    if _git(path, "rev-parse", "--git-dir").returncode != 0:
        return SyncResult("error", f"{path} is not a git repository")
    if _git(path, "remote", "get-url", "origin").returncode != 0:
        return SyncResult("no-remote", "no origin remote")
    try:
        f = _git(path, "fetch", "origin", "--prune", timeout=FETCH_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return SyncResult("offline", "fetch timed out")
    if f.returncode != 0:
        return SyncResult("offline", (f.stderr.strip().splitlines() or ["fetch failed"])[-1])
    default = default_branch_name or default_branch(path)
    if not default:
        return SyncResult("error", "cannot tell the remote's default branch")
    remote = f"refs/remotes/origin/{default}"
    if _git(path, "rev-parse", "--verify", "--quiet", remote).returncode != 0:
        return SyncResult("error", f"origin/{default} does not exist")
    head = _git(path, "symbolic-ref", "--short", "-q", "HEAD")
    if head.returncode != 0:
        return SyncResult("detached", "HEAD is detached")
    cur = head.stdout.strip()
    if cur != default:
        return SyncResult("branch", f"on branch {cur}")
    st = _git(path, "status", "--porcelain", "--untracked-files=no")
    if st.stdout.strip():
        return SyncResult("dirty", "uncommitted changes in tracked files")
    if _git(path, "merge-base", "--is-ancestor", "HEAD", remote).returncode != 0:
        if _git(path, "merge-base", "--is-ancestor", remote, "HEAD").returncode == 0:
            return SyncResult("current", f"local {default} is ahead of origin")
        return SyncResult("diverged", f"local {default} and origin/{default} have diverged")
    if _git(path, "rev-parse", "HEAD").stdout == _git(path, "rev-parse", remote).stdout:
        return SyncResult("current", f"{default} is up to date")
    m = _git(path, "merge", "--ff-only", remote)
    if m.returncode != 0:
        return SyncResult("error", (m.stderr.strip().splitlines() or ["ff-only merge failed"])[-1])
    return SyncResult("updated", f"fast-forwarded {default} to {_git(path, 'rev-parse', '--short', 'HEAD').stdout.strip()}")


def fresh_start_ref(path: str | Path) -> str | None:
    """`origin/<default>` when the remote default branch exists and is strictly ahead of the local default branch."""
    path = Path(path)
    d = default_branch(path)
    if not d:
        return None
    remote = f"refs/remotes/origin/{d}"
    local = f"refs/heads/{d}"
    if _git(path, "rev-parse", "--verify", "--quiet", local).returncode != 0:
        return f"origin/{d}"
    if _git(path, "rev-parse", local).stdout == _git(path, "rev-parse", remote).stdout:
        return None
    # remote is ahead (or diverged): a branch cut from it never inherits unpushed or dirty local main state
    if _git(path, "merge-base", "--is-ancestor", local, remote).returncode == 0:
        return f"origin/{d}"
    return f"origin/{d}" if _git(path, "merge-base", "--is-ancestor", remote, local).returncode != 0 else None


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 2 and argv[0] == "--start-ref":
        print(fresh_start_ref(argv[1]) or "")
        return 0
    if len(argv) != 1:
        print("usage: python3 -m gitsync <repo-path> | --start-ref <repo-path>", file=sys.stderr)
        return 2
    r = sync_repo(argv[0])
    print(r)
    return 1 if r.status == "error" and "not a git" in r.detail else 0


if __name__ == "__main__":
    sys.exit(main())
