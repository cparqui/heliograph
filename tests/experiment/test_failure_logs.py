import sys

import pytest

from experiment import driver as xd


def git(root, *a):
    import subprocess
    return subprocess.run(["git", *a], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


def make(lab):
    git(lab, "checkout", "-q", "-b", "other")
    s = xd.Series(name="s1", lab_root=lab)
    s.dir.mkdir(parents=True, exist_ok=True)
    return s


def test_failed_log_survives_branch_switch(lab):
    s = make(lab)
    d = xd.Driver(s)
    rd = s.dir / "rounds" / "01"
    rd.mkdir(parents=True)
    cmd = [sys.executable, "-c", "print('ModuleNotFoundError: No module named zzz'); print('bye'); raise SystemExit(1)"]
    with pytest.raises(RuntimeError) as e:
        d.logged("run", cmd, rd / "run.log", 60)
    msg = str(e.value)
    assert msg.startswith("run failed: ModuleNotFoundError: No module named zzz (log: ")
    kept = xd.Path(msg.split("(log: ")[1].rstrip(")"))
    # what the next series does: sweep the folder into its branch, then switch away
    git(lab, "add", "-A")
    git(lab, "commit", "-qm", "sweep")
    git(lab, "checkout", "-q", "main")
    assert not (rd / "run.log").exists()
    assert "No module named zzz" in kept.read_text()


def test_missing_executable_is_reported(lab):
    s = make(lab)
    with pytest.raises(RuntimeError, match="run failed: error: .*no-such-bin"):
        xd.Driver(s).logged("run", ["no-such-bin"], s.dir / "run.log", 60)


def test_preflight(lab, monkeypatch):
    d = xd.Driver(make(lab))
    monkeypatch.setattr(d, "goals", lambda: {"preflight": "echo 'error: server lacks logprobs'; exit 1"})
    with pytest.raises(xd.Refused, match="preflight failed: error: server lacks logprobs"):
        d.preflight()
    monkeypatch.setattr(d, "goals", lambda: {"preflight": "true"})
    d.preflight()
    assert not (d.s.dir / "preflight.log").exists()
