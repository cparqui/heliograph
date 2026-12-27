"""build -> up -> ready -> seed -> test -> down, with teardown on failure and interrupt.

    with Sandbox(repo, commit="feature/x") as sb:
        sb.deploy()        # build, up, ready, seed
        result = sb.test()
"""
from __future__ import annotations

import json
import os
import re
import secrets
import signal
import stat
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .backend import Backend, Instance, SandboxError, backend_for
from .config import DEFAULT_REF, Profile, load_profile

__all__ = ["Sandbox", "SandboxError", "up", "down"]
_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,80}$")
READY_INTERVAL_S = 2
DOWN_TIMEOUT_S = 300
LOG_TAIL_BYTES = 2000
LOG_TAIL_FILES = 5


def _log_tails(results: Path) -> str:
    """The end of each *.log in the results directory, newest last.

    The code under test wrote these, so a link or a pipe is never followed: it could point at a host file.
    """
    logs = []
    for path in results.glob("*.log"):
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            logs.append((info.st_mtime, path))
    if not logs:
        return f"there is no *.log in {results}"
    out = []
    for _, path in sorted(logs)[-LOG_TAIL_FILES:]:
        try:
            with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                f.seek(max(0, os.fstat(f.fileno()).st_size - LOG_TAIL_BYTES))
                text = f.read(LOG_TAIL_BYTES).decode(errors="replace").rstrip() or "(empty)"
        except OSError as e:
            text = f"(cannot be read: {e.strerror})"
        out.append(f"--- {path} ---\n{text}")
    return "\n".join(out)


def state_root() -> Path:
    return Path(os.environ.get("HELIOGRAPH_SANDBOX_DIR") or Path.home() / ".heliograph" / "sandbox")


@contextmanager
def _signals(handler):
    """Route interrupt signals to `handler` (only possible in the main thread)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    old = {s: signal.signal(s, handler) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def _interrupt(signum, frame):
    raise KeyboardInterrupt(f"signal {signum}")


class Sandbox:
    def __init__(self, repo: str | Path, profile: str | None = None, commit: str = "HEAD",
                 config_ref: str = DEFAULT_REF, name: str | None = None, results_dir: str | Path | None = None,
                 backend: Backend | None = None, keep: bool = False):
        self.repo, self.commit, self.keep = Path(repo).resolve(), commit, keep
        self.profile: Profile = load_profile(self.repo, profile, config_ref)
        self.backend = backend or backend_for(self.profile)
        slug = re.sub(r"[^a-z0-9_.-]+", "-", f"{self.repo.name}-{self.profile.name}".lower()).strip("-._")
        name = name or f"{slug[:70] or 'sandbox'}-{secrets.token_hex(3)}"
        if not _NAME.match(name):
            raise SandboxError(f"bad sandbox name {name!r} (lowercase letters, digits, . _ -)")
        root = state_root()
        # Results live outside the state directory, so they survive teardown.
        self.instance = Instance(name=name, state_dir=str(root / "instances" / name),
                                 results_dir=str(results_dir or root / "results" / name))
        self.deadline = 0.0
        self._up_said = ""  # a backgrounded `up` exits 0 even when its redirect failed
        self._signal_ctx = None

    def __enter__(self) -> "Sandbox":
        try:
            # Failing here means the name is taken: leave the existing instance alone.
            Path(self.instance.state_dir).mkdir(parents=True, mode=0o700)
        except FileExistsError:
            raise SandboxError(f"sandbox {self.instance.name} already exists") from None
        self._signal_ctx = _signals(_interrupt)
        self._signal_ctx.__enter__()
        try:
            self.deadline = time.monotonic() + self.profile.limits["minutes"] * 60
            self._save()
            self.backend.create(self.instance, self.profile, self.repo, keep=self.keep)
            self._save()
            self.backend.wait_ssh(self.instance)
            self.backend.copy_in(self.instance, self.repo, self.commit)
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _save(self) -> None:
        record = {"instance": self.instance.to_dict(), "down": self.profile.commands.get("down")}
        (Path(self.instance.state_dir) / "instance.json").write_text(json.dumps(record))

    def close(self) -> None:
        """Run `down`, then destroy. Further interrupts are ignored until the instance is gone."""
        with _signals(signal.SIG_IGN):
            try:
                _teardown(self.backend, self.instance, self.profile.commands.get("down"))
            finally:
                if self._signal_ctx:
                    ctx, self._signal_ctx = self._signal_ctx, None
                    ctx.__exit__(None, None, None)

    def _remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise SandboxError(f"sandbox {self.instance.name} used up its {self.profile.limits['minutes']} minutes")
        return left

    def run(self, argv: list[str]):
        return self.backend.run(self.instance, argv, timeout=self._remaining())

    def step(self, step: str):
        """Run one profile command; None if the profile has none. Raises on failure."""
        argv = self.profile.commands.get(step)
        if not argv:
            return None
        if step == "build":
            self.backend.phase(self.instance, self.profile, building=True)
        try:
            p = self.run(argv)
        finally:
            if step == "build":
                self.backend.phase(self.instance, self.profile, building=False)
        if p.returncode != 0:
            raise SandboxError(f"{step} failed ({p.returncode}):\n{(p.stdout + p.stderr)[-4000:]}")
        return p

    def build(self):
        return self.step("build")

    def up(self):
        p = self.step("up")
        self._up_said = (p.stdout + p.stderr).strip() if p else ""
        return p

    def ready(self):
        """Retry the ready command until it succeeds or the time limit is reached."""
        argv = self.profile.commands.get("ready")
        if not argv:
            return None
        said = ""
        try:
            while True:
                p = self.run(argv)
                if p.returncode == 0:
                    return p
                said = (p.stdout + p.stderr).strip()[-4000:]
                if self.deadline - time.monotonic() <= READY_INTERVAL_S:
                    break
                time.sleep(READY_INTERVAL_S)
            cause = None
        except SandboxError as e:  # the ready command itself ran past the time limit
            cause, said = e, f"{said}\n{e}".strip()
        parts = ["not ready in time:", said or "(ready printed nothing)"]
        if self._up_said:
            parts.append(f"up printed:\n{self._up_said[-2000:]}")
        parts.append(_log_tails(Path(self.instance.results_dir)))
        raise SandboxError("\n".join(parts)) from cause

    def seed(self):
        return self.step("seed")

    def deploy(self) -> None:
        self.build()
        self.up()
        self.ready()
        self.seed()
        if self.keep and self.profile.ports:  # only an owner-started sandbox takes host ports
            self.backend.forward(self.instance, self.profile.ports)

    def test(self):
        """The test command's result; a failing test is a result, not an error."""
        argv = self.profile.commands.get("test")
        return self.run(argv) if argv else None


def _teardown(backend: Backend, instance: Instance, down_cmd: list[str] | None) -> None:
    try:
        if down_cmd and instance.env:  # env is set once create() has finished
            p = backend.run(instance, down_cmd, timeout=DOWN_TIMEOUT_S)
            if p.returncode != 0:
                print(f"sandbox: down failed ({p.returncode}): {p.stderr.strip()[-500:]}", file=sys.stderr)
    except Exception as e:  # destroying matters more than a clean shutdown
        print(f"sandbox: down failed: {e}", file=sys.stderr)
    finally:
        backend.destroy(instance)


def up(repo: str | Path, **kw) -> Sandbox:
    """Start and deploy a sandbox that stays up until down(). Torn down if anything fails."""
    sb = Sandbox(repo, keep=True, **kw)
    sb.__enter__()
    try:
        sb.deploy()
    except BaseException:
        sb.close()
        raise
    sb._signal_ctx.__exit__(None, None, None)
    sb._signal_ctx = None
    return sb


def down(name: str, backend: Backend | None = None) -> bool:
    """Remove a sandbox by name. False if there is no record of it."""
    if not _NAME.match(name):
        raise SandboxError(f"bad sandbox name {name!r}")
    record = state_root() / "instances" / name / "instance.json"
    if not record.is_file():
        return False
    data = json.loads(record.read_text())
    if backend is None:  # only the container backend exists
        from .backend import ContainerBackend
        backend = ContainerBackend()
    with _signals(signal.SIG_IGN):
        _teardown(backend, Instance(**data["instance"]), data["down"])
    return True
