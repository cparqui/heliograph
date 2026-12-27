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
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath

from . import gateway
from .config import ConfigError, Profile

WORKDIR = "/work"
RESULTS = "/results"
ENV_DIR = "/sandbox/env"
RO_DIR = "/sandbox/ro"
SSH_WAIT_S = 60
BROWSER_IMAGE = "heliograph/browser"  # built from images/browser on first use
# Never brought in as data: secrets and channel config. env_files is the only way to pass any of them.
_SECRET = re.compile(r"^(\.env(\..*)?|channels\.ya?ml|hosts\.yml|\.ssh|gh|\.claude|\.netrc|\.git-credentials"
                     r"|.*telegram.*(\.(json|ya?ml|env|toml|token)))$", re.I)
# The only parts of a .claude directory that data may name (and never env settings or anything else in it).
_CLAUDE_DATA = ("agents", "roles", "dispatch-logs")


class SandboxError(RuntimeError):
    pass


def run_process(argv: list[str], input=None, timeout: float | None = None):
    """`input` is bytes or an open file."""
    if input is None:
        feed = {"stdin": subprocess.DEVNULL}
    else:
        feed = {"input": input} if isinstance(input, bytes) else {"stdin": input}
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout, **feed)
    except subprocess.TimeoutExpired as e:
        raise SandboxError(f"timed out after {timeout:.0f}s: {shlex.join(argv)}") from e
    return subprocess.CompletedProcess(argv, p.returncode, p.stdout.decode(errors="replace"),
                                       p.stderr.decode(errors="replace"))


def run_detached(argv: list[str], log: Path) -> int:
    """Run a command that forks into the background (ssh -f); no pipes, so we do not wait on the child."""
    with open(log, "ab") as out:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, timeout=SSH_WAIT_S,
                              start_new_session=True).returncode


def _refused(path: Path) -> bool:
    """Whether a path has a secret or channel-config name in it, or is in .claude outside what data may name."""
    home = Path.home().resolve()
    parts = (path.relative_to(home) if path.is_relative_to(home) else path).parts
    for i, part in enumerate(parts):
        if part == ".claude" and parts[i + 1:i + 2] and parts[i + 1] in _CLAUDE_DATA:
            continue
        if _SECRET.match(part):
            return True
    return False


def _check_data(src: Path, named: str) -> None:
    """`src` is the resolved source, `named` is what the profile wrote; a symlink must not launder either."""
    if Path.home().resolve().is_relative_to(src):
        raise SandboxError(f"data {src} holds the home directory; list something narrower")
    if not src.exists():
        raise SandboxError(f"data {src} does not exist")
    if _refused(src) or _refused(Path(os.path.normpath(os.path.expanduser(named)))):
        raise SandboxError(f"data {named} ({src}) is secret or channel config; only env_files may bring it in")

    def unreadable(e):
        raise SandboxError(f"data {src} cannot be read: {e}")

    for root, dirs, files in os.walk(src, onerror=unreadable) if src.is_dir() else ():
        for n in (*dirs, *files):
            p = Path(root) / n
            # realpath, not resolve: a symlink loop must not raise.
            if _SECRET.match(n) or (p.is_symlink() and _refused(Path(os.path.realpath(p)))):
                raise SandboxError(f"data {src} contains {p}: secrets are only brought in through env_files")
            if not (p.is_symlink() or p.is_dir() or p.is_file()):
                raise SandboxError(f"data {src} contains a socket or device: {p}")


def _world_readable(src: Path) -> bool:
    """Whether container root can read a bind mount of this even where it is squashed to nobody (NFS)."""
    def ok(p, need):
        return os.stat(p).st_mode & need == need

    if not all(ok(p, stat.S_IXOTH) for p in src.parents):
        return False
    if not src.is_dir():
        return ok(src, stat.S_IROTH)
    return all(ok(root, stat.S_IROTH | stat.S_IXOTH)
               and all(os.path.islink(f) or ok(f, stat.S_IROTH) for f in (os.path.join(root, n) for n in files))
               for root, _, files in os.walk(src))


@dataclass
class Instance:
    """Everything needed to reach and remove an instance, also from a later process."""
    name: str
    state_dir: str
    results_dir: str
    env: dict = field(default_factory=dict)
    unenforced: list = field(default_factory=list)  # limits this host could not apply, or "network" if unrestricted
    lifetime: int = 0  # seconds after which the containers end themselves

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

    def phase(self, instance: Instance, profile: Profile, building: bool) -> None:
        """Switch what the sandbox can reach between building and everything else."""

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
    error = SandboxError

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
            return "none"  # create() replaces this when anything is listed
        if profile.allow == ("*",):
            return "bridge"
        # Destinations are listed in network.hosts; refuse rather than open more than was asked for.
        raise ConfigError(f"the container backend supports network.allow [] or ['*'], not {list(profile.allow)}; list destinations in network.hosts")

    @staticmethod
    def _env_sources(profile: Profile, repo: Path) -> list[tuple]:
        root, out = repo.resolve(), []
        for rel in profile.env_files:
            src = (root / rel).resolve()
            # A symlink in the checkout must not pull in other host files (or a socket).
            if not src.is_relative_to(root) or not src.is_file():
                raise SandboxError(f"env file {rel!r} is missing or is not a regular file inside {root}")
            out.append((src, rel))
        return out

    @staticmethod
    def _data_sources(profile: Profile, repo: Path) -> list[tuple]:
        """(checked source, profile entry) for each data entry."""
        out = []
        for d in profile.data:
            src = (repo.resolve() / Path(d["from"]).expanduser()).resolve()
            _check_data(src, d["from"])
            out.append((src, d))
        return out

    def _open_results(self, instance: Instance, results: Path) -> None:
        """Let the sandbox write /results where container root is squashed to nobody (NFS).

        Only the results directory changes: it gets group write and setgid, and the sandbox's root joins that
        group. New files then carry a group the host user is in.
        """
        owner = self.runner(["docker", "exec", instance.container, "sh", "-c",
                             f'f=$(mktemp {RESULTS}/.hg-probe.XXXXXX) && stat -c %u "$f"; rm -f "$f"'])
        if owner.stdout.strip() == "0":
            return
        try:
            gid = results.stat().st_gid
            if gid == 0 or gid not in (os.getgid(), *os.getgroups()):
                gid = os.getgid()
                os.chown(results, -1, gid)
            results.chmod(stat.S_IMODE(results.stat().st_mode) | stat.S_ISGID | stat.S_IRWXG)
        except OSError as e:
            raise SandboxError(f"the sandbox cannot write {results}, and its permissions cannot be changed: {e}") from e
        # sshd takes the groups of a session from /etc/group, so `docker run --group-add` would not be enough.
        self._check(["docker", "exec", instance.container, "sh", "-c",
                     f"echo 'hg-results:x:{gid}:root' >> /etc/group"])
        self._check(["docker", "exec", "-u", "root", instance.container, "sh", "-c",
                     f'f=$(mktemp {RESULTS}/.hg-probe.XXXXXX) && rm -f "$f"'])

    def _return_results(self, instance: Instance, image: str) -> None:
        """Give the results back to the host user; the code under test ran as root.

        Where root is squashed, chown is refused. Container root is then still the owner of what it wrote, so it
        can hand those files to the host user's group and open them to it.
        """
        results = Path(instance.results_dir).resolve()
        if not results.is_dir():
            return
        gid = results.stat().st_gid
        script = (f"chown -R {os.getuid()}:{os.getgid()} {RESULTS} 2>/dev/null || "
                  f"{{ chgrp -R {gid} {RESULTS}; chmod -R g+rwX {RESULTS}; }} 2>/dev/null || true")
        p = self.runner(["docker", "run", "--rm", "--network", "none", "--user", "0:0", "--group-add", str(gid),
                         "--mount", f"type=bind,src={results},dst={RESULTS}", "--entrypoint", "sh", image,
                         "-c", script], timeout=120)
        if p.returncode != 0:
            print(f"sandbox: could not hand back {results}: {p.stderr.strip()[-500:]}", file=sys.stderr)

    def _unpack(self, argv: list[str], entries: list[tuple], read_only: bool = False) -> None:
        """Read host files as the invoking user into a tar stream for `argv` to unpack.
        Host permissions are not touched, and ownership, ACLs and xattrs are not carried over."""
        def member(info):
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if read_only:
                info.mode &= ~0o222
            return info

        with tempfile.TemporaryFile() as archive:  # already unlinked and private to this user
            try:
                with tarfile.open(fileobj=archive, mode="w") as tar:
                    for src, name in entries:
                        tar.add(src, arcname=name, filter=member)
            except OSError as e:
                raise SandboxError(f"cannot read a data or env file source: {e}") from e
            archive.seek(0)
            self._check(argv, input=archive)

    def _volume(self, instance: Instance, image: str, volume: str, entries: list[tuple]) -> None:
        """Fill a volume the instance mounts read-only, through a short-lived container that may write it."""
        self._unpack(["docker", "run", "--rm", "-i", "--network", "none",
                      "--mount", f"type=volume,src={volume},dst=/volume", "--entrypoint", "tar",
                      image, "-xf", "-", "-C", "/volume"], entries, read_only=True)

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
        networks = gateway.inspect_networks(self, profile.docker)
        fenced = gateway.restricted(profile)
        env_files = self._env_sources(profile, repo)
        data = self._data_sources(profile, repo)
        results = Path(instance.results_dir).resolve()
        if "," in str(results):
            raise SandboxError(f"results directory must not contain a comma: {results}")
        results.mkdir(parents=True, exist_ok=True)
        key = Path(instance.state_dir) / "key"
        self._check(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", instance.name, "-f", str(key)])
        image = self._image(profile.image)
        mounts, volumes, links = [], [], []

        def volume(suffix, dst, entries):
            name = f"{instance.container}-{suffix}"
            self._check(["docker", "volume", "create", "--label", f"heliograph.sandbox={instance.name}", name])
            mounts.extend(["--mount", f"type=volume,src={name},dst={dst},readonly,volume-nocopy"])
            volumes.append((name, entries))

        if env_files:
            volume("env", ENV_DIR, env_files)
        for i, (src, d) in enumerate(data):
            if d["mode"] != "ro":
                continue
            if "," not in str(src) and _world_readable(src):
                mounts.extend(["--mount", f"type=bind,src={src},dst={d['to']},readonly,bind-nonrecursive=true"])
            elif src.is_dir():
                volume(f"data-{i}", d["to"], [(child, child.name) for child in sorted(src.iterdir())])
            else:  # a volume cannot be mounted on a single file, so link to the file inside one
                volume(f"data-{i}", f"{RO_DIR}/{i}", [(src, src.name)])
                links.append((f"{RO_DIR}/{i}/{src.name}", d["to"]))
        lim = profile.limits
        # The container ends itself after `minutes`, in case nothing else does. Owner-started ones stay up.
        lifetime = 2**31 - 1 if keep else max(1, int(lim["minutes"] * 60))
        instance.lifetime = lifetime
        if network == "bridge":
            print("sandbox: network.allow ['*'] is UNRESTRICTED: the internet and services on this host are reachable",
                  file=sys.stderr)
            instance.unenforced.append("network")
        if fenced:
            network = gateway.network_name(instance)
            self._check(["docker", "network", "create", "--internal", "--label",
                         f"{gateway.LABEL}={instance.name}", network])
        argv = ["docker", "run", "-d", "--init", "--name", instance.container,
                "--label", f"heliograph.sandbox={instance.name}", "--network", network,
                "--cpus", str(lim["cpus"]), "--memory", lim["memory"], "--memory-swap", lim["memory"],
                "--pids-limit", "4096", "--mount", f"type=bind,src={results},dst={RESULTS}", *mounts,
                *(gateway.RUN_OPTIONS if fenced else []), "--entrypoint", "sleep"]
        if profile.gpus:  # only this container: the image builds and volume helpers never get a GPU
            argv[2:2] = ["--gpus", profile.gpus]
        tail = [image, str(lifetime)]
        disk = ["--storage-opt", f"size={lim['disk']}"] if lim["disk"] else []
        p = self.runner([*argv, *disk, *tail])
        if p.returncode != 0 and disk and "storage-opt" in p.stderr:
            print(f"sandbox: this Docker storage driver cannot limit disk; {lim['disk']} is NOT enforced",
                  file=sys.stderr)
            instance.unenforced.append("disk")
            self.runner(["docker", "rm", "-f", instance.container])  # named volumes stay
            self._check([*argv, *tail])
        elif p.returncode != 0:
            raise SandboxError(f"docker run failed: {p.stderr.strip()[-2000:]}")
        if fenced:  # before anything from the repo is in the container
            gateway.fence(self, instance, networks)
            gateway.open_(self, instance, profile.hosts)
        self._check(["docker", "exec", "-i", instance.container, "sh", "-c", "cat > /root/.ssh/authorized_keys"],
                    input=Path(f"{key}.pub").read_bytes())
        self._open_results(instance, results)
        # SSH sessions do not inherit the image's ENV (PATH, JAVA_HOME, ...), so carry it over.
        image_env = dict(line.split("=", 1) for line in
                         self._check(["docker", "exec", instance.container, "env", "-0"]).stdout.split("\0")
                         if "=" in line)
        for k in ("HOME", "HOSTNAME"):
            image_env.pop(k, None)
        instance.env = {**image_env, **profile.env}
        for name, entries in volumes:
            self._volume(instance, image, name, entries)
        into = ["docker", "exec", "-i", instance.container]
        for target, dst in links:
            self._check([*into[:2], instance.container, "sh", "-c", 'mkdir -p "$(dirname "$2")" && ln -sfn "$1" "$2"',
                         "sh", target, dst])
        for src, d in data:
            if d["mode"] != "copy":
                continue
            dst = PurePosixPath(d["to"])
            target, entries = ((dst, [(child, child.name) for child in sorted(src.iterdir())]) if src.is_dir()
                               else (dst.parent, [(src, dst.name)]))
            self._unpack([*into, "sh", "-c", 'mkdir -p "$1" && tar -xf - -C "$1"', "sh", str(target)], entries)

    def phase(self, instance, profile, building):
        if profile.hosts or profile.build_hosts:
            gateway.open_(self, instance, profile.build_hosts if building else profile.hosts)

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
        # env files are kept outside the tree and linked to where the repo expects them.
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
        image = self.runner(["docker", "inspect", "-f", "{{.Image}}", instance.container])
        p = self.runner(["docker", "rm", "-f", "-v", instance.container], timeout=120)
        if p.returncode != 0 and "No such container" not in p.stderr:
            raise SandboxError(f"could not remove {instance.container}: {p.stderr.strip()}")
        gateway.remove(self, instance)
        if image.returncode == 0 and image.stdout.strip():  # after removal, so nothing is still writing
            self._return_results(instance, image.stdout.strip())
        left = self.runner(["docker", "volume", "ls", "-q", "--filter", f"label=heliograph.sandbox={instance.name}"])
        if left.stdout.split():
            self._check(["docker", "volume", "rm", "-f", *left.stdout.split()])
        shutil.rmtree(instance.state_dir, ignore_errors=True)


def backend_for(profile: Profile) -> Backend:
    if profile.backend == "container":
        return ContainerBackend()
    raise ConfigError(f"the {profile.backend!r} backend is not implemented yet")
