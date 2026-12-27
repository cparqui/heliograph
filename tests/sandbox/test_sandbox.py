"""Sandbox config and lifecycle, with a fake docker/ssh runner."""
import json
import os
import signal
import subprocess
from pathlib import Path

import pytest

from sandbox import ConfigError, ContainerBackend, Sandbox, SandboxError, down, load_profile, parse, up
from sandbox.__main__ import main

CONFIG = """
default: unit
profiles:
  unit:
    image: python:3.12
    limits: {cpus: 2, memory: 1G, minutes: 5}
    env: {A: "1"}
    env_files: [.env.sandbox]
    build: [make, build]
    up: [make, up]
    ready: [make, ready]
    seed: [make, seed]
    test: [make, test]
    down: [make, down]
  net:
    extends: unit
    network: {allow: ["*"]}
    limits: {disk: 5G}
    env: {B: "2"}
  stack:
    extends: unit
    backend: vm
"""


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                   capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIOGRAPH_SANDBOX_DIR", str(tmp_path / "state"))
    r = tmp_path / "repo"
    (r / ".heliograph").mkdir(parents=True)
    (r / ".heliograph" / "sandbox.yaml").write_text(CONFIG)
    git(r, "init", "-b", "main")
    git(r, "add", ".")
    git(r, "commit", "-m", "init")
    (r / ".env.sandbox").write_text("TOKEN=test\n")
    return r


class Fake:
    """Records every command. `fail` maps a substring of the command to (stderr, times)."""

    def __init__(self):
        self.calls, self.fail, self.raise_on = [], {}, {}
        self.probe_owner = "0\n"

    def __call__(self, argv, input=None, timeout=None):
        line = " ".join(argv)
        self.calls.append(line)
        if argv[0] == "ssh-keygen":
            Path(argv[-1]).write_text("key")
            Path(argv[-1] + ".pub").write_text("pub")
        for needle, exc in list(self.raise_on.items()):
            if needle in line:
                del self.raise_on[needle]
                exc() if callable(exc) and not isinstance(exc, type) else None
                raise exc
        for needle, (err, times) in self.fail.items():
            if needle in line and times:
                self.fail[needle] = (err, times - 1)
                return subprocess.CompletedProcess(argv, 1, "", err)
        out = "PATH=/usr/bin\0HOME=/root\0" if line.endswith("env -0") else ""
        if "stat -c %u" in line:
            out = self.probe_owner
        if argv[:2] == ["docker", "inspect"]:
            out = "sha256:img\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    def having(self, text):
        return [c for c in self.calls if text in c]


@pytest.fixture
def fake():
    return Fake()


def test_extends_and_default(repo):
    p = load_profile(repo)
    assert (p.name, p.allow, p.limits["cpus"]) == ("unit", (), 2)
    n = load_profile(repo, "net")
    assert n.limits == {"cpus": 2, "memory": "1G", "disk": "5G", "minutes": 5}
    assert n.env == {"A": "1", "B": "2"} and n.commands == p.commands


def test_config_comes_from_main_not_the_working_tree(repo):
    cfg = repo / ".heliograph" / "sandbox.yaml"
    cfg.write_text(CONFIG.replace("cpus: 2", "cpus: 64"))
    assert load_profile(repo).limits["cpus"] == 2
    git(repo, "checkout", "-b", "feature")
    git(repo, "commit", "-am", "loosen")
    git(repo, "tag", "main")
    assert load_profile(repo).limits["cpus"] == 2


@pytest.mark.parametrize("old,new", [
    ("default: unit", "default: unit\nextra: 1"),
    ("    image: python:3.12", "    image: python:3.12\n    privileged: true"),
    ("cpus: 2", "gpus: 2"),
    ("memory: 1G", "memory: lots"),
    ("minutes: 5", "minutes: 0"),
    ("[.env.sandbox]", "[../secrets]"),
    ("[make, build]", "make build"),
    ("default: unit", "default: nope"),
    ("  unit:\n", "  unit:\n    extends: net\n"),
    ('network: {allow: ["*"]}', "network: {mode: host}"),
    ("python:3.12", '"x\\nRUN y"'),
])
def test_bad_config_is_rejected(old, new):
    with pytest.raises(ConfigError):
        parse(CONFIG.replace(old, new, 1))


def test_gpus_are_off_by_default_and_inherited():
    text = CONFIG + "  gpu: {extends: unit, gpus: all}\n  two: {extends: gpu, gpus: 2}\n  none: {extends: gpu, gpus: 0}\n"
    assert [parse(text, n).gpus for n in ("unit", "gpu", "two", "none")] == ["", "all", "2", ""]


@pytest.mark.parametrize("value", ["true", "yes", "-1", "1.5", "'1'", "'device=0'", "[0]", "null"])
def test_bad_gpus_is_rejected(value):
    with pytest.raises(ConfigError, match="gpus"):
        parse(CONFIG + f"  gpu: {{extends: unit, gpus: {value}}}\n", "unit")


@pytest.mark.parametrize("value", ["all", "2", None])
def test_gpus_reach_only_the_sandbox_container(repo, fake, value):
    if value:
        (repo / ".heliograph" / "sandbox.yaml").write_text(CONFIG.replace("    env_files:", f"    gpus: {value}\n    env_files:"))
        git(repo, "commit", "-am", "gpus")
    fake.fail = {"image inspect": ("no such image", 9)}  # so the image is built too
    with sandbox(repo, fake) as sb:
        sb.deploy()
    with_gpus = [c for c in fake.calls if "--gpus" in c]
    if value is None:
        assert not with_gpus
    else:
        assert len(with_gpus) == 1 and with_gpus[0].startswith(f"docker run --gpus {value} -d ")
    assert any(c.startswith("docker build") for c in fake.calls)
    assert any(c.startswith("docker run --rm") for c in fake.calls)  # the helpers did run


def sandbox(repo, fake, **kw):
    return Sandbox(repo, backend=ContainerBackend(fake), name="t1", **kw)


def test_lifecycle_and_container_options(repo, fake):
    with sandbox(repo, fake) as sb:
        sb.deploy()
        assert sb.test().returncode == 0
        key = Path(sb.instance.state_dir) / "key"
        assert f"-i {key}" in fake.having("ssh -F")[0]
    run = fake.having("docker run")[0]
    for part in ("--network none", "--cpus 2", "--memory 1G", "--memory-swap 1G",
                 "dst=/sandbox/env,readonly,volume-nocopy", "dst=/results"):
        assert part in run
    assert run.count("--mount") == 2 and "docker.sock" not in run and "--privileged" not in run
    order = [c.rsplit(" make ", 1)[1] for c in fake.calls if " make " in c]
    assert order == ["build", "up", "ready", "seed", "test", "down"]
    assert fake.having("docker rm -f") and "docker volume rm" not in fake.calls[-1] and not Path(sb.instance.state_dir).exists()


def test_network_allowed_and_disk_unsupported(repo, fake):
    fake.fail["--storage-opt"] = ("--storage-opt is supported only for ...", 1)
    with sandbox(repo, fake, profile="net") as sb:
        assert sb.instance.unenforced == ["network", "disk"]
    assert all("--network bridge" in c for c in fake.having("docker run -d"))


def test_host_allow_list_fails_closed(repo, fake):
    git(repo, "checkout", "-q", "main")
    (repo / ".heliograph" / "sandbox.yaml").write_text(CONFIG.replace('["*"]', '["pypi.org"]'))
    git(repo, "commit", "-am", "hosts")
    with pytest.raises(ConfigError):
        sandbox(repo, fake, profile="net").__enter__()
    assert not fake.having("docker run")


def test_env_file_symlink_outside_repo_is_refused(repo, fake):
    (repo / ".env.sandbox").unlink()
    (repo / ".env.sandbox").symlink_to("/etc/hostname")
    with pytest.raises(SandboxError):
        sandbox(repo, fake).__enter__()
    assert not fake.having("docker run")


def test_vm_backend_not_implemented(repo):
    with pytest.raises(ConfigError):
        Sandbox(repo, profile="stack")


@pytest.mark.parametrize("needle", ["docker run", "tar -x", "make build"])
def test_teardown_on_failure(repo, fake, needle):
    fake.fail[needle] = ("boom", 99)
    with pytest.raises(SandboxError):
        with sandbox(repo, fake) as sb:
            sb.deploy()
    assert fake.having("docker rm -f")
    assert not (Path(repo).parent / "state" / "instances" / "t1").exists()


@pytest.mark.parametrize("needle", ["docker build", "make build"])
def test_teardown_on_interrupt(repo, fake, needle):
    fake.fail["image inspect"] = ("missing", 1)
    before = signal.getsignal(signal.SIGTERM)
    fake.raise_on[needle] = lambda: signal.raise_signal(signal.SIGTERM)
    with pytest.raises(KeyboardInterrupt):
        with sandbox(repo, fake) as sb:
            sb.deploy()
    assert fake.having("docker rm -f")
    assert signal.getsignal(signal.SIGTERM) is before


def test_ready_retries(repo, fake, monkeypatch):
    monkeypatch.setattr("sandbox.lifecycle.READY_INTERVAL_S", 0)
    fake.fail["make ready"] = ("not yet", 2)
    with sandbox(repo, fake) as sb:
        sb.ready()
    assert len(fake.having("make ready")) == 3


def test_up_stays_until_down_and_name_is_not_reused(repo, fake):
    sb = up(repo, backend=ContainerBackend(fake), name="t1")
    assert not fake.having("docker rm")
    assert fake.having("docker run")[0].endswith(str(2**31 - 1))
    with pytest.raises(SandboxError, match="already exists"):
        sandbox(repo, fake).__enter__()
    assert not fake.having("docker rm")
    assert down("t1", ContainerBackend(fake))
    assert fake.having("make down") and fake.having("docker rm -f")
    assert not down("t1", ContainerBackend(fake))
    assert Path(sb.instance.results_dir).is_dir()


def test_cli_errors(repo, capsys):
    assert main(["down", "nothing"]) == 1
    assert main(["up", "--repo", str(repo), "--profile", "nope"]) == 1
    assert "unknown profile" in capsys.readouterr().err


def test_ports_are_forwarded_on_localhost_only_when_kept(repo):
    cfg = repo / ".heliograph" / "sandbox.yaml"
    cfg.write_text(CONFIG.replace('env: {A: "1"}', 'env: {A: "1"}\n    ports: [8000, "9001:9000"]'))
    git(repo, "commit", "-am", "ports")
    spawned = []
    backend = ContainerBackend(Fake(), spawner=lambda argv, log: spawned.append(argv) or 0)
    with Sandbox(repo, backend=backend) as sb:
        sb.deploy()
    assert not spawned
    up(repo, backend=backend)
    assert "127.0.0.1:8000:127.0.0.1:8000" in spawned[0] and "127.0.0.1:9001:127.0.0.1:9000" in spawned[0]
    with pytest.raises(ConfigError):
        parse('default: a\nprofiles: {a: {image: x, ports: ["0.0.0.0:80:80"]}}')


@pytest.mark.parametrize("secret", [".env", "channels.yaml", ".env.prod"])
def test_data_never_brings_in_secrets(repo, tmp_path, secret):
    data = tmp_path / "data"
    data.mkdir()
    profile = parse(f"default: a\nprofiles: {{a: {{image: x, data: [{{from: {data}, to: d}}]}}}}")
    assert ContainerBackend._data_sources(profile, repo)[0][0] == data
    (data / secret).write_text("s")
    with pytest.raises(SandboxError, match="env_files"):
        ContainerBackend._data_sources(profile, repo)


def data_sources(repo, source, mode="copy"):
    profile = parse(json.dumps({"default": "a", "profiles": {"a": {"image": "x",
                    "data": [{"from": str(source), "to": "d", "mode": mode}]}}}))
    return ContainerBackend._data_sources(profile, repo)


@pytest.mark.parametrize("mode", ["copy", "ro"])
@pytest.mark.parametrize("named", [".claude/agents", ".claude/roles", ".claude/dispatch-logs",
                                   ".claude/agents/x/identity.md"])
def test_data_may_name_some_of_dot_claude(repo, named, mode):
    (repo / ".claude/agents/x").mkdir(parents=True)
    (repo / ".claude/agents/x/identity.md").write_text("x")
    (repo / ".claude/roles").mkdir()
    (repo / ".claude/dispatch-logs").mkdir()
    assert data_sources(repo, named, mode)


@pytest.mark.parametrize("named", [
    ".claude", ".claude/settings.json", ".claude/settings.local.json", ".claude/hooks",
    ".claude/agents/../settings.json", "holder", "alias", "linked", ".claude/agents/x",
])
def test_data_refuses_the_rest_of_dot_claude(repo, named):
    (repo / ".claude/agents/x").mkdir(parents=True)
    (repo / ".claude/hooks").mkdir()
    for f in ("settings.json", "settings.local.json"):
        (repo / ".claude" / f).write_text("{}")
    (repo / "holder/.claude/agents").mkdir(parents=True)  # nested inside a listed directory
    (repo / "alias").symlink_to(repo / ".claude/settings.json")
    (repo / "linked").mkdir()
    (repo / "linked/s").symlink_to(repo / ".claude/settings.json")
    (repo / ".claude/agents/x/.env").write_text("s")  # other secrets stay refused inside an allowed directory
    with pytest.raises(SandboxError, match="env_files"):
        data_sources(repo, named)


def box(repo, fake, tmp_path, **kw):
    return Sandbox(repo, results_dir=tmp_path / "results", backend=ContainerBackend(fake, lambda *a: 0), **kw)


@pytest.mark.parametrize("owner,squashed", [("0\n", False), ("65534\n", True), ("", True)])
def test_results_are_opened_only_where_root_is_squashed(repo, fake, tmp_path, owner, squashed):
    (tmp_path / "results").mkdir()
    (tmp_path / "results").chmod(0o700)
    mode = tmp_path.stat().st_mode
    fake.probe_owner = owner
    with box(repo, fake, tmp_path):
        pass
    assert (tmp_path / "results").stat().st_mode & 0o7777 == (0o2770 if squashed else 0o700)
    assert bool(fake.having(">> /etc/group")) == squashed
    assert tmp_path.stat().st_mode == mode
    calls = fake.calls
    removed = next(i for i, c in enumerate(calls) if c.startswith("docker rm"))
    handed_back = next(i for i, c in enumerate(calls) if "chown -R" in c)
    assert removed < handed_back  # nothing is still writing


def not_ready(repo, fake, tmp_path, monkeypatch):
    monkeypatch.setattr("sandbox.lifecycle.READY_INTERVAL_S", 10**6)  # one attempt
    fake.fail["make ready"] = ("", 1)
    with box(repo, fake, tmp_path) as sb, pytest.raises(SandboxError) as e:
        sb.deploy()
    return str(e.value)


def test_not_ready_shows_the_logs(repo, fake, tmp_path, monkeypatch):
    results = tmp_path / "results"
    results.mkdir()
    (results / "server.log").write_text("x" * 5000 + "\nboom: port in use\n")
    (tmp_path / "secret").write_text("do-not-show")
    (results / "link.log").symlink_to(tmp_path / "secret")
    os.mkfifo(results / "pipe.log")
    message = not_ready(repo, fake, tmp_path, monkeypatch)
    assert "not ready in time" in message and "boom: port in use" in message
    assert "do-not-show" not in message and len(message) < 3000


def test_not_ready_says_there_is_no_log(repo, fake, tmp_path, monkeypatch):
    assert f"there is no *.log in {tmp_path / 'results'}" in not_ready(repo, fake, tmp_path, monkeypatch)


def test_not_ready_when_the_ready_command_times_out(repo, fake, tmp_path):
    fake.raise_on["make ready"] = SandboxError("timed out after 1s")
    with box(repo, fake, tmp_path) as sb, pytest.raises(SandboxError, match="(?s)not ready.*timed out.*no \\*.log"):
        sb.deploy()


@pytest.mark.parametrize("network", [
    "{hosts: ['pypi.org']}",
    "{hosts: ['*.pypi.org:443']}",
    "{hosts: ['10.0.0.1:443']}",
    "{hosts: ['localhost:443']}",
    "{build_hosts: ['pypi.org:0']}",
    "{build_hosts: ['pypi.org:70000']}",
    "{docker: [host]}",
    "{docker: [bridge]}",
    "{allow: ['*'], hosts: ['pypi.org:443']}",
    "{allow: ['*'], docker: [db]}",
])
def test_bad_network_lists(network):
    with pytest.raises(ConfigError):
        parse(f"profiles: {{a: {{image: x, network: {network}}}}}", "a")


def test_network_lists():
    p = parse("profiles: {a: {image: x, network: {docker: [db], hosts: ['Host.Local:11434'], "
              "build_hosts: ['pypi.org:443']}}}", "a")
    assert (p.docker, p.hosts, p.build_hosts) == (("db",), (("host.local", 11434),), (("pypi.org", 443),))


def test_unrestricted_is_reported(repo, fake, capsys):
    with sandbox(repo, fake, profile="net"):
        pass
    assert "UNRESTRICTED" in capsys.readouterr().err
