from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable

from . import STALE, Outcome, act, dry_run

log = logging.getLogger(__name__)
BUILD_GATE = "gate:build-to-deploy"
PR_URL_RE = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")


def gate_hash(g: dict) -> str:
    s = "\n".join(str(g.get(k) or "") for k in ("id", "title", "description", "updated_at"))
    return hashlib.sha256(s.encode()).hexdigest()[:8]


def is_stale(g: dict | None, h: str) -> bool:
    return not g or g.get("status") != "open" or gate_hash(g) != h


@contextlib.contextmanager
def locked(meta: str | Path | None):
    """Held around "is it still what was shown?" plus the change, by every front end of one project. Not reentrant.

    Minor choice: the lock file is in the temp directory (the front ends run on one machine), so taking it changes
    nothing in the project, in dry run or otherwise, and works when the project is on NFS. None: no lock.
    """
    if meta is None:
        yield
        return
    key = hashlib.sha256(str(Path(meta).resolve()).encode()).hexdigest()[:16]
    path = os.path.join(tempfile.gettempdir(), f"heliograph-gates-{os.getuid()}-{key}.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def merge_refusal(n: str | int, repo: str, state: str | None, mergeable: str | None = None) -> str | None:
    """Why a merge gate whose PR is in this state cannot be approved; None when merged."""
    if state == "MERGED":
        return None
    if state is None:
        return f"could not check whether PR #{n} is merged (gh unavailable)"
    if state == "CLOSED":
        return f"PR #{n} was closed without merging; request a revision instead"
    if mergeable == "CONFLICTING":
        return f"PR #{n} has merge conflicts; the integrator must be re-dispatched, do not merge it"
    return f"PR #{n} is still OPEN: merge it first on GitHub (`gh pr merge {n} -R {repo} --merge`)"


def current(br: Callable[..., Any], gid: str) -> dict | None:
    res = br("show", gid)
    return res[0] if isinstance(res, list) and res else res or None


def close(br: Callable[..., Any], gid: str, reason: str) -> Outcome:
    return act(f"br close {gid} --reason {reason!r}", lambda: br("close", gid, "--reason", reason, json=False))


def comment(br: Callable[..., Any], iid: str, actor: str, message: str) -> Outcome:
    # a leading "-" would be read as a flag
    said = [f"--message={message}"] if message.startswith("-") else ["--message", message]
    return act(f"br comments add {iid} --actor {actor} --message {message!r}",
               lambda: br("comments", "add", iid, "--actor", actor, *said, json=False))


def check_merged(gh: Callable[[list], str], pr: str | int, repo: str | None = None) -> Outcome:
    """A read, so it also runs in dry run."""
    out = gh(["pr", "view", str(pr), "--json", "state"] + (["-R", repo] if repo else []))
    state = str((json.loads(out or "{}") or {}).get("state") or "unknown")
    return Outcome(state == "MERGED", f"PR #{pr} is {state.lower()}")


def unmerged(gh: Callable[[list], str | None] | None, prs, strict: bool = True) -> tuple[Outcome | None, str]:
    """(refusal, warning) for the PRs behind a merge gate. A PR that `gh` cannot read refuses when `strict` (the
    dashboard); otherwise it only warns (the bot's behaviour)."""
    warning = ""
    for repo, n in prs:
        try:
            out = gh(["pr", "view", str(n), "--json", "state,mergeable"] + (["-R", repo] if repo else [])) if gh else None
            info = json.loads(out or "{}") or {}
            state, mergeable = info.get("state"), info.get("mergeable")
        except (ValueError, AttributeError):
            state = mergeable = None
        if state is None and not strict:
            warning = f"could not verify PR #{n} is merged (gh unavailable)."
            continue
        why = merge_refusal(n, repo, state, mergeable)
        if why:
            return Outcome(False, why, state=str(state or "unknown")), warning
    return None, warning


def approve(br: Callable[..., Any], gid: str, h: str, via: str, gh: Callable[[list], str] | None = None,
            pr: str | int | None = None, repo: str | None = None, *, prs=(), strict: bool = True,
            meta: str | Path | None = None, reason: str | None = None) -> Outcome:
    """The one way a front end approves a gate. For a gate:build-to-deploy gate pass `gh` and its PRs (`prs`, or
    `pr`/`repo` for one): it is only approved once they are merged. `meta` takes the project lock around the close
    (None when the caller already holds it). A close br refuses raises."""
    if is_stale(current(br, gid), h):
        return STALE
    refusal, warning = unmerged(gh, list(prs) or ([(repo, pr)] if pr is not None else []), strict)
    if refusal:
        return refusal
    with locked(meta):
        if is_stale(current(br, gid), h):      # changed or closed while GitHub was asked
            return STALE
        out = close(br, gid, reason or f"approved: via {via}")
    out.warning = warning
    return out


def revise(br: Callable[..., Any], gid: str, h: str, text: str, owner: str | None = None,
           note: str = "") -> Outcome:
    """Close the gate as `revise: <text>`. With `owner`, a gate br will not close (open blocker) gets that as a comment
    instead (with `note` after it), which the campaign reads too. The caller holds the lock."""
    g = current(br, gid)
    if is_stale(g, h):
        return STALE
    reason = f"revise: {text}"
    blocked = False
    if owner and dry_run():       # nothing is closed in a dry run, so ask what br would say
        from campaign import outcome
        blocked = bool(outcome.open_blockers(br, g))
    if not blocked:
        try:
            return close(br, gid, reason)
        except Exception:  # noqa: BLE001 - blocked gates cannot be closed
            if not owner:
                raise
    out = comment(br, gid, owner, reason + note)
    out.state = "blocked"
    return out


def covered_prs(g: dict) -> list[tuple[str, str]]:
    """(repo, number) of the PRs a merge gate covers: the URLs in its description/design and in `PR ... <url>` comment
    lines. Other mentions (bare "PR #N", links in discussion) are cross-references. Empty when that cannot be told:
    no URL, a PR number in the title with no URL, or fewer PRs than the gate has `repo:` labels."""
    texts = [g.get("description") or "", g.get("design") or ""]
    texts += [line for c in g.get("comments") or [] if isinstance(c, dict)
              for line in (c.get("text") or "").splitlines() if re.match(r"\s*PR\b", line)]
    prs = list(dict.fromkeys(m for t in texts for m in PR_URL_RE.findall(t)))
    titled = set(re.findall(r"\bPR\s*#(\d+)", g.get("title") or "", re.I))
    repos = sum(str(lb).startswith("repo:") for lb in g.get("labels") or [])
    return prs if titled <= {n for _, n in prs} and len(prs) >= repos else []


def merged_reason(prs) -> str:
    return "approved: merged PR " + ", ".join(f"https://github.com/{repo}/pull/{n}" for repo, n in prs)


def approve_merged(br: Callable[..., Any], gh: Callable[[list], str | None],
                   wanted: Callable[[dict], bool] = lambda g: True,
                   meta: str | Path | None = None) -> list[tuple[dict, str]]:
    """Close every open build/feature merge gate whose PRs are all merged, as `approved: merged PR <url>`.

    Only ever approves: an open or closed-unmerged PR (or one `gh` cannot read) leaves its gate as it is, and nothing
    is merged here. A gate br refuses to close (open blocker) is retried next time. Never raises.
    Returns (gate, close reason) for each gate closed.
    """
    try:
        res = br("list", "--type", "gate", "--status", "open", "--label", BUILD_GATE, "--limit", "0")
        listed = list((res.get("issues") if isinstance(res, dict) else res) or [])
    except Exception:  # noqa: BLE001
        log.warning("cannot list merge gates", exc_info=True)
        return []
    done: list[tuple[dict, str]] = []
    for row in listed:
        try:
            g = current(br, row["id"])
            if not g or g.get("status") != "open" or BUILD_GATE not in (g.get("labels") or []) or not wanted(g):
                continue
            prs = covered_prs(g)
            if not prs or not all(check_merged(gh, n, repo).ok for repo, n in prs):
                continue
            reason = merged_reason(prs)
            with locked(meta):
                if is_stale(current(br, g["id"]), gate_hash(g)):     # changed or answered while we asked GitHub
                    continue
                if not close(br, g["id"], reason).would:
                    done.append((g, reason))
        except Exception:  # noqa: BLE001
            log.warning("could not approve merge gate %s", row.get("id"), exc_info=True)
    return done
