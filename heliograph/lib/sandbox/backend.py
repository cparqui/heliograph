"""Where a sandbox runs. A Backend can create an instance, wait for SSH, copy code in, run commands and destroy it.

The container backend uses no network port: SSH is carried over `docker exec` to an `sshd -i` inside the container,
so it works with networking off and nothing listens anywhere.
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import ConfigError, Profile

WORKDIR = "/work"
RESULTS = "/results"
ENV_DIR = "/sandbox/env"
SSH_WAIT_S = 60
BROWSER_IMAGE = "heliograph/browser"  # built from images/browser on first use
DATA_DIR = "/sandbox/data"
# Never brought in as data: secrets and channel config. env_files is the only way to pass any of them.
_SECRET = re.compile(r"^(\.env(\..*)?|channels\.ya?ml|hosts\.yml|\.ssh|gh|\.claude|\.netrc|\.git-credentials"
                     r"|.*telegram.*(\.(json|ya?ml|env|toml|token)))$", re.I)


class SandboxError(RuntimeError):
    pass


def run_process(argv: list[str], input: bytes | None = None, timeout: float | None = None):
    try:
        p = subprocess.run(argv, input=input, capture_output=True, timeout=timeout,
                           **({} if input is not None else {"stdin": subprocess.DEVNULL}))
    except subprocess.TimeoutExpired as e:
        raise SandboxError(f"timed out after {timeout:.0f}s: {shlex.join(argv)}") from e
    return subprocess.CompletedProcess(argv, p.returncode, p.stdout.decode(errors="replace"),
                                       p.stderr.decode(errors="replace"))


def run_detached(argv: list[str], log: Path) -> int:
    """Run a command that forks into the background (ssh -f); no pipes, so we do not wait on the child."""
    with open(log, "ab") as out:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, timeout=SSH_WAIT_S,
                              start_new_session=True).returncode


def _check_data(src: Path) -> None:
    home = Path.home().resolve()
    if home.is_relative_to(src):
        raise SandboxError(f"data {src} holds the home directory; list something narrower")
    if not src.exists():
        raise SandboxError(f"data {src} does not exist")
    for part in (src.relative_to(home) if src.is_relative_to(home) else src).parts:
        if _SECRET.match(part):
            raise SandboxError(f"data {src} is secret or channel config; only env_files may bring it in")
    for root, dirs, files in os.walk(src):
        for n in (*dirs, *files):
            p = Path(root) / n
            if _SECRET.match(n):
                raise SandboxError(f"data {src} contains {p}: secrets are only brought in through env_files")
            if not (p.is_symlink() or p.is_dir() or p.is_file()):
                raise SandboxError(f"data {src} contains a socket or device: {p}")


@dataclass
class Instance:
    """Everything needed to reach and remove an instance, also from a later process."""
    name: str
    state_dir: str
    results_dir: str
    env: dict = field(default_factory=dict)
    unenforced: list = field(default_factory=list)  # limits this host could not apply

    @property
    def container(self) -> str:
        return f"hg-sandbox-{self.name}"

    def to_dict(self) -> dict:
        return asdict(self)


class Backend(ABC):
    @abstractmethod
    def create(self, instance: Instance, profile: Profile, repo: Path, keep: bool = False) -> None: ...

    @abstractmethod
    def wait_ssh(self, instance: Instance) -> None: ...

    @abstractmethod
    def copy_in(self, instance: Instance, repo: Path, commit: str) -> None: ...

    @abstractmethod
    def run(self, instance: Instance, argv: list[str], timeout: float | None = None): ...

    @abstractmethod
    def destroy(self, instance: Instance) -> None: ...

    @abstractmethod
    def ssh_command(self, instance: Instance) -> list[str]: ...


_DOCKERFILE = """FROM {image}
USER root
RUN set -e; \\
    if command -v apt-get >/dev/null; then \\
      apt-get update; apt-get install -y --no-install-recommends openssh-server; rm -rf /var/lib/apt/lists/*; \\
    elif command -v apk >/dev/null; then apk add --no-cache openssh-server; \\
    else echo 'sandbox image needs apt-get or apk' >&2; exit 1; fi; \\
    sed -i 's/^root:!/root:*/' /etc/shadow; ssh-keygen -A; \\
    mkdir -p /run/sshd /root/.ssh; chmod 700 /root/.ssh
"""


class ContainerBackend(Backend):
    def __init__(self, runner=run_process, spawner=run_detached):
        self.runner, self.spawner = runner, spawner

    def _check(self, argv: list[str], **kw):
        p = self.runner(argv, **kw)
        if p.returncode != 0:
            raise SandboxError(f"{shlex.join(argv[:3])} failed ({p.returncode}): {p.stderr.strip()[-2000:]}")
        return p

    @staticmethod
    def _network(profile: Profile) -> str:
        if not profile.allow:
            return "none"
        if profile.allow == ("*",):
            return "bridge"
        # Docker cannot filter by destination; refuse rather than open more than was asked for.
        raise ConfigError(f"the container backend supports network.allow [] or ['*'], not {list(profile.allow)}")

    @staticmethod
    def _env_mounts(profile: Profile, repo: Path) -> list[str]:
        root, out = repo.resolve(), []
        for rel in profile.env_files:
            src = (root / rel).resolve()
            # A symlink in the checkout must not pull in other host files (or a socket).
            if not src.is_relative_to(root) or not src.is_file() or "," in str(src):
                raise SandboxError(f"env file {rel!r} is missing or is not a regular file inside {root}")
            out += ["--mount", f"type=bind,src={src},dst={ENV_DIR}/{rel},readonly"]
        return out

    @staticmethod
    def _data_mounts(profile: Profile, repo: Path) -> list[str]:
        out = []
        for i, d in enumerate(profile.data):
            src = (repo.resolve() / Path(d["from"]).expanduser()).resolve()
            _check_data(src)
            dst = d["to"] if d["mode"] == "ro" else f"{DATA_DIR}/{i}"
            out += ["--mount", f"type=bind,src={src},dst={dst},readonly,bind-nonrecursive=true"]
        return out

    def _image(self, base: str) -> str:
        if base == BROWSER_IMAGE:
            context = Path(__file__).parent / "images" / "browser"
            digest = hashlib.sha256(b"".join(p.read_bytes() for p in sorted(context.iterdir()) if p.is_file()))
            base = f"heliograph-browser:{digest.hexdigest()[:16]}"
            if self.runner(["docker", "image", "inspect", base]).returncode != 0:
                self._check(["docker", "build", "-t", base, str(context)], timeout=1800)
        dockerfile = _DOCKERFILE.format(image=base)
        tag = f"heliograph-sandbox:{hashlib.sha256(dockerfile.encode()).hexdigest()[:16]}"
        if self.runner(["docker", "image", "inspect", tag]).returncode != 0:
            self._check(["docker", "build", "-t", tag, "-"], input=dockerfile.encode(), timeout=900)
        return tag

    def create(self, instance, profile, repo, keep=False):
        network = self._network(profile)
        mounts = self._env_mounts(profile, repo) + self._data_mounts(profile, repo)
        results = Path(instance.results_dir).resolve()
        if "," in str(results):
            raise SandboxError(f"results directory must not contain a comma: {results}")
        results.mkdir(parents=True, exist_ok=True)
        key = Path(instance.state_dir) / "key"
        self._check(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", instance.name, "-f", str(key)])
        image = self._image(profile.image)
        lim = profile.limits
        # The container ends itself after `minutes`, in case nothing else does. Owner-started ones stay up.
        lifetime = 2**31 - 1 if keep else max(1, int(lim["minutes"] * 60))
        argv = ["docker", "run", "-d", "--init", "--name", instance.container,
                "--label", f"heliograph.sandbox={instance.name}", "--network", network,
                "--cpus", str(lim["cpus"]), "--memory", lim["memory"], "--memory-swap", lim["memory"],
                "--pids-limit", "4096", "--mount", f"type=bind,src={results},dst={RESULTS}", *mounts,
                "--entrypoint", "sleep"]
        tail = [image, str(lifetime)]
        disk = ["--storage-opt", f"size={lim['disk']}"] if lim["disk"] else []
        p = self.runner([*argv, *disk, *tail])
        if p.returncode != 0 and disk and "storage-opt" in p.stderr:
            print(f"sandbox: this Docker storage driver cannot limit disk; {lim['disk']} is NOT enforced",
                  file=sys.stderr)
            instance.unenforced.append("disk")
            self.runner(["docker", "rm", "-f", instance.container])
            self._check([*argv, *tail])
        elif p.returncode != 0:
            raise SandboxError(f"docker run failed: {p.stderr.strip()[-2000:]}")
        self._check(["docker", "exec", "-i", instance.container, "sh", "-c", "cat > /root/.ssh/authorized_keys"],
                    input=Path(f"{key}.pub").read_bytes())
        # SSH sessions do not inherit the image's ENV (PATH, JAVA_HOME, ...), so carry it over.
        image_env = dict(line.split("=", 1) for line in
                         self._check(["docker", "exec", instance.container, "env", "-0"]).stdout.split("\0")
                         if "=" in line)
        for k in ("HOME", "HOSTNAME"):
            image_env.pop(k, None)
        instance.env = {**image_env, **profile.env}
        for i, d in enumerate(profile.data):
            if d["mode"] == "copy":
                script = 'if [ -d "$1" ]; then mkdir -p "$2" && cp -a "$1/." "$2"; else mkdir -p "$(dirname "$2")" && cp -a "$1" "$2"; fi'
                self._check(["docker", "exec", instance.container, "sh", "-c", script, "sh", f"{DATA_DIR}/{i}", d["to"]])

    def forward(self, instance, ports):
        """Publish ports on the host's 127.0.0.1 by SSH forwarding, so the sandbox's network stays as it was.
        The forward ends by itself when the container is removed."""
        ssh = self.ssh_command(instance)
        opts = [a for h, c in ports for a in ("-L", f"127.0.0.1:{h}:127.0.0.1:{c}")]
        log = Path(instance.state_dir) / "forward.log"
        if self.spawner([*ssh[:-1], "-f", "-N", "-o", "ExitOnForwardFailure=yes", *opts, ssh[-1]], log) != 0:
            raise SandboxError(f"could not publish ports {[h for h, _ in ports]}: {log.read_text()[-500:] if log.exists() else ''}")

    def ssh_command(self, instance):
        proxy = shlex.join(["docker", "exec", "-i", instance.container, "/usr/sbin/sshd", "-i",
                            "-o", "PasswordAuthentication=no", "-o", "PermitRootLogin=prohibit-password"])
        opts = ["BatchMode=yes", "IdentitiesOnly=yes", "IdentityAgent=none", "ForwardAgent=no", "LogLevel=ERROR",
                "StrictHostKeyChecking=no", "UserKnownHostsFile=/dev/null",  # the transport is docker exec
                f"ProxyCommand={proxy}"]
        return ["ssh", "-F", "/dev/null", "-i", str(Path(instance.state_dir) / "key"),
                *(a for o in opts for a in ("-o", o)), "root@sandbox"]

    def wait_ssh(self, instance, timeout: float = SSH_WAIT_S):
        end = time.monotonic() + timeout
        while True:
            p = self.runner([*self.ssh_command(instance), "true"], timeout=timeout)
            if p.returncode == 0:
                return
            if time.monotonic() >= end:
                raise SandboxError(f"SSH to {instance.name} did not come up: {p.stderr.strip()[-500:]}")
            time.sleep(1)

    def copy_in(self, instance, repo, commit):
        """Copy the committed tree only: no untracked files, no .git."""
        p = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", commit], capture_output=True)
        if p.returncode != 0:
            raise SandboxError(f"git archive {commit} failed: {p.stderr.decode(errors='replace').strip()}")
        self._check([*self.ssh_command(instance), f"mkdir -p {WORKDIR} && tar -x -C {WORKDIR}"], input=p.stdout)
        # env files are mounted outside the tree and linked to where the repo expects them.
        link = 'for f; do mkdir -p "/work/$(dirname "$f")" && ln -sfn "/sandbox/env/$f" "/work/$f"; done'
        mounted = self._check(["docker", "exec", instance.container, "sh", "-c",
                               f"[ ! -d {ENV_DIR} ] || (cd {ENV_DIR} && find . -type f -print0)"]).stdout
        files = [f.removeprefix("./") for f in mounted.split("\0") if f]
        if files:
            self._check([*self.ssh_command(instance), shlex.join(["sh", "-c", link, "sh", *files])])

    def run(self, instance, argv, timeout=None):
        env = [f"{k}={v}" for k, v in instance.env.items()]
        remote = f"cd {WORKDIR} && exec {shlex.join(['env', *env, *argv])}"
        return self.runner([*self.ssh_command(instance), remote], timeout=timeout)

    def put(self, instance, path, content: bytes):
        """Write an executable file inside the instance."""
        q = shlex.quote(path)
        return self.runner([*self.ssh_command(instance),
                            f"mkdir -p $(dirname {q}) && cat > {q} && chmod 700 {q}"], input=content)

    def destroy(self, instance):
        # Give the results back to the host user; the code under test ran as root.
        self.runner(["docker", "exec", instance.container, "chown", "-R", f"{os.getuid()}:{os.getgid()}", RESULTS],
                    timeout=60)
        p = self.runner(["docker", "rm", "-f", "-v", instance.container], timeout=120)
        if p.returncode != 0 and "No such container" not in p.stderr:
            raise SandboxError(f"could not remove {instance.container}: {p.stderr.strip()}")
        shutil.rmtree(instance.state_dir, ignore_errors=True)


def backend_for(profile: Profile) -> Backend:
    if profile.backend == "container":
        return ContainerBackend()
    raise ConfigError(f"the {profile.backend!r} backend is not implemented yet")
