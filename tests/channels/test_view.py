import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))

from channels import view  # noqa: E402
from channels.base import FileChannel, Reply  # noqa: E402
from channels.bridge import Bridge, gate_hash  # noqa: E402
from channels.telegram import Telegram  # noqa: E402
from test_channels import FakeBr, FakeTransport  # noqa: E402

PLAN = "designs/amoeba-roadmap/pl-x-1-plan.md"
PR = "https://github.com/acme/heliograph/pull/6"


class FakeGit:
    """git -C <lab> <args> over a dict branch -> {path: text}; records calls."""
    def __init__(self, files=None, stat="a.py | 2 +-\n 1 file changed"):
        self.files, self.stat, self.calls = files or {}, stat, []

    def __call__(self, repo, args):
        self.calls.append(list(args))
        br = next((a.split("...")[-1] for a in args if "charter/" in a), None)
        if args[0] == "rev-parse":
            return "abc\n" if args[-1] in self.files else None
        if args[0] == "diff":
            return self.stat
        if args[0] == "ls-tree":
            return "\n".join(self.files[args[-1]])
        if args[0] == "show":
            b, _, path = args[1].partition(":")
            return self.files[b][path]
        raise AssertionError(args)


def setup(tmp_path, kind, desc, labels=None, git=None, gh=None, lab=None):
    out = tmp_path / "out.jsonl"
    br = FakeBr()
    br.gate("g1", title=f"Gate: {kind}", desc=desc)
    br.issues["g1"]["labels"] = labels or [f"gate:{kind}"]
    b = Bridge(FileChannel(out), br, "tai", tmp_path / "state.json", tmp_path / "campaigns", meta=tmp_path,
               gh=gh or (lambda a: None), git=git, lab_root=lab or tmp_path / "lab", initiatives=["*"])
    return b, out


def msgs(out):
    return [json.loads(l) for l in out.read_text().splitlines()]


def view_button(m):
    return next(a for a in m["actions"] if a["label"] == "View")


def press_view(b, out, hash_=None):
    m = msgs(out)[0]
    a = view_button(m)
    cb = a["id"] if not hash_ else a["id"].rsplit(":", 1)[0] + ":" + hash_
    b.handle(Reply("action", cb, "42", m["ref"]))


def plan_file(tmp_path, text="# Plan\n\nBody."):
    p = tmp_path / PLAN
    p.parent.mkdir(parents=True)
    p.write_text(text)


PLAN_DESC = (f"## What's being approved\n\nPlan for pl-x-1: `{PLAN}` (meta repo)\n\nChild epics (2), total estimated work 3:\n\n"
             "- pl-x-2 — Build it (kind:build)\n- pl-x-3 — Run it (kind:experiment)\n\n## How to respond\n\nClose it.")


def test_plan_gate_has_view_button_with_callback_and_guided_text(tmp_path):
    b, out = setup(tmp_path, "plan", PLAN_DESC)
    b.push_gates()
    m = msgs(out)[0]
    assert [a["label"] for a in m["actions"]] == ["Approve", "Revise", "View"]
    assert view_button(m)["id"] == f"g:g1:view:{gate_hash(b.open_gates()[0])}"
    assert "Tap View to read it before you approve." in m["text"]


def test_view_plan_sends_short_doc_as_message_and_children(tmp_path):
    plan_file(tmp_path)
    b, out = setup(tmp_path, "plan", PLAN_DESC)
    b.push_gates()
    press_view(b, out)
    rest = msgs(out)[1:]
    assert rest[0]["text"].startswith("pl-x-1-plan.md") and "Body." in rest[0]["text"] and "document" not in rest[0]
    assert "pl-x-2 — Build it" in rest[1]["text"] and "pl-x-3" in rest[1]["text"]


def test_view_long_plan_is_a_document_threshold(tmp_path):
    plan_file(tmp_path, "x" * 3500)
    b, out = setup(tmp_path, "plan", PLAN_DESC)
    b.push_gates()
    press_view(b, out)
    assert "document" not in msgs(out)[1]            # exactly 3500: still a message
    (tmp_path / PLAN).write_text("para one\n\n" + "y" * 3600)
    b.state["gates"].clear()
    out.write_text("")
    b.handle(Reply("text", "/view g1", "42"))
    docs = [m for m in msgs(out) if "document" in m]
    assert docs and docs[0]["document"] == "pl-x-1-plan.md" and docs[0]["text"].startswith("para one")


def test_view_telegram_uses_send_document(tmp_path):
    plan_file(tmp_path, "z" * 4000)
    tr = FakeTransport()
    br = FakeBr()
    br.gate("g1", title="Gate: plan", desc=PLAN_DESC)
    br.issues["g1"]["labels"] = ["gate:plan"]
    b = Bridge(Telegram(tr, ["42"], tmp_path / "off"), br, "tai", tmp_path / "s.json", tmp_path / "campaigns",
               meta=tmp_path, initiatives=["*"])
    b.handle(Reply("text", "/view g1", "42"))
    m, payload = next((m, p) for m, p in tr.calls if m == "sendDocument")
    assert payload["document"] == ("pl-x-1-plan.md", "z" * 4000) and payload["chat_id"] == "42"


def test_stale_hash_is_refused_like_approve(tmp_path):
    plan_file(tmp_path)
    b, out = setup(tmp_path, "plan", PLAN_DESC)
    b.push_gates()
    press_view(b, out, "deadbeef")
    assert msgs(out)[-1]["text"] == "This gate changed, see the new message. Nothing was recorded." and len(msgs(out)) == 2


def test_path_outside_meta_repo_is_refused_and_missing_is_plain(tmp_path):
    outside = tmp_path / "designs" / "x" / "y-plan.md"
    outside.parent.mkdir(parents=True)
    outside.write_text("TOP SECRET")
    meta = tmp_path / "meta"
    meta.mkdir()
    desc = "Plan: `../designs/x/y-plan.md`"
    b, out = setup(meta, "plan", desc)
    b.handle(Reply("text", "/view g1", "42"))
    t = msgs(out)[-1]["text"]
    assert "refusing" in t and "TOP SECRET" not in t
    try:
        view.inside(meta, "/etc/passwd")
        raise AssertionError("absolute path accepted")
    except view.ViewError:
        pass
    b2, out2 = setup(tmp_path, "plan", PLAN_DESC.replace("pl-x-1-plan", "pl-x-9-plan"))
    b2.handle(Reply("text", "/view g1", "42"))
    assert "was not found" in msgs(out2)[-1]["text"]


CH = {"charter/s1": ["wf/series/s1/goals.yaml", "wf/series/s1/CHARTER.md", "wf/series/s1/protected/score.py",
                     "wf/series/s1/protected/gold.jsonl", "wf/series/s1/protected/holdout.yaml", "wf/series/s1/notes.md",
                     "wf/series/other/goals.yaml", "wf/series/s1/runs/r1.json"]}


def test_charter_view_sends_only_allowed_files_never_protected_data(tmp_path):
    files = {"charter/s1": {p: f"CONTENT of {p}" for p in CH["charter/s1"]}}
    files["charter/s1"]["wf/series/s1/protected/gold.jsonl"] = "SECRET-GOLD"
    git = FakeGit({**files, **{k: v for k, v in CH.items()}})
    git.files["charter/s1"] = files["charter/s1"]
    # ls-tree returns the key list: give FakeGit the names via a dict, which iterates over its keys
    b, out = setup(tmp_path, "charter", "Charter of series s1: branch charter/s1", git=git, lab=tmp_path)
    b.push_gates()
    assert [a["label"] for a in msgs(out)[0]["actions"]] == ["Approve", "Revise", "View"]
    press_view(b, out)
    sent = "\n".join(m["text"] for m in msgs(out)[1:])
    assert "SECRET-GOLD" not in sent and "holdout" not in sent and "r1.json" not in sent and "series/other" not in sent
    assert "CONTENT of wf/series/s1/goals.yaml" in sent and "protected/score.py" in sent
    assert "CONTENT of wf/series/s1/CHARTER.md" in sent and "git diff --stat main...charter/s1" in sent
    assert msgs(out)[1]["text"].startswith("branch-diff-stat.txt")


def test_charter_missing_branch_says_so(tmp_path):
    b, out = setup(tmp_path, "charter", "Charter of series s1: branch charter/s1", git=FakeGit({}), lab=tmp_path)
    b.handle(Reply("text", "/view g1", "42"))
    t = msgs(out)[-1]["text"]
    assert "charter branch charter/s1" in t and "nothing to show" in t


def test_charter_view_falls_back_to_researcher_task_branch(tmp_path):
    tb = "agent-rae/task-E1.1"
    files = {tb: {"wf/series/s1/goals.yaml": "TB-GOALS", "wf/series/s1/protected/score.py": "TB-SCORE"}}
    desc = f"Charter of series s1: branch charter/s1\nResearcher branch: {tb}"
    b, out = setup(tmp_path, "charter", desc, git=FakeGit(files), lab=tmp_path)
    b.push_gates()
    press_view(b, out)
    sent = "\n".join(m["text"] for m in msgs(out)[1:])
    assert "TB-GOALS" in sent and "TB-SCORE" in sent and tb in sent


def test_allowed_charter_file_rules():
    ok = view.allowed_charter_file
    assert ok("a/s1/goals.yaml", "s1") and ok("a/s1/protected/score_cost.py", "s1") and ok("a/s1/README.md", "s1")
    assert not ok("a/s1/protected/gold.jsonl", "s1") and not ok("a/s1/protected/tests/test_x.py", "s1")
    assert not ok("a/other/goals.yaml", "s1") and not ok("a/s1/data.csv", "s1")


def test_build_gate_view_shows_link_and_title(tmp_path):
    def gh(args):
        return json.dumps({"state": "OPEN", "mergeable": "MERGEABLE", "url": PR, "title": "Add View button"})
    b, out = setup(tmp_path, "build-to-deploy", f"Merge PR {PR}", labels=["gate:build-to-deploy", "repo:heliograph"], gh=gh)
    b.handle(Reply("text", "/view g1", "42"))
    t = msgs(out)[-1]["text"]
    assert PR in t and "Add View button" in t
    b.push_gates()
    assert "View" not in [a["label"] for a in msgs(out)[-1]["actions"]]


def test_split_text_at_paragraphs():
    chunks = view.split_text("a" * 2000 + "\n\n" + "b" * 2000 + "\n\n" + "c" * 100, 3500)
    assert chunks == ["a" * 2000, "b" * 2000 + "\n\n" + "c" * 100]
    assert all(len(c) <= 3500 for c in view.split_text("x" * 9000, 3500))
