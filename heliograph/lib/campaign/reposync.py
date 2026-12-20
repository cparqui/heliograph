"""Campaign-side use of gitsync: which repos a stage needs, syncing them, and the park reason for a blocked one."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import gitsync

BLOCKING = ("dirty", "diverged")
PARK_REASON = "amoeba-agent has local changes, so it was not updated; commit or stash them"


def repo_path(meta_repo: Path, name: str) -> Path | None:
    p = Path(name).expanduser()
    if p.is_absolute():
        return p if p.is_dir() else None
    for cand in (Path(meta_repo) / name, Path(meta_repo).parent / name):
        if (cand / ".git").exists():
            return cand
    return None


def epic_repo(epic: dict) -> str | None:
    return next((lb.split(":", 1)[1] for lb in epic.get("labels") or [] if lb.startswith("repo:")), None)


def enabled(cfg: dict) -> bool:
    return bool((cfg.get("sync") or {}).get("enabled", True))


def sync_repos(meta_repo: Path, names: list[str], log: Callable[..., Any],
               sync: Callable[[Path], gitsync.SyncResult] = gitsync.sync_repo) -> dict[str, gitsync.SyncResult]:
    """Sync each named repo once; log `repo_sync <repo> <status>` per repo. Never raises."""
    out: dict[str, gitsync.SyncResult] = {}
    for name in dict.fromkeys(names):
        path = repo_path(meta_repo, name)
        if path is None:
            continue
        try:
            res = sync(path)
        except Exception as exc:  # noqa: BLE001 - syncing must never stop a campaign
            res = gitsync.SyncResult("error", str(exc))
        out[name] = res
        log("repo_sync", f"repo_sync {name} {res.status}", res.detail)
    return out


def blocked(results: dict[str, gitsync.SyncResult], needed: list[str]) -> str | None:
    """The name of a needed repo whose sync result means the owner must act, else None."""
    return next((n for n in needed if n in results and results[n].status in BLOCKING), None)
