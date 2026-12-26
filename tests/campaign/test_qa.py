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
