"""Round loop, stop rules, resume and final integration; the build handler and QA round are faked."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from campaign import charter as fc, qa
from campaign.guide import approve_merged_gates
from campaign.handlers import build, feature_loop
from campaign.types import Result
from usage import UsageHalt
from test_feature_handler import SANDBOX, close, commit_sandbox, gates, git, run, w  # noqa: F401 - fixture

BUG = {"id": "r01-x", "severity": "major", "repo": "service-a", "expected": "ok", "observed": "boom"}
GOOD, BAD = (True, []), (False, [BUG])


@pytest.fixture
def loop(w, monkeypatch, request):  # noqa: F811
    """An approved feature; `w.rounds` scripts the QA results, `w.built` records the build epics."""
    for name, role in (("eng", "engineer"), ("integ", "integrator")):
        d = w.meta / ".claude" / "agents" / name
        d.mkdir(parents=True)
        (d / "roles.yaml").write_text(f"roles:\n  - name: {role}\n")
    charter = w.dir / "charter.yaml"
    doc = yaml.safe_load(charter.read_text())
    max_rounds = getattr(request, "param", 6)  # None leaves it out, for the default
    doc["stop"]["max_rounds"] = max_rounds
    if max_rounds is None:
        del doc["stop"]["max_rounds"]
    charter.write_text(yaml.safe_dump(doc))
    w.rounds, w.built = [], []
    w.build_result = Result("done", "built")

    def fake_build(epic, ctx):
        w.built.append(epic)
        return w.build_result

    class Round:
        def __init__(self, meta, fid):
            self.dir = w.dir

        def run(self):
            passed, open_ = w.rounds.pop(0)
            return {"passed": passed, "open": open_, "new": open_, "metrics": [], "explore": {},
                    "commits": {"service-a": git(w.repo, "rev-parse", "HEAD")}}

    monkeypatch.setattr(build, "run", fake_build)
    monkeypatch.setattr(qa, "Round", Round)
    monkeypatch.setattr("campaign.handlers.feature_loop.Loop.open_prs",
                        lambda self: {"service-a": "https://x/o/service-a/pull/1"})
    run(w)
    close(w, "approved: go")
    return w


def final_gates(w):
    return [g for g in gates(w) if "gate:build-to-deploy" in g["labels"]]


def test_fix_round_then_success_files_one_gate_and_resumes(loop):
    loop.rounds = [BAD, GOOD]
    r = run(loop)
    assert r.retry and "awaiting" in r.reason and len(loop.built) == 2
    (g,) = final_gates(loop)
    assert "pull/1" in g["description"] and "sandbox up E1" in g["description"]
    assert run(loop).retry and len(final_gates(loop)) == 1 and len(loop.built) == 2
    close(loop, "approved: ship")
    assert run(loop).status == "done"


def test_revise_starts_another_round(loop):
    loop.rounds = [GOOD, GOOD]
    run(loop)
    close(loop, "revise: the button is dead")
    run(loop)
    assert len(loop.built) == 2 and len(final_gates(loop)) == 2


@pytest.mark.parametrize("rounds,why", [
    ([BAD] * 3, "plateau"),
    ([(False, [BUG] * n) for n in (6, 5, 4, 3, 2, 1)], "max_rounds"),
])
def test_gives_up_without_pr_and_stays_parked(loop, rounds, why):
    stop = loop.dir.joinpath("charter.yaml").read_text()
    loop.rounds = list(rounds)
    r = run(loop)
    assert why in r.reason and "git -C service-a diff main...feature/E1" in r.reason, stop
    assert not final_gates(loop)
    assert why in run(loop).reason  # resume does not build again


@pytest.mark.parametrize("loop", [None], indirect=True)
def test_max_rounds_defaults_to_ten(loop):
    loop.rounds = [(False, [BUG] * n) for n in range(11, 0, -1)]  # always improving, so no plateau
    r = run(loop)
    assert "max_rounds (10)" in r.reason and len(loop.rounds) == 1
    template = Path(fc.__file__).parent / "feature_charter_template" / "charter.yaml"
    assert yaml.safe_load(template.read_text())["stop"]["max_rounds"] == 10


def test_unanswered_question_parks_and_an_answer_resumes(loop):
    loop.build_result = Result("parked", "q", "which format?", kind="question")
    r = run(loop)
    assert r.kind == "question" and "which format?" in r.reason
    loop.build_result, loop.rounds = Result("done", "built"), [GOOD]
    assert "awaiting" in run(loop).reason
    assert loop.built[0] == loop.built[1]  # same round epic


def test_round_that_cannot_run_is_retried_and_not_counted(loop, monkeypatch):
    def broken(self):
        raise qa.RoundError("no docker")

    ok = qa.Round.run
    monkeypatch.setattr(qa.Round, "run", broken)
    r = run(loop)
    assert r.retry and r.kind == "transient"
    monkeypatch.setattr(qa.Round, "run", ok)
    loop.rounds = [GOOD]
    run(loop)
    assert len(loop.built) == 1 and final_gates(loop)


def test_moved_main_is_merged_and_retested(loop):
    git(loop.repo, "branch", "feature/E1")
    git(loop.repo, "commit", "--allow-empty", "-qm", "main moved")
    loop.rounds = [GOOD, GOOD]
    run(loop)
    assert not loop.rounds and final_gates(loop)
    git(loop.repo, "merge-base", "--is-ancestor", "main", "feature/E1")


def test_exhausted_budget_gives_up(loop, monkeypatch):
    def spent(self):
        raise UsageHalt("weekly share used")

    monkeypatch.setattr(qa.Round, "run", spent)
    assert "budget exhausted" in run(loop).reason
    assert "budget exhausted" in run(loop).reason and len(loop.built) == 1 and not final_gates(loop)


def test_charter_usage_adds_a_gate(loop, monkeypatch):
    seen = []

    class Gate:
        def __init__(self, path, cfg, **kw):
            seen.append(cfg)

        def wait_for_room(self):
            raise UsageHalt("spent")

    monkeypatch.setattr(feature_loop, "UsageGate", Gate)
    feature = SimpleNamespace(ctx=loop.ctx(), epic_id="E1", dir=loop.dir)
    lp = feature_loop.Loop(feature, {})
    lp.doc = {**lp.doc, "usage": {"weekly_share": 0.1}}
    with pytest.raises(UsageHalt):
        lp.budget_ctx().usage_gate()
    assert seen == [{"weekly_share": 0.1}] and lp.exhausted == "spent"


def test_engineer_sees_output_of_visible_cases_only(loop, monkeypatch):
    """One behaviour failing in a visible and a hidden check at once; also after the round is resumed."""
    cases = [{"id": i, "behaviour": f"behaviour of {i}", "check": c, "repo": "service-a"}
             for i, c in (("seen", "protected/seen.sh"), ("secret", "protected/hidden/secret-check.sh"))]
    failed = [{"id": c["id"], "severity": "blocker", "repo": "service-a", "observed": f"assert {c['id']}-output"}
              for c in cases]
    init = feature_loop.Loop.__init__

    def with_cases(self, *args):
        init(self, *args)
        self.doc["acceptance"] = cases

    monkeypatch.setattr(feature_loop.Loop, "__init__", with_cases)
    briefs = []
    create = feature_loop.Loop.create
    monkeypatch.setattr(feature_loop.Loop, "create",
                        lambda self, *a, **k: (briefs.append(a[4]), create(self, *a, **k))[1])
    loop.rounds = [(False, failed), GOOD]
    build_run = build.run

    def stop_in_fix_round(epic, ctx):
        if loop.built:
            loop.build_result = Result("parked", "which?", "question", [], 0)
        return build_run(epic, ctx)

    monkeypatch.setattr(build, "run", stop_in_fix_round)
    run(loop)
    state = (loop.dir / "state.json").read_text()
    fix = next(b for b in briefs if "Open findings" in b)
    assert "behaviour of seen" in fix and "assert seen-output" in fix and "protected/seen.sh" in fix
    assert "behaviour of secret" in fix
    for text in (*briefs, state):
        assert not any(s in text for s in ("secret-output", "secret-check", "protected/hidden"))
    # resumed round: the brief rebuilt from saved state follows the same rule
    resumed = []
    brief = feature_loop.Loop.brief

    def rebuild(self):
        resumed.append(brief(self, "service-a"))
        raise self.stopped("seen enough")

    monkeypatch.setattr(feature_loop.Loop, "build_round", rebuild)
    run(loop)
    assert "assert seen-output" in resumed[0] and "secret-" not in resumed[0]


def minor(n=1):
    return {"id": f"r{n:02d}-m", "severity": "minor", "repo": "service-a", "expected": "tidy", "observed": "untidy"}


def state(w):
    return json.loads((w.dir / "state.json").read_text())["loop"]


@pytest.fixture
def briefs(monkeypatch):
    seen = []
    brief = feature_loop.Loop.brief

    def record(self, repo):
        seen.append(brief(self, repo))
        return seen[-1]

    monkeypatch.setattr(feature_loop.Loop, "brief", record)
    return seen


def engineer_says(w, monkeypatch, text):
    """The engineer of each fix round comments `text` on their task."""
    fake = build.run

    def commenting(epic, ctx):
        for i in list(w.issues.values()):
            if i["title"].startswith("build ") and "Open findings" in i["description"]:
                w.br("comments", "add", i["id"], "--message", text)
        return fake(epic, ctx)

    monkeypatch.setattr(build, "run", commenting)


def test_minor_finding_gets_a_fix_round(loop, briefs):
    loop.rounds = [(True, [minor()]), GOOD]
    run(loop)
    assert len(loop.built) == 2 and "[minor] r01-m" in briefs[1] and "DEFER" in briefs[1]
    assert final_gates(loop) and state(loop)["minor"] == []


def test_minor_findings_go_with_serious_ones(loop, briefs):
    loop.rounds = [(False, [BUG, minor(2)]), GOOD]
    run(loop)
    assert "[major] r01-x" in briefs[1] and "[minor] r02-m" in briefs[1]
    assert state(loop)["minor_rounds"] == 0


def test_minor_findings_alone_are_bounded(loop):
    loop.rounds = [(True, [minor(n)]) for n in (1, 2, 3)]
    run(loop)
    (g,) = final_gates(loop)
    assert len(loop.built) == 3 and "r03-m" in g["description"] and not loop.rounds


def test_minor_rounds_do_not_use_up_max_rounds_or_count_as_plateau(loop):
    six = [(False, [BUG] * n) for n in (5, 4, 3)]
    loop.rounds = [(True, [minor()]), (True, [minor()]), *six, (False, [BUG] * 2), (False, [BUG]), GOOD]
    r = run(loop)  # charter: max_rounds 6, plateau_rounds 2; two of the eight rounds were for minor findings only
    assert final_gates(loop), r.reason


@pytest.mark.parametrize("line,refused", [
    ("DEFER r01-m 3h: needs a new layout engine", None),
    ("DEFER r01-m 0.5h: fiddly", "not a large effort"),
    ("DEFER r01-m 3h: ", "no reason"),
])
def test_deferring_a_minor_finding(loop, monkeypatch, line, refused):
    engineer_says(loop, monkeypatch, line)
    loop.rounds = [(True, [minor()])] * 3
    run(loop)
    (g,) = final_gates(loop)
    if refused:
        assert refused in g["description"] and "Deferred minor findings: none" in g["description"]
    else:  # not sent again, and listed at the gate with estimate and reason
        assert len(loop.built) == 2 and "r01-m: 3 h, needs a new layout engine" in g["description"]


def test_serious_findings_cannot_be_deferred(loop, monkeypatch):
    engineer_says(loop, monkeypatch, "DEFER r01-x 9h: too hard")
    loop.rounds = [BAD, BAD, GOOD]
    run(loop)
    assert len(loop.built) == 3 and not state(loop)["deferred"]
    assert "only minor findings can be deferred" in final_gates(loop)[0]["description"]


def test_merge_gate_shows_each_design_item(loop, monkeypatch):
    run_once = qa.Round.run

    def reviewed(self):
        r = run_once(self)
        status = "met" if r["passed"] else "missing"
        return {**r, "review": {"items": [{"n": 1, "item": "x", "cases": ["A1"], "status": status, "reason": ""}]}}

    monkeypatch.setattr(qa.Round, "run", reviewed)
    loop.rounds = [BAD, GOOD]
    run(loop)
    (g,) = final_gates(loop)
    text = g["description"]
    assert "| 1 | Uploading a CSV produces one record per row. | A1 | met |" in text
    assert "| not in this build |" in text


def test_charter_gate_shows_coverage_and_is_required(w):
    good = (w.dir / "charter.yaml").read_text()
    doc = yaml.safe_load(good)
    del doc["coverage"]
    (w.dir / "charter.yaml").write_text(yaml.safe_dump(doc))
    assert "no coverage table" in run(w).reason and not gates(w)
    (w.dir / "charter.yaml").write_text(good)
    run(w)
    assert "| 2 | Uploading spreadsheets other than CSV. | not in this build |" in gates(w)[0]["description"]


def test_a_merged_feature_closes_and_a_later_run_changes_nothing(loop, monkeypatch):
    pr = "https://github.com/o/service-a/pull/1"
    monkeypatch.setattr("campaign.handlers.feature_loop.Loop.open_prs", lambda self: {"service-a": pr})
    loop.issues["E1"]["labels"].append("kind:feature")

    def finished_build(epic, ctx):  # as the real one leaves it: tasks handed over, round epic still open
        for tid, parent in loop.parent.items():
            if parent == epic:
                loop.issues[tid]["status"] = "ready_for_merge"
        return Result("done", "built")

    monkeypatch.setattr(build, "run", finished_build)
    loop.rounds = [BAD, GOOD]
    run(loop)
    (g,) = final_gates(loop)
    old, g["id"] = g["id"], "E1.9"  # br numbers a child after its parent; the closer relies on that
    loop.issues["E1.9"], loop.parent["E1.9"] = loop.issues.pop(old), loop.parent.pop(old)
    state = loop.dir / "state.json"
    state.write_text(state.read_text().replace(f'"gate": "{old}"', '"gate": "E1.9"'))
    rounds = [i for i in loop.issues.values() if "kind:round" in i["labels"]]
    assert len(rounds) == 2 and {i["status"] for i in rounds} == {"closed"}
    assert loop.issues["E1.1"]["status"] == "closed"  # the charter task
    assert approve_merged_gates(loop.br, lambda args: '{"state": "MERGED"}')
    assert loop.issues["E1"]["status"] == "closed"

    commit_sandbox(loop.repo, SANDBOX + "# main moved on\n")  # would refuse the charter of an open epic
    calls = len(loop.calls)
    r = run(loop)
    assert r.status == "done" and {f"pr:{pr}", f"gate:{g['id']}"} <= set(r.artifacts)
    assert [c[1][0] for c in loop.calls[calls:]] == ["show"]


def test_a_round_with_unfinished_work_stays_open(loop):
    loop.rounds = [GOOD]  # the faked build leaves the round's tasks open
    run(loop)
    assert [i["status"] for i in loop.issues.values() if "kind:round" in i["labels"]] == ["open"]
