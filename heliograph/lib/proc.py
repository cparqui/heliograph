"""Run one step in its own process group and leave nothing of it running.

When the step finishes, fails, times out or is stopped, its group is ended, and so is every process that left the
group (a server started with setsid or daemonised): each step's processes inherit a marker variable of their own,
found through /proc. Nothing the step did not start is signalled. Without /proc only the group is ended.
A SIGKILL of the caller itself cannot be handled.

Also a command wrapper: `python3 proc.py CMD [ARG ...]`.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

GRACE_S = 5.0  # between SIGTERM and SIGKILL
STOPS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
PROC = Path("/proc")


def _say(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _members(pgid: int, mark: bytes) -> dict[int, str]:
    """Live (non-zombie) processes of the step: in its group or carrying its marker. pid -> command line."""
    if not PROC.is_dir():
        try:
            os.killpg(pgid, 0)
        except OSError:
            return {}
        return {-pgid: "process group"}  # a negative pid signals the group
    found = {}
    for d in PROC.iterdir():
        if not d.name.isdigit() or int(d.name) == os.getpid():
            continue
        try:
            state, _ppid, group = (d / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()[:3]
            if state == "Z":
                continue
            if int(group) != pgid and mark not in (d / "environ").read_bytes().split(b"\0"):
                continue
            args = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        except (OSError, ValueError, IndexError):
            continue  # gone, or another user's
        found[int(d.name)] = args[:120]
    return found


def _end(pgid: int, mark: bytes, label: str, log) -> None:
    seen: set[int] = set()
    for sig, wait in ((signal.SIGTERM, GRACE_S), (signal.SIGKILL, GRACE_S)):
        sent: set[int] = set()
        until = time.monotonic() + wait
        while left := _members(pgid, mark):
            for pid, args in left.items():
                if pid not in seen:
                    seen.add(pid)
                    log(f"cleanup [{label}]: stopping pid {abs(pid)} ({args})")
                if pid not in sent:
                    sent.add(pid)
                    try:
                        os.kill(pid, sig)
                    except OSError:
                        pass
            if time.monotonic() >= until:
                break
            time.sleep(0.05)
        else:
            return
    log(f"cleanup [{label}]: still running after SIGKILL: {sorted(map(abs, _members(pgid, mark)))}")


def _exit_on_signal(signum, _frame):
    raise SystemExit(128 + signum)


@contextmanager
def _handlers(signals, handler):
    """Swap signal handlers for the block (main thread only; elsewhere Python cannot set them)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    old = {s: signal.signal(s, handler) for s in signals}
    try:
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)


@contextmanager
def step(cmd, label: str, *, log=_say, env: dict | None = None, **kwargs):
    """Popen `cmd` as a step; on leaving the block everything it started is stopped."""
    name = f"HELIOGRAPH_STEP_{uuid.uuid4().hex}"  # one name per step, so nested steps keep the outer marker
    env = {**(os.environ if env is None else env), name: "1"}
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    # a plain SIGTERM/SIGHUP would kill us without cleaning up; ignored or handled signals are left as they are
    fatal = [s for s in (signal.SIGTERM, signal.SIGHUP) if signal.getsignal(s) == signal.SIG_DFL]
    with _handlers(fatal, _exit_on_signal):
        p = subprocess.Popen(cmd, env=env, start_new_session=True, **kwargs)
        try:
            yield p
        finally:
            pid = getattr(p, "pid", None)  # test fakes have none
            if pid:
                with _handlers(STOPS, signal.SIG_IGN):  # a second stop must not cut the cleanup short
                    _end(pid, f"{name}=1".encode(), label, log)
                    p.wait()


def run(cmd, label: str, *, timeout: float | None = None, capture: bool = False, log=_say,
        **kwargs) -> subprocess.CompletedProcess:
    """`subprocess.run` for a step. Output is captured through files, so a leftover server cannot hold a pipe open."""
    files = [tempfile.TemporaryFile(), tempfile.TemporaryFile()] if capture else []
    try:
        if files:
            kwargs.update(stdout=files[0], stderr=files[1])
        with step(cmd, label, log=log, **kwargs) as p:
            rc = p.wait(timeout=timeout)
        out = []
        for f in files:
            f.seek(0)
            out.append(f.read().decode(errors="replace"))
        return subprocess.CompletedProcess(cmd, rc, *out)
    finally:
        for f in files:
            f.close()


if __name__ == "__main__":
    rc = run(sys.argv[1:], Path(sys.argv[1]).name, stdin=None).returncode
    sys.exit(128 - rc if rc < 0 else rc)
