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
# "PR #9", "PRs #7, #8, and #9", "PRs #7 (web) through #9": every number of such a list is a PR the title names.
# Minor choice: a number that is not joined to the list ("PR #7, fixes issue #3") is not taken for a PR.
_JOIN = r"(?:\s*(?:\([^)]*\)\s*)?(?:,|;|&|\+|/|-|\u2013|\b(?:and|or|plus|also|to|through)\b))*\s*"
TITLE_PRS = re.compile(r"\bPRs?\b\s*(#\d+(?:" + _JOIN + r"#\d+)*)", re.I)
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


def close(br: Callable[..., Any], gid: str, reason: str, force: bool = False) -> Outcome:
    flag = ["--force"] if force else []
    return act(" ".join([f"br close {gid} --reason {reason!r}", *flag]),
               lambda: br("close", gid, "--reason", reason, *flag, json=False))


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
            return Outcome(False, why, state=str(state or "unknown"), pr=str(n)), warning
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
        g = current(br, gid)
        if is_stale(g, h):      # changed or closed while GitHub was asked
            return STALE
        from campaign import outcome
        out = close(br, gid, reason or f"approved: via {via}", force=bool(outcome.deferred_blockers(br, g)))
    out.warning = warning
    return out


def revise(br: Callable[..., Any], gid: str, h: str, text: str, owner: str | None = None,
           note: str = "") -> Outcome:
    """Close the gate as `revise: <text>` plus `note`. With `owner`, a gate br will not close gets that as a comment
    instead, which the campaign reads too; the outcome's state is then `blocked` (the gate has an open blocker) or
    `unclosed` (the close failed for another reason, given in the message). The caller holds the lock."""
    g = current(br, gid)
    if is_stale(g, h):
        return STALE
    reason = f"revise: {text}{note}"
    failed = ""
    if not (owner and dry_run() and _blockers(br, g)):   # nothing is closed in a dry run, so ask what br would say
        try:
            return close(br, gid, reason)
        except Exception as e:  # noqa: BLE001 - blocked gates cannot be closed
            if not owner:
                raise
            failed = str(e)
    # Minor choice: the text is kept as a comment whatever stopped the close, so it is never lost (and the bot, which
    # does not look at the outcome, behaves as before). If the blockers cannot be read, the gate is not called blocked.
    try:
        blocked = not failed or bool(_blockers(br, g))
    except Exception:  # noqa: BLE001
        log.warning("cannot read the blockers of %s", gid, exc_info=True)
        blocked = False
    out = comment(br, gid, owner, reason)
    out.state = "blocked" if blocked else "unclosed"
    if not blocked:
        out.message = failed
    return out


def _blockers(br: Callable[..., Any], g: dict) -> list[str]:
    from campaign import outcome
    return outcome.open_blockers(br, g)


def shown_hash(g: dict, docs: list, note: str, kids: list) -> str:
    """The hash on a gate's button: the gate (the bot's hash) plus the documents and child epics on its card."""
    seen = json.dumps([gate_hash(g), [(d.name, d.text) for d in docs], note,
                       [(x.get("id"), x.get("title")) for x in kids]])
    return hashlib.sha256(seen.encode()).hexdigest()[:8]


def listed_prs(g: dict) -> list[tuple[str, str]]:
    """(repo, number) of the URLs in a gate's description/design and in its `PR ... <url>` comment lines. Other
    mentions (bare "PR #N", links in discussion) are cross-references."""
    texts = [g.get("description") or "", g.get("design") or ""]
    texts += [line for c in g.get("comments") or [] if isinstance(c, dict)
              for line in (c.get("text") or "").splitlines() if re.match(r"\s*PR\b", line)]
    return list(dict.fromkeys(m for t in texts for m in PR_URL_RE.findall(t)))


def _all_known(g: dict, prs: list) -> bool:
    """False when a PR number in the title has no URL, or there are fewer PRs than the gate has `repo:` labels."""
    titled = {n for m in TITLE_PRS.findall(g.get("title") or "") for n in re.findall(r"#(\d+)", m)}
    repos = sum(str(lb).startswith("repo:") for lb in g.get("labels") or [])
    return bool(prs) and titled <= {n for _, n in prs} and len(prs) >= repos


def covered_prs(g: dict) -> list[tuple[str, str]]:
    """The PRs a merge gate covers (`listed_prs`); empty when that cannot be told."""
    prs = listed_prs(g)
    return prs if _all_known(g, prs) else []


def gate_prs(g: dict, hint: str | None = None) -> tuple[list[tuple[str, str]], bool]:
    """The PR selection for the merge check of a press, for every front end: (the PRs to check, whether they are all
    of them). `hint` is what the campaign recorded for this gate. When the listed PRs are not the whole set, every PR
    URL anywhere on the gate is taken."""
    prs = covered_prs(g)
    recorded = PR_URL_RE.search(hint or "")
    if not prs:
        texts = [g.get("description") or "", g.get("design") or ""]
        texts += [c.get("text") or "" for c in g.get("comments") or [] if isinstance(c, dict)]
        named = {m for t in texts for m in PR_URL_RE.findall(t)}
        prs = sorted(named | ({recorded.groups()} if recorded else set()))
    elif recorded and recorded.groups() not in prs:
        prs = [*prs, recorded.groups()]
    return prs, _all_known(g, prs)


def recorded_pr(root: Path, gid: str) -> str | None:
    """The `pr:` artifact a campaign recorded beside this gate."""
    from campaign import store
    hint = None
    for cid in store.list_ids(root) if root.is_dir() else []:
        try:
            for rec in store.load_state(root / cid)["items"].values():
                arts = rec.get("artifacts") or []
                if f"gate:{gid}" in arts:
                    hint = next((a[3:] for a in arts if a.startswith("pr:")), hint)
        except Exception:  # noqa: BLE001 - one unreadable campaign must not hide the others
            continue
    return hint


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


BRANCH_EPIC = re.compile(r"\bepic/([\w-]+(?:\.[\w-]+)*)")


def _listing(br: Callable[..., Any], *args: str) -> list[dict]:
    res = br("list", *args, "--limit", "0")
    return list((res.get("issues") if isinstance(res, dict) else res) or [])


def _is_integrate_task(t: dict, meta: str | Path | None) -> bool:
    if "role:integrator" in (t.get("labels") or []):
        return True
    if meta is None or not t.get("assignee"):
        return False
    from campaign.handlers.build import _roles_of
    return "integrator" in _roles_of(Path(meta), t["assignee"])


def close_merged_epics(br: Callable[..., Any], gh: Callable[[list], str | None],
                       wanted: Callable[[dict], bool] = lambda g: True,
                       meta: str | Path | None = None, actor: str = "campaign") -> list[tuple[dict, str]]:
    """Close each open `kind:build` or `kind:feature` epic, and its integrate task (a feature's final integration),
    whose merge gate is `approved` with all PRs merged.

    However the gate was approved. An epic with another open merge gate, or other open work under it, stays open, as
    does one br refuses to close (retried next time). An epic is closed at most once per gate, so the owner can
    reopen it. Never raises. Returns (gate, epic id) for each epic closed.
    """
    try:
        epics = {e["id"] for e in _listing(br, "--type", "epic")
                 if e.get("status") != "closed" and {"kind:build", "kind:feature"} & set(e.get("labels") or [])}
        rows = _listing(br, "--type", "gate", "--status", "closed", "--label", BUILD_GATE) if epics else []
    except Exception:  # noqa: BLE001
        log.warning("cannot list epics and merge gates", exc_info=True)
        return []
    done: list[tuple[dict, str]] = []
    for row in rows:
        try:
            named = set(BRANCH_EPIC.findall(f"{row.get('title') or ''} {row.get('description') or ''}"))
            if not epics & (named | {row["id"].rsplit(".", 1)[0]}):
                continue            # cheap: nothing else is read for the gates of epics long closed
            epic = _close_epic_of(br, gh, row["id"], epics, named, wanted, meta, actor)
            if epic:
                done.append((row, epic))
                epics.discard(epic)
        except Exception:  # noqa: BLE001
            log.warning("could not close the epic of merge gate %s", row.get("id"), exc_info=True)
    return done


def _close_epic_of(br, gh, gid, epics, named, wanted, meta, actor) -> str | None:
    g = current(br, gid)
    if not g or g.get("status") != "closed" or BUILD_GATE not in (g.get("labels") or []) or not wanted(g) \
            or not str(g.get("close_reason") or "").strip().lower().startswith("approved"):
        return None
    parent = g.get("parent") or next((d["id"] for d in g.get("dependencies") or []
                                      if d.get("dependency_type") == "parent-child"), None)
    # a gate with no parent names its epic by its branch
    epic_id = parent or (next(iter(named & epics)) if len(named & epics) == 1 else None)
    if epic_id not in epics:
        return None
    epic = current(br, epic_id)
    marker = f"merged gate {gid}:"
    if not epic or any(marker in (c.get("text") or "") for c in epic.get("comments") or []):
        return None
    tasks = []
    for d in epic.get("dependents") or []:
        if d.get("dependency_type") != "parent-child" or d.get("status") == "closed":
            continue
        t = current(br, d["id"]) or {}
        if t.get("issue_type") in ("gate", "epic") or not _is_integrate_task(t, meta):
            return None             # another merge gate or other work is still open
        tasks.append(d["id"])
    prs = covered_prs(g)
    if not prs or not all(check_merged(gh, n, repo).ok for repo, n in prs):
        return None
    why = f"{marker} all its pull requests are merged"
    with locked(meta):
        for iid in [*tasks, epic_id]:
            if act(f"br close {iid}", lambda i=iid: br("close", i, "--reason", why, "--actor", actor, json=False)).would:
                return None         # dry run
            if (current(br, iid) or {}).get("status") != "closed":
                raise RuntimeError(f"br would not close {iid}")
        comment(br, epic_id, actor, f"campaign: closed, {why}")
    return epic_id
