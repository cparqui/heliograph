"""Automatic fixes of failed series: the rules of what may be applied, and filing / applying against real git."""
import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from campaign.handlers import build, fix
from campaign.handlers import experiment as handler
from campaign.types import Ctx
from experiment import driver as xd
from experiment import loop as xl

SERIES = "workflows/experiment/series/s1"


def git(root, *a):
    return subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True, text=True).stdout.strip()


def write(root, rel, text):
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text)


def commit(root, files):
    for rel, text in files.items():
        write(root, rel, text)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def lab(tmp_path):
    root = tmp_path / "proj" / "proj-lab"
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    commit(root, {"README": "x"})
    git(root, "checkout", "-qb", "exp/s1")
    commit(root, {f"{SERIES}/goals.yaml": "thresholds: {}\n", f"{SERIES}/protected/score.py": "pass\n",
                  f"{SERIES}/rounds/01/spec.json": '{"run_cmd": ["a"], "timeout_s": 5}',
                  "lab/run.py": "assert exact\nmax_tokens = 5\nprint(1)\n"})
    return root


class Charter:
    """The part of the experiment's _Charter that the fixer uses, over an in-memory br."""

    pm = None
    log = staticmethod(lambda ev, **d: None)

    def __init__(self, meta):
        self.ctx = SimpleNamespace(meta_repo=meta, budget={}, log=lambda *a: None)
        self.epic_id, self.epic, self.tasks, self.said, self.gates, self.n = "E", {}, {}, "", [], 0

    def br(self, *a, json=True):  # noqa: A002
        if a[0] == "create":
            self.n += 1
            opt = dict(zip(a[2::2], a[3::2]))
            self.tasks[f"E.{self.n}"] = {"id": f"E.{self.n}", "status": "open", "assignee": opt.get("--assignee")}
            return self.tasks[f"E.{self.n}"]
        if a[0] == "close":
            self.tasks[a[1]]["status"] = "closed"

    def load(self):
        pass

    def researcher_task(self):
        return {"assignee": "rita"}

    def show(self, i):
        return self.tasks[i]

    reload_task = show

    def comments(self, t):
        return [{"text": self.said}]

    def approve_change(self, s, key, detail):
        self.gates.append(detail)
        raise xl.Park("awaiting gate", retry=True, gate="G")


def filed(lab, error="1 failures in a row: run failed: unknown option --x"):
    c = Charter(lab.parent)
    f = fix.Fixer(c, xd.Series(lab, "s1"))
    with pytest.raises(fix.Pending, match="A fix is under way"):
        f.on_failure(xd.Series(lab, "s1"), error)
    return c, f, f.attempts()[-1]


def work(lab, c, a, files):
    """What the researcher does: commit on the task branch, cut from the fix epic's branch."""
    git(lab, "checkout", "-qb", f"agent-rita/task-{a['task']}", f"epic/{a['epic']}")
    commit(lab, files)
    git(lab, "checkout", "-q", "exp/s1")
    c.tasks[a["task"]]["status"] = "ready_for_merge"


def test_safe_fix_is_applied_and_failures_reset(lab):
    s = xd.Series(lab, "s1")
    st = s.load_state()
    st.update(failures=2, halted={"reason": "2 failures in a row: x"})
    s.save_state(st)
    git(lab, "add", "-A")
    git(lab, "commit", "-qm", "state")
    c, f, a = filed(lab)
    work(lab, c, a, {"lab/run.py": "assert exact\nmax_tokens = 5\nprint(2)\n",
                     f"{SERIES}/rounds/01/spec.json": '{"run_cmd": ["a"], "timeout_s": 50}'})
    f.advance()
    assert "print(2)" in (lab / "lab/run.py").read_text() and not c.gates
    assert s.load_state()["failures"] == 0 and s.load_state()["halted"] is None
    assert c.tasks[a["task"]]["status"] == c.tasks[a["epic"]]["status"] == "closed"
    assert not git(lab, "status", "--porcelain")


@pytest.mark.parametrize("files", [
    {f"{SERIES}/protected/score.py": "print(1)\n"},
    {f"{SERIES}/goals.yaml": "thresholds: {a: 1}\n"},
    {f"{SERIES}/rounds/01/spec.json": '{"run_cmd": ["b"], "timeout_s": 5}'},
    {"lab/data/gold.py": "x = 1\n"},
    {"lab/run.py": "assert exact\nmax_tokens = 500\nprint(1)\n"},
    {"lab/run.py": "max_tokens = 5\nprint(1)\n"},
])
def test_changes_to_what_is_measured_wait_for_the_owner(lab, files):
    c, f, a = filed(lab)
    work(lab, c, a, files)
    before = git(lab, "rev-parse", "exp/s1")
    with pytest.raises(xl.Park, match="awaiting gate"):
        f.advance()
    assert c.gates and git(lab, "rev-parse", "exp/s1") == before


def test_fix_already_on_the_series_branch_still_waits_for_the_owner(lab):
    c, f, a = filed(lab)
    work(lab, c, a, {f"{SERIES}/protected/score.py": "print(1)\n"})
    git(lab, "merge", "-q", "--ff-only", f"agent-rita/task-{a['task']}")
    with pytest.raises(xl.Park, match="awaiting gate"):
        f.advance()
    assert c.gates and not f.attempts()[-1]["done"]
    assert not xd.Series(lab, "s1").load_state()["protected"]   # not recorded as approved


@pytest.mark.parametrize("task_branch_moves", [False, True])
def test_commits_put_on_the_series_branch_do_not_run_unapproved(lab, task_branch_moves):
    c, f, a = filed(lab)
    if task_branch_moves:
        work(lab, c, a, {"lab/run.py": "assert exact\nmax_tokens = 5\nprint(2)\n"})
        git(lab, "merge", "-q", "--ff-only", f"agent-rita/task-{a['task']}")
    c.tasks[a["task"]]["status"] = "ready_for_merge"
    commit(lab, {"lab/extra.py": "x = 1\n"})
    for _ in range(2):   # a later retry must not get past it either
        with pytest.raises(xl.Park, match="awaiting gate"):
            f.advance()
        assert not f.attempts()[-1]["done"]
    git(lab, "reset", "-q", "--hard", a["base"])
    if not task_branch_moves:
        with pytest.raises(xl.Park, match="changed nothing"):
            f.advance()


def test_driver_state_commit_does_not_block_a_fix(lab):
    c, f, a = filed(lab)
    work(lab, c, a, {"lab/run.py": "assert exact\nmax_tokens = 5\nprint(2)\n"})
    commit(lab, {f"{SERIES}/state.json": json.dumps(xd.Series(lab, "s1").load_state())})
    f.advance()
    assert not c.gates and "print(2)" in (lab / "lab/run.py").read_text()


@pytest.mark.parametrize("old,new", [
    ("if abs(a - b) > 1e-6:\n    bad()\n", "if abs(a - b) > 1e-1:\n    bad()\n"),
    ("ok = isclose(a, b, abs_tol=0.001)\n", "ok = isclose(a, b, abs_tol=0.5)\n"),
    ("if not ok:\n    bad()\n", "if False:\n    bad()\n"),
    ("go()\n", "try:\n    go()\nexcept Exception:\n    pass\n"),
])
def test_loosened_check_waits_for_the_owner(lab, old, new):
    commit(lab, {"lab/cmp.py": old})
    c, f, a = filed(lab)
    work(lab, c, a, {"lab/cmp.py": new})
    with pytest.raises(xl.Park, match="awaiting gate"):
        f.advance()


def test_any_fix_of_a_failed_check_waits_for_the_owner(lab):
    c, f, a = filed(lab, "2 failures in a row: run failed: exactness check failed on 3 rows")
    work(lab, c, a, {"lab/run.py": "assert exact\nmax_tokens = 5\nprint(2)\n"})
    with pytest.raises(xl.Park, match="awaiting gate"):
        f.advance()
    assert "failed a check" in c.gates[0]


def test_same_error_and_the_limit_park(lab):
    c, f, a = filed(lab)
    s = xd.Series(lab, "s1")
    with pytest.raises(xl.Park, match="same error"):
        f.on_failure(s, "2 failures in a row: run failed: unknown option --x (log: /tmp/other)")
    with pytest.raises(fix.Pending):
        f.on_failure(s, "run failed: no attribute 'score'")
    with pytest.raises(xl.Park, match="2 automatic fixes"):
        f.on_failure(s, "run failed: endpoint missing")


def test_nothing_changed_parks_and_product_fault_goes_to_an_engineer(lab, monkeypatch):
    c, f, a = filed(lab)
    c.tasks[a["task"]]["status"] = "ready_for_merge"
    c.said = "not sure"
    with pytest.raises(xl.Park, match="changed nothing"):
        f.advance()
    f.advance()   # that attempt is over: a later retry runs the series again
    with pytest.raises(fix.Pending):
        f.on_failure(xd.Series(lab, "s1"), "run failed: something else")
    c.tasks[f.attempts()[-1]["task"]]["status"] = "ready_for_merge"
    (lab.parent / "agent" / ".git").mkdir(parents=True)
    c.said = "FIX-IN-REPO: agent"
    monkeypatch.setattr(f, "identity", lambda role: role)
    with pytest.raises(fix.Pending, match="engineer in agent"):
        f.advance()
    assert [x["role"] for x in f.attempts()] == ["researcher", "engineer"]


def test_product_repo_from_traceback(lab, tmp_path):
    (lab.parent / "agent" / ".git").mkdir(parents=True)
    log = tmp_path / "run.log"
    log.write_text(f'  File "{lab}/lab/run.py", line 1\n  File "{lab.parent}/agent/a.py", line 2\n')
    assert fix.Fixer(Charter(lab.parent), xd.Series(lab, "s1")).product_repo(str(log)) == "agent"
    assert fix.fixable("refused: preflight failed: 404") and not fix.fixable("paused")


@pytest.mark.skipif(not shutil.which("br"), reason="br not installed")
def test_handler_files_dispatches_applies_and_retries_with_real_br(tmp_path, lab, monkeypatch):
    """End to end through the experiment handler and the real br: only the driver and the worker are faked."""
    meta = lab.parent
    br = build.default_br(meta)
    subprocess.run(["br", "init", "--prefix", "t"], cwd=meta, check=True, capture_output=True)
    for who, role in (("rita", "researcher"),):
        write(meta, f".claude/agents/{who}/roles.yaml", f"roles:\n  - name: {role}\n")
    epic = build._one(br("create", "Experiment", "--type", "epic", "--labels", "kind:experiment,initiative:i"))["id"]
    launches = []

    def launch(s, ctx, poll):
        launches.append(1)
        st = s.load_state()
        st["halted"] = {"at": "now", "reason": "SUCCESS: met" if "print(2)" in (lab / "lab/run.py").read_text()
                        else "2 failures in a row: run failed: unknown option --x"}
        s.save_state(st)
        git(lab, "add", "-A")
        git(lab, "commit", "-qm", "driver")
        return 0, ""

    def dispatch(task_id, action=None, dry_run=False):
        t = build._one(br("show", task_id))
        a = {"task": task_id, "epic": task_id.rsplit(".", 1)[0]}
        git(lab, "checkout", "-qb", f"agent-rita/task-{a['task']}", f"epic/{a['epic']}")
        commit(lab, {"lab/run.py": "assert exact\nmax_tokens = 5\nprint(2)\n"})
        git(lab, "checkout", "-q", "exp/s1")
        br("update", t["id"], "--status", "ready_for_merge", json=False)
        return {"ok": True, "dispatch_id": "d"}

    monkeypatch.setattr(handler, "_launch", launch)
    monkeypatch.setattr(handler.xl, "run_experiment", _one_series)
    (tmp_path / "camp").mkdir()
    ctx = Ctx(meta_repo=meta, campaign_id="c", campaign_dir=tmp_path / "camp", br=br, dispatch=dispatch,
              budget={"series": "s1", "lab_root": str(lab)}, awaiting_ok=True, sleep=lambda s: None)

    first = handler.run(epic, ctx)
    assert first.status == "parked" and first.wait_s and "A fix is under way" in first.summary, first
    second = handler.run(epic, ctx)
    assert second.status == "done", second
    assert len(launches) == 2 and "print(2)" in (lab / "lab/run.py").read_text()
    attempts = fix.Fixer(SimpleNamespace(ctx=ctx), xd.Series(lab, "s1")).attempts()
    assert [a["done"] for a in attempts] == [True]
    assert build._one(br("show", attempts[0]["epic"]))["status"] == "closed"


def _one_series(first, *, run_series, **kw):
    """The experiment loop cut down to one series (ablation and review are not under test)."""
    run_series(first)
    return {"done": {"met": True, "reason": "SUCCESS: met"}, "series": [{"name": "s1", "branch": "exp/s1"}]}
