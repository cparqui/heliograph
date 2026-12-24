import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import proc

pytestmark = pytest.mark.skipif(not Path("/proc").is_dir(), reason="needs /proc")

# starts a "server" holding the step's output, records its pid, then does what the test asks
STEP = """
import subprocess, sys, time
server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=sys.argv[2] == "escape")
open(sys.argv[1], "w").write(str(server.pid))
print("started", flush=True)
exec(sys.argv[3])
"""


def step_cmd(pidfile, where="group", then=""):
    return [sys.executable, "-c", STEP, str(pidfile), where, then]


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


@pytest.fixture(autouse=True)
def _short_grace(monkeypatch):
    monkeypatch.setattr(proc, "GRACE_S", 1.0)


@pytest.mark.parametrize("where", ["group", "escape"])
@pytest.mark.parametrize("then,rc", [("", 0), ("sys.exit(3)", 3)])
def test_server_is_stopped_when_step_ends(tmp_path, where, then, rc):
    said = []
    p = proc.run(step_cmd(tmp_path / "pid", where, then), "t", capture=True, timeout=30, log=said.append)
    pid = int((tmp_path / "pid").read_text())
    assert (p.returncode, p.stdout.strip()) == (rc, "started")
    assert not alive(pid)
    assert any(f"stopping pid {pid} " in m for m in said)


def test_timeout_stops_everything_even_if_sigterm_is_ignored(tmp_path):
    then = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    with pytest.raises(subprocess.TimeoutExpired):
        proc.run(step_cmd(tmp_path / "pid", "escape", then), "t", capture=True, timeout=2, log=lambda m: None)
    assert not alive(int((tmp_path / "pid").read_text()))


def test_stopping_the_caller_stops_the_step(tmp_path):
    pidfile = tmp_path / "pid"
    wrapper = subprocess.Popen([sys.executable, proc.__file__, *step_cmd(pidfile, "escape", "time.sleep(60)")])
    try:
        for _ in range(200):
            if pidfile.exists() and pidfile.read_text():
                break
            time.sleep(0.05)
        wrapper.send_signal(signal.SIGTERM)
        assert wrapper.wait(timeout=20) == 128 + signal.SIGTERM
        assert not alive(int(pidfile.read_text()))
    finally:
        wrapper.kill()


def test_processes_the_step_did_not_start_are_left_alone(tmp_path):
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        proc.run(step_cmd(tmp_path / "pid"), "t", capture=True, log=lambda m: None)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_nested_step_keeps_the_outer_marker(tmp_path):
    inner = [sys.executable, proc.__file__, *step_cmd(tmp_path / "pid", "escape", "time.sleep(60)")]
    with pytest.raises(subprocess.TimeoutExpired):
        proc.run(inner, "outer", timeout=2, log=lambda m: None)
    assert not alive(int((tmp_path / "pid").read_text()))
