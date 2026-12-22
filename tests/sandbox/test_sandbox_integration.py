"""One real round trip on Docker: up, SSH, isolation, down. Skipped when Docker is unavailable."""
import shutil
import subprocess

import pytest

from sandbox.__main__ import main

CONFIG = """
default: unit
profiles:
  unit:
    image: python:3.12-slim
    limits: {cpus: 1, memory: 512M, minutes: 10}
    env: {GREETING: "hello world"}
    env_files: [.env.sandbox]
    build: [sh, -c, 'cat code.txt .env.sandbox > /results/out; echo "$GREETING" >> /results/out']
    up: [python3, -c, "import socket; s=socket.socket(); s.settimeout(3); assert s.connect_ex(('1.1.1.1', 443))"]
    ready: [test, "!", -e, /var/run/docker.sock]
"""


def docker_available() -> bool:
    if not (shutil.which("docker") and shutil.which("ssh") and shutil.which("ssh-keygen")):
        return False
    return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0


@pytest.mark.skipif(not docker_available(), reason="Docker is unavailable")
def test_up_and_down(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HELIOGRAPH_SANDBOX_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    (repo / ".heliograph").mkdir(parents=True)
    (repo / ".heliograph" / "sandbox.yaml").write_text(CONFIG)
    (repo / "code.txt").write_text("code\n")
    for args in (["init", "-b", "main"], ["add", "."], ["commit", "-m", "init"]):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                       capture_output=True)
    (repo / ".env.sandbox").write_text("TOKEN=test\n")
    name = f"it-{tmp_path.parent.name}-{tmp_path.name}".lower()
    try:
        assert main(["up", "--repo", str(repo), "--name", name]) == 0, capsys.readouterr().err
        assert (tmp_path / "state" / "results" / name / "out").read_text() == "code\nTOKEN=test\nhello world\n"
    finally:
        main(["down", name])
    left = subprocess.run(["docker", "ps", "-aq", "-f", f"label=heliograph.sandbox={name}"], capture_output=True)
    assert left.stdout == b""
