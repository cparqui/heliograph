"""`gh` as the pages use it, so a GitHub that does not answer cannot stall them. A press never uses the cache."""
from __future__ import annotations

import subprocess
import time

# minor choices: an answer is reused for this long; a page waits this long for gh, and after a timeout does not
# ask again for DOWN_S (the PR state then shows as unknown)
TTL_S = 5
TIMEOUT_S = 5
DOWN_S = 60


def quick_gh(args: list[str], cwd=None) -> str | None:
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=TIMEOUT_S, cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


class ViewGh:
    def __init__(self, run=quick_gh, clock=time.monotonic):
        self.run, self.clock = run, clock
        self.cache: dict = {}
        self.down = 0.0

    def __call__(self, args: list[str], cwd=None) -> str | None:
        key, now = (tuple(args), str(cwd)), self.clock()
        at, out = self.cache.get(key, (None, None))
        if at is not None and now - at < TTL_S:
            return out
        if now < self.down:
            return None
        out = self.run(args, cwd=cwd)
        done = self.clock()
        if out is None and done - now >= TIMEOUT_S - 0.5:
            self.down = done + DOWN_S
        self.cache[key] = done, out
        return out

    def forget(self) -> None:
        """After a press: the next page asks again (unless gh has just timed out)."""
        self.cache.clear()
