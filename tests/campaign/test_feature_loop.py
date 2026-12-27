"""Round loop, stop rules, resume and final integration; the build handler and QA round are faked."""
from types import SimpleNamespace

import pytest

from campaign import qa
from campaign.handlers import build, feature_loop
from campaign.types import Result
from usage import UsageHalt
from test_feature_handler import close, gates, git, run, w  # noqa: F401 - fixture

BUG = {"id": "r01-x", "severity": "major", "repo": "service-a", "expected": "ok", "observed": "boom"}
GOOD, BAD = (True, []), (False, [BUG])


@pytest.fixture
def loop(w, monkeypatch):  # noqa: F811
    """An approved feature; `w.rounds` scripts the QA results, `w.built` records the build epics."""
    for name, role in (("eng", "engineer"), ("integ", "integrator")):
        d = w.meta / ".claude" / "agents" / name
        d.mkdir(parents=True)
        (d / "roles.yaml").write_text(f"roles:\n  - name: {role}\n")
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
