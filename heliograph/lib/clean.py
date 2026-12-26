"""No agent or run leaves a checkout dirty.

`with guard(repos, label, report):` notes each checkout first; afterwards (success, failure or timeout) anything
modified or untracked is committed to a local `rescue/...` branch and the checkout is restored. Nothing is discarded:
a path is only removed once its content is in the rescue commit. Ignored files are left alone. While another guarded
step is live in the same checkout, the cleanup is left to the last one to finish.

CLI (for shell wrappers): `clean.py snapshot STATE REPO...`, then `clean.py restore STATE LABEL` (prints reports).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Callable, Iterator

PROTECTED = ("main", "master")
CONTROL = ("driver.pid", "PAUSE", "STOP")  # live control files of the series driver: never moved
LOG_ENV = "HELIOGRAPH_CLEAN_LOG"  # reports are also appended here (JSON lines), for the campaign log


def _git(repo: Path, *args: str, env: dict | None = None, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="surrogateescape",
                       env={**os.environ, **env} if env else None)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {p.stderr.strip()[:300]}")
    return p.stdout if p.returncode == 0 else ""


def _status(repo: Path) -> dict[str, str]:
    """{path: XY} of everything modified or untracked; ignored files are not listed."""
    fields = iter(_git(repo, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames").split("\0"))
    return {f[3:]: f[:2] for f in fields if f and os.path.basename(f[3:]) not in CONTROL}


def _content(repo: Path, path: str) -> str:
    p = repo / path
    if p.is_symlink():
        return f"link:{os.readlink(p)}"
    return _git(repo, "hash-object", "--", path, check=False).strip() if p.is_file() else ""


def _branch(repo: Path) -> str:
    return _git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()


def _markers(repo: Path) -> Path:
    return Path(_git(repo, "rev-parse", "--absolute-git-dir").strip()) / "heliograph-steps"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


def snapshot(repo: Path, pid: int | None = None) -> dict | None:
    """What the checkout looks like before a step; None if `repo` is not a git checkout."""
    repo = Path(repo)
    top = _git(repo, "rev-parse", "--show-toplevel", check=False).strip() if repo.is_dir() else ""
    if not top:
        return None
    repo = Path(top)
    marks = _markers(repo)
    marks.mkdir(exist_ok=True)
    mark = marks / f"{pid or os.getpid()}-{uuid.uuid4().hex[:8]}"
    mark.touch()
    return {"repo": str(repo), "branch": _branch(repo), "mark": str(mark),
            "dirty": {p: _content(repo, p) for p in _status(repo)}}


def _lineage(pid: int) -> set[int]:
    """`pid` and its ancestors: they are waiting for this step, so their markers do not count."""
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return seen


def _others_live(mark: Path) -> bool:
    live = False
    mine = _lineage(int(mark.name.split("-")[0]))
    for m in mark.parent.glob("*"):
        if m == mark:
            continue
        pid = int(m.name.split("-")[0])
        if pid in mine:
            continue
        if _alive(pid):
            live = True
        else:
            m.unlink(missing_ok=True)
    return live


def _rescue(repo: Path, label: str) -> str:
    """Commit the index and the working tree on a new local branch without touching the checkout."""
    head = _git(repo, "rev-parse", "HEAD").strip()
    name = f"rescue/{re.sub(r'[^A-Za-z0-9_-]+', '-', label).strip('-')}-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:4]}"
    msg = f"rescue: uncommitted files left after {label}"
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        real = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        if real.exists():
            shutil.copy2(real, index)
        env = {"GIT_INDEX_FILE": str(index)}
        parent = head
        staged = _git(repo, "write-tree", env=env, check=False).strip()  # empty during a conflict
        if staged and staged != _git(repo, "rev-parse", "HEAD^{tree}").strip():  # partly staged content
            parent = _git(repo, "commit-tree", staged, "-p", head, "-m", f"{msg} (staged)").strip()
        _git(repo, "add", "-A", env=env)
        tree = _git(repo, "write-tree", env=env).strip()
        commit = _git(repo, "commit-tree", tree, "-p", parent, "-m", msg).strip()
    _git(repo, "update-ref", f"refs/heads/{name}", commit)
    return name


def _commit_own(repo: Path, own: tuple[str, ...], label: str) -> None:
    """Commit the workflow's own files where they belong, never on main/master."""
    paths = [p for p in _status(repo) if any(p == o or p.startswith(o.rstrip("/") + "/") for o in own)]
    if paths and _branch(repo) not in ("", *PROTECTED):
        _git(repo, "add", "-A", "--", *paths)
        _git(repo, "commit", "-q", "-m", f"workflow: save files of {label}", "--", *paths)


def restore(before: dict, label: str, own: tuple[str, ...] = ()) -> str | None:
    """Rescue leftovers, put the checkout back and record the report (see `LOG_ENV`)."""
    msg = _restore(before, label, own)
    if msg and os.environ.get(LOG_ENV):
        with contextlib.suppress(OSError), open(os.environ[LOG_ENV], "a") as fh:
            fh.write(json.dumps({"label": label, "what": msg}) + "\n")
    return msg


def _restore(before: dict, label: str, own: tuple[str, ...]) -> str | None:
    """Rescue leftovers and put the checkout back. Returns a plain-words report, or None if there was nothing."""
    repo, mark = Path(before["repo"]), Path(before["mark"])
    try:
        if _others_live(mark):
            return None
        _commit_own(repo, own, label)
        left = _status(repo)
        was, now = before["branch"], _branch(repo)
        notes = []
        if left:
            old = sorted(p for p, h in before["dirty"].items() if p in left and _content(repo, p) == h)
            new = sorted(set(left) - set(old))
            name = _rescue(repo, label)
            nested = sorted(p for p in left if p.endswith("/"))  # another git repo: a commit cannot hold its files
            _git(repo, "reset", "-q", "--hard", "HEAD")
            for p, xy in left.items():
                if xy == "??" and p not in nested:
                    (repo / p).unlink(missing_ok=True)
                    for d in (repo / p).parents:
                        if d == repo or any(d.iterdir()):
                            break
                        d.rmdir()
            notes.append(f"Uncommitted files in {repo} after {label} are saved on the local branch {name} "
                         "(not pushed), and the checkout was restored.")
            if new:
                notes.append(f"Left by this step: {', '.join(new)}.")
            if old:
                notes.append(f"Already uncommitted before this step: {', '.join(old)}.")
            if nested:
                notes.append(f"NOT saved or removed (separate git repositories): {', '.join(nested)}.")
        if was and now != was:
            _git(repo, "checkout", "-q", was)
            notes.append(f"{repo} was left on {now or 'a detached commit'} after {label}; switched back to {was}.")
        return " ".join(notes) or None
    except (OSError, RuntimeError) as exc:
        return (f"OWNER ACTION: could not clean {repo} after {label}: {exc}. Nothing was discarded; "
                "please check it by hand.")
    finally:
        mark.unlink(missing_ok=True)


@contextlib.contextmanager
def guard(repos: list, label: str, report: Callable[[str], object], own: tuple[str, ...] = (),
          switch_back: bool = True) -> Iterator[None]:
    """Guard a step that may write to `repos`. Never raises on its own account. `switch_back=False` for steps
    that are meant to leave the checkout on another branch."""
    befores = []
    for r in repos:
        try:
            befores.append(snapshot(Path(r)))
        except (OSError, RuntimeError) as exc:
            report(f"could not check {r} before {label}: {exc}")
    try:
        yield
    finally:
        for b in filter(None, befores):
            if not switch_back:
                b["branch"] = ""
            msg = restore(b, label, own)
            if msg:
                report(msg)


def main(argv: list[str]) -> int:
    cmd, state = argv[0], Path(argv[1])
    if cmd == "snapshot":  # the marker belongs to the calling shell, which outlives this process
        snaps = [snapshot(Path(r), pid=os.getppid()) for r in argv[2:]]
        state.write_text(json.dumps([s for s in snaps if s]))
    else:
        for b in json.loads(state.read_text()):
            msg = restore(b, argv[2])
            if msg:
                print(msg)
        state.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
