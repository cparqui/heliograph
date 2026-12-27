"""One real round trip on Docker: up, SSH, isolation, down. Skipped when Docker is unavailable."""
import tempfile
import os
import json
import shutil
import socket
import subprocess
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pathlib import Path

import pytest

from sandbox.__main__ import main
from sandbox.backend import BROWSER_IMAGE, ContainerBackend
from sandbox.lifecycle import Sandbox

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


@pytest.mark.skipif(not docker_available(), reason="Docker is unavailable")
def test_ports_and_data(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HELIOGRAPH_SANDBOX_DIR", str(tmp_path / "state"))
    data, repo = tmp_path / "data", tmp_path / "repo"
    data.mkdir()
    (data / "f").write_text("real\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = ("echo changed > copied/f; if echo x > /mnt/ro/f; then exit 1; fi; "
              f"nohup python3 -m http.server {port} -d copied >/dev/null 2>&1 &")
    profile = {"image": "python:3.12-slim", "ports": [port], "up": ["sh", "-c", server],
               "data": [{"from": str(data), "to": "copied"}, {"from": str(data), "to": "/mnt/ro", "mode": "ro"}],
               "ready": ["python3", "-c",
                         f"import urllib.request as u; u.urlopen('http://127.0.0.1:{port}/f')"]}
    (repo / ".heliograph").mkdir(parents=True)
    (repo / ".heliograph" / "sandbox.yaml").write_text(json.dumps({"default": "web", "profiles": {"web": profile}}))
    for args in (["init", "-b", "main"], ["add", "."], ["commit", "-m", "init"]):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                       capture_output=True)
    name = f"web-{tmp_path.parent.name}-{tmp_path.name}".lower()
    try:
        assert main(["up", "--repo", str(repo), "--name", name]) == 0, capsys.readouterr().err
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/f", timeout=10).read() == b"changed\n"
        assert (data / "f").read_text() == "real\n"
    finally:
        main(["down", name])


@pytest.mark.skipif(not docker_available(), reason="Docker is unavailable")
def test_sources_container_root_cannot_read(tmp_path, monkeypatch):
    """Mode 600 under NFS root squash. HG_SQUASHED_DIR names a directory on such a filesystem."""
    base = os.environ.get("HG_SQUASHED_DIR") or str(Path(__file__).parent)
    with tempfile.TemporaryDirectory(dir=base, prefix=".hg-squash-") as top:
        probe = Path(top) / "probe"
        probe.write_text("x")
        probe.chmod(0o600)
        if subprocess.run(["docker", "run", "--rm", "--network", "none", "--mount",
                           f"type=bind,src={top},dst=/p,readonly", "python:3.12-slim", "cat", "/p/probe"],
                          capture_output=True).returncode == 0:
            pytest.skip("container root can read mode 600 files here; set HG_SQUASHED_DIR")
        repo, data = Path(top) / "repo", Path(top) / "data"
        data.mkdir(parents=True)
        repo.mkdir()
        for f in (data / "f", data / "one", repo / ".env.sandbox"):
            f.write_text("private\n")
            f.chmod(0o600)
        data.chmod(0o700)
        check = ("cat copied/f single /mnt/ro/f /mnt/one .env.sandbox && "
                 "! (echo x > /mnt/ro/f) && ! (echo x > /mnt/one) && ! (echo x > /sandbox/env/.env.sandbox)")
        profile = {"image": "python:3.12-slim", "env_files": [".env.sandbox"], "test": ["sh", "-c", check],
                   "data": [{"from": str(data), "to": "copied"}, {"from": str(data / "one"), "to": "single"},
                            {"from": str(data), "to": "/mnt/ro", "mode": "ro"},
                            {"from": str(data / "one"), "to": "/mnt/one", "mode": "ro"}]}
        (repo / ".heliograph").mkdir()
        (repo / ".heliograph/sandbox.yaml").write_text(json.dumps({"default": "a", "profiles": {"a": profile}}))
        for args in (["init", "-b", "main"], ["add", ".heliograph"], ["commit", "-m", "init"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                           capture_output=True)
        monkeypatch.setenv("HELIOGRAPH_SANDBOX_DIR", str(tmp_path / "state"))
        with Sandbox(repo, config_ref="main") as box:
            name = box.instance.name
            result = box.test()
        assert result.returncode == 0, result.stderr
        assert result.stdout.count("private") == 5
        assert (data / "f").stat().st_mode & 0o777 == 0o600
        left = subprocess.run(["docker", "volume", "ls", "-q", "--filter", f"label=heliograph.sandbox={name}"],
                              capture_output=True, text=True)
        assert left.stdout == ""


@pytest.mark.skipif(not docker_available(), reason="Docker is unavailable")
def test_results_under_root_squash(tmp_path, monkeypatch):
    """HG_SQUASHED_DIR names a directory on a root-squashed filesystem."""
    base = os.environ.get("HG_SQUASHED_DIR") or str(Path(__file__).parent)
    with tempfile.TemporaryDirectory(dir=base, prefix=".hg-squash-") as top:
        results, repo = Path(top) / "results", Path(top) / "repo"
        Path(top).chmod(0o755)  # Docker itself must be able to reach the mount
        results.mkdir()
        results.chmod(0o755)
        if subprocess.run(["docker", "run", "--rm", "--network", "none", "--mount",
                           f"type=bind,src={results},dst=/p", "python:3.12-slim", "touch", "/p/probe"],
                          capture_output=True).returncode == 0:
            pytest.skip("container root can write here; set HG_SQUASHED_DIR")
        write = ("mkdir -p /results/a/b && echo deep > /results/a/b/f && echo top > /results/top && "
                 "(umask 077; mkdir /results/private && echo p > /results/private/f)")
        profile = {"image": "python:3.12-slim", "test": ["sh", "-c", write]}
        (repo / ".heliograph").mkdir(parents=True)
        (repo / ".heliograph/sandbox.yaml").write_text(json.dumps({"default": "a", "profiles": {"a": profile}}))
        for args in (["init", "-b", "main"], ["add", "."], ["commit", "-m", "init"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                           capture_output=True)
        monkeypatch.setenv("HELIOGRAPH_SANDBOX_DIR", str(tmp_path / "state"))
        with Sandbox(repo, config_ref="main", results_dir=results) as sb:
            p = sb.test()
            assert p.returncode == 0, p.stderr
            assert (results / "a/b/f").read_text() == "deep\n" and (results / "top").read_text() == "top\n"
        assert (results / "private/f").read_text() == "p\n"
        shutil.rmtree(results)  # the host user can delete everything
        assert Path(top).stat().st_mode & 0o777 == 0o755


@pytest.mark.skipif(not docker_available(), reason="Docker is unavailable")
def test_browser_image_runs_the_tests_offline():
    """The committed tree, as a sandbox gets it (no .git), passes tests/channels in the browser image."""
    root = Path(__file__).parents[2]
    image = ContainerBackend()._image(BROWSER_IMAGE)
    tree = subprocess.run(["git", "-C", str(root), "archive", "--format=tar", "HEAD"], check=True,
                          capture_output=True).stdout
    p = subprocess.run(["docker", "run", "--rm", "-i", "--init", "--network", "none", "--entrypoint", "sh", image, "-c",
                        "mkdir /work && tar -xf - -C /work && cd /work && python3 -m pytest tests/channels -q"],
                       input=tree, capture_output=True, timeout=600)
    assert p.returncode == 0, (p.stdout + p.stderr).decode(errors="replace")[-4000:]


_PROBE = """
import json, socket, sys
def reach(host, port):
    try:
        socket.create_connection((host, port), 5).close()
        return True
    except OSError:
        return False
print(json.dumps([reach(h, p) for h, p in json.loads(sys.argv[1])]))
"""


def _docker(*args) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout.strip()


def _gateway_of(network: str) -> str:
    return _docker("network", "inspect", "-f", "{{(index .IPAM.Config 0).Gateway}}", network)


def _host_address() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))  # picks the outgoing address; nothing is sent
        return s.getsockname()[0]


@pytest.mark.skipif(not docker_available(), reason="Docker is unavailable")
def test_allow_list(tmp_path, monkeypatch):
    """Needs the internet (pypi.org), from the host and the gateways."""
    monkeypatch.setenv("HELIOGRAPH_SANDBOX_DIR", str(tmp_path / "state"))
    tag = f"hg-it-{os.getpid()}"
    net, db, name = f"{tag}-net", f"{tag}-db", f"{tag}-sb"
    servers = []
    for _ in range(2):  # services on this host: one listed, one not
        server = ThreadingHTTPServer(("0.0.0.0", 0), BaseHTTPRequestHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
    listed, unlisted = (s.server_address[1] for s in servers)
    try:
        _docker("network", "create", net)
        _docker("run", "-d", "--name", db, "--network", net, "python:3.12-slim", "python3", "-m", "http.server", "5432")
        build = ["sh", "-ec", "pip install --no-cache-dir six==1.17.0; "
                 f"python3 /work/probe.py '{json.dumps([['pypi.org', 443], ['host.local', listed]])}' > /results/build"]
        profile = {"image": "python:3.12-slim", "limits": {"cpus": 1, "memory": "512M", "minutes": 10},
                   "network": {"docker": [net], "hosts": [f"host.local:{listed}"],
                               "build_hosts": ["pypi.org:443", "files.pythonhosted.org:443"]},
                   "build": build}
        repo = tmp_path / "repo"
        (repo / ".heliograph").mkdir(parents=True)
        (repo / ".heliograph" / "sandbox.yaml").write_text(json.dumps({"default": "a", "profiles": {"a": profile}}))
        (repo / "probe.py").write_text(_PROBE)
        for args in (["init", "-b", "main"], ["add", "."], ["commit", "-m", "init"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                           capture_output=True)

        with Sandbox(repo, name=name) as sb:
            def probe(targets):
                p = sb.run(["python3", "probe.py", json.dumps(targets)])
                assert p.returncode == 0, p.stderr
                return dict(zip((f"{h}:{port}" for h, port in targets), json.loads(p.stdout)))

            addresses = [_gateway_of(f"hg-sandbox-{name}-net"), _gateway_of(net), _gateway_of("bridge"),
                         _host_address()]
            closed = [["1.1.1.1", 443], ["pypi.org", 443], ["example.com", 443], ["host.local", unlisted],
                      *([a, p] for a in addresses for p in (listed, unlisted))]

            def check():
                assert probe([["host.local", listed], [db, 5432]]) == {f"host.local:{listed}": True,
                                                                       f"{db}:5432": True}
                assert not any(probe(closed).values()), probe(closed)

            check()  # before the build
            sb.build()
            assert Path(sb.instance.results_dir, "build").read_text().strip() == "[true, false]"
            assert sb.run(["python3", "-c", "import six"]).returncode == 0
            check()  # and after it
            caps = int(sb.run(["sh", "-c", "grep CapEff /proc/self/status"]).stdout.split()[1], 16)
            assert not caps & (1 << 12 | 1 << 13)  # NET_ADMIN, NET_RAW: the routes cannot be undone
    finally:
        for s in servers:
            s.shutdown()
        subprocess.run(["docker", "rm", "-f", db], capture_output=True)
        subprocess.run(["docker", "network", "rm", net], capture_output=True)
    assert not _docker("ps", "-aq", "-f", f"label=heliograph.sandbox={name}")
    assert not _docker("ps", "-aq", "-f", f"label=heliograph.gateway={name}")
    assert not _docker("network", "ls", "-q", "-f", f"label=heliograph.sandbox={name}")
