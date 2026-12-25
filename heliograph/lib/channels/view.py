"""`View` for gates: read the deliverable behind a gate without leaving the chat.

* gate:plan   -> the plan document named in the gate description (meta repo) + the child epics.
* gate:charter-> goals.yaml, the charter README/notes and the scorer from the lab branch `charter/<series>`
                 (read with git), plus `git diff --stat` of the branch against main.
* gate:build-to-deploy -> PR link + PR title (the bridge adds the link).

Safety: only files inside the meta repo (plan) or from the charter branch of the lab repo (charter) are read, and from
the charter only an allowlist of names. Held-out data under `protected/` (gold sets, hashes, ...) is never sent: of
`protected/` only the scorer script itself is allowed.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .base import MAX_TEXT

GitFn = Callable[[Path, list[str]], "str | None"]
PLAN_PATH_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*designs/[\w.-]+/[\w.-]+-plan\.md)\b")
TASK_BRANCH_RE = re.compile(r"agent-[\w.-]+/task-[\w.-]+")
CHARTER_RE = re.compile(r"charter/([\w.-]+)")
CHARTER_NAMES = re.compile(r"(?i)^(goals\.ya?ml|(?:charter|readme|notes)[\w.-]*\.(?:md|txt)|score[\w.-]*\.py)$")
DATA_SUFFIXES = {".json", ".jsonl", ".csv", ".tsv", ".parquet", ".pkl", ".npy", ".npz", ".db", ".sqlite", ".bin", ".gz", ".zip"}


@dataclass
class Doc:
    name: str
    text: str


class ViewError(RuntimeError):
    """Plain-words reason the deliverable cannot be shown."""


def default_git(repo: Path, args: list[str]) -> str | None:
    try:
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def split_lines(text: str, limit: int = MAX_TEXT) -> list[str]:
    """Split on line breaks into chunks <= limit, losing nothing: ''.join(chunks) == text (a line longer than limit is cut)."""
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) > limit:
            chunks.append(cur)
            cur = ""
        cur += line
    return chunks + [cur] if cur else chunks


def split_text(text: str, limit: int = MAX_TEXT) -> list[str]:
    """Split at paragraph boundaries into chunks <= limit (a single over-long paragraph is cut at line, then hard)."""
    chunks, cur = [], ""
    for para in re.split(r"\n\s*\n", text.strip("\n")):
        pieces = [para]
        if len(para) > limit:
            pieces, buf = [], ""
            for line in para.splitlines(keepends=True):
                while len(line) > limit:
                    if buf:
                        pieces.append(buf)
                        buf = ""
                    pieces.append(line[:limit])
                    line = line[limit:]
                if len(buf) + len(line) > limit:
                    pieces.append(buf)
                    buf = ""
                buf += line
            if buf:
                pieces.append(buf)
        for piece in pieces:
            if cur and len(cur) + 2 + len(piece) > limit:
                chunks.append(cur)
                cur = ""
            cur = f"{cur}\n\n{piece}" if cur else piece
    if cur:
        chunks.append(cur)
    return chunks or [""]


def inside(root: Path, rel: str) -> Path:
    """`root/rel` resolved; ViewError when it escapes root (absolute path, `..`, symlink out)."""
    root = Path(root).resolve()
    p = (root / rel).resolve()
    if rel.startswith(("/", "~")) or not (p == root or root in p.parents):
        raise ViewError(f"refusing {rel}: outside {root.name}")
    return p


def gate_text(g: dict) -> str:
    return "\n".join([g.get("title") or "", g.get("description") or "", g.get("design") or ""]
                     + [c.get("text") or "" for c in g.get("comments") or [] if isinstance(c, dict)])


def plan_view(g: dict, meta: Path) -> list[Doc]:
    m = PLAN_PATH_RE.search(gate_text(g))
    if not m:
        raise ViewError("The gate does not name a plan document, so there is nothing to show.")
    rel = m.group(1)
    p = inside(meta, rel)
    if not p.is_file():
        raise ViewError(f"The plan document {rel} was not found in the meta repo.")
    out = [Doc(p.name, p.read_text(errors="replace"))]
    kids = re.search(r"(?ms)^(Child epics.*?)(?=^## |\Z)", g.get("description") or "")
    if kids:
        out.append(Doc("child-epics.txt", kids.group(1).strip()))
    return out


def charter_series(g: dict) -> str | None:
    m = CHARTER_RE.search(gate_text(g))
    if m:
        return m.group(1)
    m = re.search(r"[Cc]harter(?: of series| —| -)\s+([\w.-]+)", gate_text(g))
    return m.group(1) if m else None


def allowed_charter_file(path: str, series: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    if Path(name).suffix.lower() in DATA_SUFFIXES or not CHARTER_NAMES.match(name):
        return False
    if series not in parts[:-1] and "protected" not in parts[:-1]:
        return False
    if "protected" in parts[:-1]:      # held-out data lives here: only the scorer script
        return bool(re.match(r"(?i)^score[\w.-]*\.py$", name))
    return True


def charter_view(g: dict, lab_root: Path, git: GitFn = default_git) -> list[Doc]:
    series = charter_series(g)
    if not series or not re.fullmatch(r"[\w.-]+", series) or ".." in series:
        raise ViewError("The gate does not name a charter branch, so there is nothing to show.")
    lab = Path(lab_root)
    br = f"charter/{series}"
    if not lab.is_dir():
        raise ViewError(f"The charter branch {br} was not found in the lab repo ({lab.name}).")
    if git(lab, ["rev-parse", "--verify", "--quiet", br]) is None:
        m = TASK_BRANCH_RE.search(gate_text(g))   # fall back to the researcher's task branch named in the gate
        tb = m.group(0) if m else None
        if not tb or git(lab, ["rev-parse", "--verify", "--quiet", tb]) is None:
            raise ViewError(f"Neither the charter branch {br} nor a researcher task branch was found in the lab repo "
                            f"({lab.name}), so there is nothing to show.")
        br = tb
    out: list[Doc] = []
    stat = git(lab, ["diff", "--stat", f"main...{br}"]) or git(lab, ["diff", "--stat", f"HEAD...{br}"])
    out.append(Doc("branch-diff-stat.txt", f"git diff --stat main...{br}\n\n{(stat or '(no changes against main)').strip()}"))
    files = (git(lab, ["ls-tree", "-r", "--name-only", br]) or "").splitlines()
    for path in sorted(files, key=lambda f: (Path(f).name.lower() != "goals.yaml", f)):
        if not allowed_charter_file(path, series):
            continue
        body = git(lab, ["show", f"{br}:{path}"])
        if body is not None:
            out.append(Doc(Path(path).name, body))
    if len(out) == 1:
        raise ViewError(f"The charter branch {br} has no goals.yaml, charter notes or scorer to show.")
    return out


HOW_TO_ANSWER = {
    "charter": "Approve to let the experiment series run on this charter (goals, scorer, data). "
               "Revise to send it back once, saying what to change.",
    "series-change": "This changes the scorer, pass criteria or data of a running experiment. To accept, make any "
                     "edit in the series directory first, then Approve. To refuse, press Revise and say why; "
                     "the experiment then stops.",
    "feature-charter": "Approve to start building against this charter. Revise to send it back once.",
    "plan": "Approve to accept the plan; the work it lists is then added. Revise to say what to change.",
    "plan-to-design": "Approve to start the design phase. Revise to say what to change in the plan.",
    "design": "Approve to accept the design. Revise to say what to change.",
    "design-to-build": "Approve to start building from this design. Revise to say what to change.",
    "build": "Review and merge the pull request on GitHub, then Approve. Revise to have it changed first.",
    "campaign": "Approve to start this campaign. Revise to discard it and have a new one drafted.",
    "other": "Approve if you agree with what is described. Otherwise press Revise and write your answer.",
}
DESIGN_PATH_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*designs/[\w.-]+/[\w.-]+\.md)\b")
_LABEL_KINDS = (("gate:plan-to-design", "plan-to-design"), ("gate:design-to-build", "design-to-build"),
                ("gate:design", "design"), ("gate:plan", "plan"), ("gate:build-to-deploy", "build"),
                ("gate:campaign-next", "campaign"), ("gate:charter", "charter"))


def gate_kind(g: dict) -> str:
    """Which kind of approval this gate asks for; "other" for anything unknown."""
    labels, title = g.get("labels") or [], g.get("title") or ""
    kind = next((k for lab, k in _LABEL_KINDS if lab in labels), None)
    if kind is None:
        return "build" if "build-to-deploy" in title else "other"
    if kind == "charter":
        if "series change — " in title:
            return "series-change"
        if re.search(r"(?m)^(Charter hashes:|Feature charter in )", g.get("description") or ""):
            return "feature-charter"
    return kind


def plain_ids(text: str, names: Callable[[str], "str | None"], gid: str = "") -> str:
    """Replace beads ids in prose with the item's name (paths, branches and URLs are left alone)."""
    prefixes = {"pl"} | ({gid.split("-")[0]} if "-" in gid else set())
    pat = rf"(?<![\w/.-])(?:{'|'.join(map(re.escape, sorted(prefixes)))})-(?:[\w-]*[A-Za-z0-9])(?:\.\d+)*(?:#[\w-]+)?(?![\w/-])"
    return re.sub(pat, lambda m: names(m.group(0).split("#")[0]) or "this item", text)


def decision_text(g: dict) -> str:
    """Everything the gate says about what is being decided (its own how-to-respond boilerplate removed)."""
    desc = re.sub(r"(?ms)^## How to (?:respond|answer)\b.*?(?=^## |\Z)", "", g.get("description") or "")
    desc = re.sub(r"(?m)^Charter hashes: .*\n?", "", desc)
    parts = [desc.strip(), (g.get("design") or "").strip()]
    notes = [(c.get("text") or "").strip() for c in g.get("comments") or [] if isinstance(c, dict)]
    notes = [n for n in notes if n and not n.startswith("dispatch ")]
    if notes:
        parts.append("Comments:\n" + "\n\n".join(notes))
    return "\n\n".join(p for p in parts if p) or (g.get("title") or "No description was recorded.")


def series_docs(g: dict, lab_root: Path) -> list[Doc]:
    """The series' goals, notes and scorer from the directory a series-change gate names (allow-listed files only)."""
    m = re.search(r"(?m)^Series directory: (.+?)\s*$", g.get("description") or "")
    if not m:
        return []
    lab, d = Path(lab_root).resolve(), Path(m.group(1)).resolve()
    if not d.is_dir() or not (d == lab or lab in d.parents):
        return []
    out = []
    for p in sorted(d.rglob("*"), key=lambda p: (p.name.lower() != "goals.yaml", str(p))):
        rel = p.relative_to(d.parent).as_posix()
        if p.is_file() and not p.is_symlink() and allowed_charter_file(rel, d.name):
            out.append(Doc(p.name, p.read_text(errors="replace")))
    return out


def feature_docs(g: dict, meta: Path) -> list[Doc]:
    m = re.search(r"features/([\w.-]+)/", g.get("description") or "")
    p = inside(meta, f"features/{m.group(1)}/charter.yaml") if m else None
    return [Doc(p.name, p.read_text(errors="replace"))] if p and p.is_file() else []


def design_docs(g: dict, meta: Path) -> list[Doc]:
    out = []
    for rel in dict.fromkeys(DESIGN_PATH_RE.findall(gate_text(g))):
        p = inside(meta, rel)
        if p.is_file():
            out.append(Doc(p.name, p.read_text(errors="replace")))
    return out


def gate_docs(g: dict, meta: Path, lab_root: Callable[[], Path], git: GitFn = default_git) -> tuple[list[Doc], str]:
    """(documents behind the gate, note when they cannot be read). Never raises: the gate's own text always shows."""
    kind = gate_kind(g)
    try:
        if kind == "plan":
            return plan_view(g, meta), ""
        if kind == "charter":
            return charter_view(g, lab_root(), git), ""
        if kind == "series-change":
            return series_docs(g, lab_root()), ""
        if kind == "feature-charter":
            return feature_docs(g, meta), ""
        if kind in ("plan-to-design", "design", "design-to-build"):
            return design_docs(g, meta), ""
    except ViewError as e:
        return [], str(e)
    except Exception as e:  # noqa: BLE001 - View must always answer
        return [], f"Could not read the attached files ({type(e).__name__})."
    return [], ""


def deliver(ch, docs: list[Doc], ref: str | None, limit: int = MAX_TEXT) -> int:
    """Send each doc as a message (<= limit) or a document; returns the number of sends."""
    n = 0
    for d in docs:
        if len(d.text) > limit:
            ch.send_document(d.name, d.text, ref=ref)
            n += 1
        else:
            for chunk in split_text(f"{d.name}\n\n{d.text}" if len(docs) > 1 else d.text, limit):
                ch.send(chunk, ref=ref)
                n += 1
    return n
