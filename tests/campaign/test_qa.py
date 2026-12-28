"""One QA round with a fake agent and a fake sandbox."""
import json
import subprocess
from pathlib import Path

import pytest

from campaign import charter as fc
from campaign import qa

SANDBOX = """
default: real
profiles:
  real: {image: "python:3.12"}
  fake: {extends: real}
"""
CHARTER = """
goal: A thing
repos: {app: {sandbox: [real, fake]}}
acceptance:
  - {id: A1, behaviour: works, check: protected/a1.sh, profile: real}
metrics:
  - {name: secs, by: [rows], values: [10], max: {"10": 5}}
stop: {max_rounds: 3, plateau_rounds: 2, quiet_rounds: 1}
explore: {max_probes: 2, patience: 2}
"""


@pytest.fixture
def meta(tmp_path):
    repo = tmp_path / "app"
    (repo / ".heliograph").mkdir(parents=True)
    (repo / ".heliograph" / "sandbox.yaml").write_text(SANDBOX)
    for args in (["init", "-b", "main"], ["add", "."], ["commit", "-m", "i"], ["branch", "feature/f1"]):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                       capture_output=True)
    feature = tmp_path / "features" / "f1"
    (feature / "protected").mkdir(parents=True)
    (feature / "charter.yaml").write_text(CHARTER)
    (feature / "protected" / "a1.sh").write_text("true # out=METRIC secs 10 3\n")
    (feature / "state.json").write_text(json.dumps({"charter": {"hashes": fc.hashes(feature, tmp_path)}}))
    return tmp_path


class Fake:
    """Sandbox and backend in one. A script's text decides its result: `bug` fails, `out=` is printed."""
    live = 0

    def __init__(self, repo, profile, commit, results_dir):
        self.backend, self.instance, self.files = self, self, {}
        self.env = {}
        self.profile = type("P", (), {"commands": {}})()

    def __enter__(self):
        Fake.live += 1
        return self

    def __exit__(self, *exc):
        Fake.live -= 1

    def deploy(self):
        pass

    def ssh_command(self, instance):
        return ["true"]

    def put(self, instance, path, body):
        self.body = body.decode()
        return subprocess.CompletedProcess([], 0, "", "")

    def run(self, argv):
        out = self.body.split("out=")[1] if "out=" in self.body else ""
        return subprocess.CompletedProcess(argv, int("bug" in self.body), out, "")


def agent(prompt, round_dir):
    assert "at most 2 probes" in prompt
    (round_dir / "repro" / "real.sh").write_text("bug\n")
    (round_dir / "repro" / "ghost.sh").write_text("true\n")
    base = {"repo": "app", "profile": "fake", "severity": "major", "probe": 1}
    (round_dir / "findings.json").write_text(json.dumps({"findings": [
        {**base, "id": "crash", "script": "real.sh"}, {**base, "id": "ghost", "script": "ghost.sh"},
        {**base, "id": "escape", "script": "../findings.json"}], "notes": ["a choice"]}))
    return 0.5


def run(meta, agent=agent):
    return qa.Round(meta, "f1", agent=agent, sandbox=Fake).run()


def test_round_confirms_keeps_and_reruns_findings(meta):
    first = run(meta)
    assert [f["id"] for f in first["new"]] == ["r01-crash"] and len(first["rejected"]) == 2
    assert not first["passed"] and first["metrics"][0]["ok"] and first["metrics"][0]["value"] == 3
    assert Fake.live == 0
    assert "r01-crash" in (meta / "features/f1/rounds/01/report.md").read_text()

    def quiet(prompt, round_dir):
        return 0.1

    second = run(meta, quiet)  # the found reproduction is rerun, and the approval still holds
    assert sorted(c["id"] for c in second["cases"]) == ["A1", "r01-crash"]
    assert [f["id"] for f in second["open"]] == ["r01-crash"]
    assert second["metrics"][0]["previous"] == 3

    (meta / "features/f1/protected/found/r01-crash.sh").write_text("true\n")
    with pytest.raises(qa.RoundError, match="changed"):
        run(meta, quiet)


def test_refuses_changed_charter_and_tears_down_on_failure(meta):
    def boom(prompt, round_dir):
        raise qa.RoundError("agent died")

    with pytest.raises(qa.RoundError, match="agent died"):
        run(meta, boom)
    assert Fake.live == 0
    (meta / "features/f1/protected/a1.sh").write_text("true\n")
    with pytest.raises(qa.RoundError, match="a1.sh"):
        run(meta)


def test_case_must_name_its_profile(meta):
    f = meta / "features/f1/charter.yaml"
    f.write_text(CHARTER.replace(", profile: real", ""))
    with pytest.raises(fc.CharterError, match="profile"):
        fc.validate(meta / "features/f1", meta)


def test_probe_limits(tmp_path):
    (tmp_path / "probe.json").write_text(json.dumps(
        {"count": 0, "max_probes": 5, "patience": 2, "targets": {"a:b": {"ssh": ["true"], "env": {}}}}))
    assert [qa.probe(tmp_path, "a:b", ["ls"]) for _ in range(3)] == [0, 0, 3]
    (tmp_path / "findings.json").write_text('{"findings": [{"probe": 2}]}')
    assert qa.probe(tmp_path, "a:b", ["ls"]) == 0


def reports(*findings, scripts={}):
    """An agent that reports these findings; `scripts` maps a file name to its text."""
    def agent(prompt, round_dir):
        agent.prompt = prompt
        for name, text in scripts.items():
            (round_dir / "repro" / name).write_text(text)
        base = {"repo": "app", "profile": "fake", "severity": "minor"}
        (round_dir / "findings.json").write_text(json.dumps({"findings": [{**base, **f} for f in findings]}))
        return 0.1
    return agent


def recorded(meta):
    return sorted(p.stem for p in (meta / "features/f1/protected/found").glob("*.json"))


def test_same_bug_is_recorded_once(meta):
    run(meta, reports({"id": "typo", "script": "a.sh"}, scripts={"a.sh": "bug\n"}))
    again = reports({"id": "typo", "script": "b.sh"},  # same slug
                    {"id": "r01-typo", "profile": "real", "script": "c.sh"},  # full id, other profile
                    {"id": "other-name", "script": "d.sh", "same_as": "r01-typo", "severity": "major"},
                    {"id": "copied", "script": "e.sh"},  # same script
                    scripts={"b.sh": "bug 2\n", "c.sh": "bug 3\n", "d.sh": "bug 4\n", "e.sh": "bug\n"})
    second = run(meta, again)
    assert "r01-typo [minor] app:fake, fails now" in again.prompt
    assert recorded(meta) == ["r01-typo"] and not second["new"] and len(second["rejected"]) == 4
    assert [(f["id"], f["severity"]) for f in second["open"]] == [("r01-typo", "major")] and not second["passed"]
    third = run(meta, reports())  # the higher severity is kept and the approval still holds
    assert [(f["id"], f["severity"]) for f in third["open"]] == [("r01-typo", "major")] and len(third["cases"]) == 2


def test_report_of_a_fixed_looking_bug_is_rechecked(meta, monkeypatch):
    run(meta, reports({"id": "flaky", "script": "a.sh"}, scripts={"a.sh": "bug\n"}))
    real, seen = qa.run_check, []

    def flaky(sb, script):
        result = real(sb, script)
        if script.name.startswith("r01-"):
            seen.append(1)
            result["exit"] = int(len(seen) == 3)  # passes as a case, fails once when rerun
        return result

    monkeypatch.setattr(qa, "run_check", flaky)
    again = reports({"id": "flaky", "script": "b.sh"}, scripts={"b.sh": "bug again\n"})
    second = run(meta, again)
    assert "r01-flaky [minor] app:fake, passes now" in again.prompt
    assert recorded(meta) == ["r01-flaky"] and not second["new"]
    assert [(f["id"], f["failure_rate"]) for f in second["open"]] == [("r01-flaky", 0.33)]


def test_report_the_old_check_misses_is_recorded(meta):
    run(meta, reports({"id": "typo", "script": "a.sh"}, scripts={"a.sh": "bug\n"}))
    found = meta / "features/f1/protected/found/r01-typo.sh"
    state = meta / "features/f1/state.json"
    found.write_text("true\n")  # as if fixed
    data = json.loads(state.read_text())
    data["found"]["protected/found/r01-typo.sh"] = qa._sha(found)
    state.write_text(json.dumps(data))
    second = run(meta, reports({"id": "typo", "script": "b.sh"}, scripts={"b.sh": "bug elsewhere\n"}))
    assert recorded(meta) == ["r01-typo", "r02-typo"] and [f["id"] for f in second["open"]] == ["r02-typo"]


def test_duplicates_already_on_record_are_listed_once(meta):
    run(meta, reports({"id": "typo", "script": "a.sh"}, scripts={"a.sh": "bug\n"}))
    found = meta / "features/f1/protected/found"
    state = meta / "features/f1/state.json"
    data = json.loads(state.read_text())
    side = json.loads((found / "r01-typo.json").read_text())
    (found / "r02-typo.sh").write_text("bug\n")
    (found / "r02-typo.json").write_text(json.dumps({**side, "id": "r02-typo", "script": "r02-typo.sh"}))
    for p in found.glob("r02-*"):
        data["found"][f"protected/found/{p.name}"] = qa._sha(p)
    state.write_text(json.dumps(data))
    assert [f["id"] for f in run(meta, reports())["open"]] == ["r01-typo"]


def test_a_failing_acceptance_case_is_not_filed_again(meta):
    a1 = meta / "features/f1/protected/a1.sh"
    a1.write_text("bug\n")
    state = json.loads((meta / "features/f1/state.json").read_text())
    state["charter"]["hashes"] = fc.hashes(meta / "features/f1", meta)
    (meta / "features/f1/state.json").write_text(json.dumps(state))
    agent_ = reports({"id": "A1", "profile": "real", "script": "a.sh"}, scripts={"a.sh": "bug\n"})
    result = run(meta, agent_)
    assert "A1: acceptance case, fails now" in agent_.prompt
    assert not recorded(meta) and [f["id"] for f in result["open"]] == ["A1"]


def test_minor_rounds_is_an_optional_stop_key(meta):
    f = meta / "features/f1/charter.yaml"
    f.write_text(CHARTER.replace("quiet_rounds: 1", "quiet_rounds: 1, minor_rounds: 3"))
    assert fc.validate(meta / "features/f1", meta)["stop"]["minor_rounds"] == 3
    f.write_text(CHARTER.replace("quiet_rounds: 1", "quiet_rounds: 1, minor_rounds: 0"))
    with pytest.raises(fc.CharterError, match="minor_rounds"):
        fc.validate(meta / "features/f1", meta)


COVERAGE = """coverage:
  - {item: "a | b", case: A1}
  - {item: second, case: [A1]}
  - {item: later, case: not in this build}
"""


def recharter(meta, text):
    feature = meta / "features/f1"
    (feature / "charter.yaml").write_text(text)
    (feature / "state.json").write_text(json.dumps({"charter": {"hashes": fc.hashes(feature, meta)}}))


def reviewer(marks, usability=()):
    def play(prompt, round_dir):
        if round_dir.name == "review":
            assert "second" in prompt and "later" not in prompt
            (round_dir / "review.json").write_text(json.dumps({"items": marks}))
            return 0.2
        shot = round_dir / "results/explore/app-real/shot.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        shot.write_text("png")
        (round_dir / "findings.json").write_text(json.dumps({"findings": [], "usability": list(usability)}))
        return 0.1
    return play


def test_design_review_and_usability_become_findings(meta):
    recharter(meta, CHARTER.replace("{sandbox: [real, fake]}", "{sandbox: [real, fake], real: real}") + COVERAGE)
    ux = {"repo": "app", "profile": "real", "severity": "blocker", "observed": "cannot find export",
          "screenshot": "results/explore/app-real/shot.png"}
    r = run(meta, reviewer([{"n": 1, "status": "met"}, {"n": 2, "status": "partial", "reason": "no header"}],
                           [{**ux, "id": "nav"}, {**ux, "id": "fake-data", "profile": "fake"},
                            {**ux, "id": "no-shot", "screenshot": "../../charter.yaml"}]))
    assert [(f["id"], f["severity"]) for f in r["open"]] == [("ux-nav", "major"), ("design-2", "major")]
    assert not r["passed"] and len(r["rejected"]) == 2 and Fake.live == 0
    assert "partial: second (no header)" in (meta / "features/f1/rounds/01/report.md").read_text()

    r = run(meta, reviewer([{"n": 1, "status": "met"}, {"n": 2, "status": "met"}]))
    assert r["passed"] and not r["open"]
    with pytest.raises(qa.RoundError, match="every item"):
        run(meta, reviewer([{"n": 1, "status": "met"}]))


def test_no_design_review_while_a_case_fails(meta):
    recharter(meta, CHARTER + COVERAGE)
    (meta / "features/f1/protected/a1.sh").write_text("bug\n")
    recharter(meta, CHARTER + COVERAGE)

    def only_explore(prompt, round_dir):
        assert round_dir.name != "review"
        return 0

    assert run(meta, only_explore)["review"] is None


@pytest.mark.parametrize("real,ok", [("real", False), ("fake", True)])
def test_speed_limit_holds_on_the_real_profile_only(meta, real, ok):
    # the case runs in `real` and takes 3; with `fake` as the real profile there is no case to measure it
    text = CHARTER.replace("{sandbox: [real, fake]}", f"{{sandbox: [real, fake], real: {real}}}")
    text = text.replace('max: {"10": 5}', 'max: {"10": 2}, measured_on: real')
    (meta / "features/f1/charter.yaml").write_text(text)
    if ok:
        with pytest.raises(fc.CharterError, match="measured_on: real"):
            fc.validate(meta / "features/f1", meta)
    else:
        recharter(meta, text)
        assert run(meta, lambda p, d: 0)["metrics"][0]["ok"] is ok


@pytest.mark.parametrize("extra,why", [("coverage: [{item: x, case: A9}]", "acceptance ids"),
                                       ("coverage: []", "non-empty"),
                                       ("coverage: [{item: x}]", "text item and a case"),
                                       ("design: [../x.md]", "design")])
def test_bad_coverage_is_refused(meta, extra, why):
    (meta / "features/f1/charter.yaml").write_text(CHARTER + extra + "\n")
    with pytest.raises(fc.CharterError, match=why):
        fc.validate(meta / "features/f1", meta)
