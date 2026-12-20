"""Claude usage gate: decides whether the *next* step may start.

Port of the budget logic of the series driver (amoeba-lab/workflows/experiment/driver.py:
record_usage, probe, five_hour_ceiling, resume_at, wait_until, check_budget). Semantics are kept.
See heliograph/lib/campaign/USAGE.md.
"""
from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

WINDOW_S = 5 * 3600

DEFAULTS: dict[str, float] = {
    "five_hour_ceiling": 0.60,
    "five_hour_ceiling_at_reset": 0.90,
    "weekly_ceiling": 0.70,
    "weekly_share": 0.30,
    "call_guard_usd": 6,
    "probe_max_age_s": 600,
}

PROBE_CMD = ["claude", "-p", "Reply OK", "--model", "haiku", "--output-format", "stream-json",
             "--verbose", "--max-budget-usd", "0.05"]


class UsageHalt(Exception):
    """Usage is (or will for a long while be) beyond the configured ceilings."""


class UsageInterrupted(Exception):
    """A PAUSE/STOP control file appeared while waiting; .reason is "paused" or "stopped"."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def claude_probe() -> dict:
    """One tiny claude call; returns the `unifiedWindows` of its rate_limit_event."""
    proc = subprocess.run(PROBE_CMD, capture_output=True, text=True)
    win = None
    for line in proc.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "rate_limit_event":
            win = (ev.get("rate_limit_info") or {}).get("unifiedWindows") or win
    if not win:
        raise RuntimeError(f"usage probe returned no rate-limit reading: {proc.stderr[-300:]}")
    return win


def five_hour_ceiling(u: dict, reset: float | None, at: float) -> float:
    """Ceiling at time `at`: rises linearly from `five_hour_ceiling` (window opens) to
    `five_hour_ceiling_at_reset` (window resets); flat if the reset is unknown."""
    start = u["five_hour_ceiling"]
    end = u.get("five_hour_ceiling_at_reset", start)
    if not reset:
        return start
    elapsed = min(1.0, max(0.0, 1 - (reset - at) / WINDOW_S))
    return start + (end - start) * elapsed


def resume_at(u: dict, five: float, reset: float) -> float:
    """When the rising ceiling passes `five` (if usage stays put), else just after the reset."""
    start = u["five_hour_ceiling"]
    end = u.get("five_hour_ceiling_at_reset", start)
    if five < end and end > start:
        return reset - WINDOW_S * (1 - max(0.0, five - start) / (end - start)) + 60
    return reset + 60


def _clock(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%a %d %b %H:%M")


class UsageGate:
    def __init__(self, state_path: Path | None, cfg: dict | Callable[[], dict] | None = None,
                 probe: Callable[[], dict] | None = None,
                 now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 log: Callable[[str, dict], None] | None = None,
                 state: dict | None = None, persist: Callable[[], None] | None = None):
        """`cfg` may be a callable, re-read on every pass (so edits to goals.yaml apply while waiting).
        `state`, if given, is the caller's own dict (e.g. a series' state.json contents) used in place of
        the gate's own file: missing keys are filled in, and `persist()` replaces writing `state_path`."""
        self.path = Path(state_path) if state_path else None
        self._cfg = cfg
        self.probe = probe or claude_probe
        self.now, self.sleep = now, sleep
        self.log = log or (lambda event, data: None)
        self._persist = persist
        self.st: dict[str, Any] = state if state is not None else {}
        for k, v in {"usage": {}, "baseline_weekly": None, "week_reset": None}.items():
            self.st.setdefault(k, v)  # also migrates older state.json files lacking week_reset
        if state is None and self.path is not None and self.path.is_file():
            try:
                self.st.update(json.loads(self.path.read_text()))
            except (OSError, ValueError):
                pass

    # -- state -------------------------------------------------------------
    @property
    def u(self) -> dict:
        cfg = self._cfg() if callable(self._cfg) else self._cfg
        return {**DEFAULTS, **(cfg or {})}

    def save(self) -> None:
        if self._persist:
            self._persist()
            return
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st, indent=1))
        tmp.replace(self.path)

    def record_usage(self, win: dict) -> None:
        self.st["usage"] = {k: v.get("utilization") for k, v in win.items()} | {
            "resets": {k: v.get("resetsAt") for k, v in win.items()}, "read_at": self.now()}
        if self.st["baseline_weekly"] is None and self.st["usage"].get("seven_day") is not None:
            self.st["baseline_weekly"] = self.st["usage"]["seven_day"]
        self.save()

    def _forget(self) -> None:
        self.st["usage"] = {}

    def _wait_until(self, end: float, control: Callable[[], str | None] | None) -> None:
        while self.now() < end:
            c = control() if control else None
            if c:
                raise UsageInterrupted(c)
            self.sleep(min(30, max(0.0, end - self.now())) or 1)

    # -- the gate ----------------------------------------------------------
    def wait_for_room(self, control: Callable[[], str | None] | None = None,
                      claude_step: bool = True) -> None:
        """Block until there is room under the ceilings; raise UsageHalt if there never will be,
        UsageInterrupted if `control()` returns "paused"/"stopped" meanwhile.
        With claude_step=False (the next step makes no Claude call) only the weekly limits apply and an
        old reading is not refreshed."""
        failed = 0
        while True:
            u = self.u
            c = control() if control else None
            if c:
                raise UsageInterrupted(c)
            us = self.st["usage"]
            if not us or (claude_step and self.now() - us.get("read_at", 0) > u["probe_max_age_s"]):
                self._forget()
                try:
                    self.record_usage(self.probe())
                except Exception as exc:  # noqa: BLE001 - probe failures are retried
                    if not self.st["usage"]:
                        failed += 1
                        if failed > 36:
                            raise UsageHalt(f"usage probe keeps failing: {exc}") from exc
                        self.log("usage_probe_failed", {"error": str(exc)[:200]})
                        self._wait_until(self.now() + 600, control)
                        continue
                us = self.st["usage"]
            five, week = us.get("five_hour") or 0, us.get("seven_day") or 0
            base = self.st["baseline_weekly"] or 0
            if week >= u["weekly_ceiling"]:
                raise UsageHalt(f"weekly usage {week:.0%} reached the ceiling {u['weekly_ceiling']:.0%}")
            week_reset = (us.get("resets") or {}).get("seven_day")
            if week_reset and self.st.get("week_reset") and week_reset > self.st["week_reset"] + 60:
                self.st["baseline_weekly"] = base = week  # a new week began: the share renews
            if week_reset:
                self.st["week_reset"] = week_reset
            self.save()
            if week - base >= u["weekly_share"]:
                if week_reset and week_reset > self.now():
                    self.log("usage_wait_weekly", {"used": week - base, "until": week_reset})
                    self._wait_until(min(week_reset + 60, self.now() + 600), control)
                    if self.now() > week_reset:
                        self._forget()
                    continue
                raise UsageHalt(f"workflow has used {week - base:.0%} of the weekly limit "
                                f"(share {u['weekly_share']:.0%})")
            if not claude_step:
                return
            reset = (us.get("resets") or {}).get("five_hour")
            if reset and reset <= self.now():
                self._forget()  # that window is over
                continue
            ceiling = five_hour_ceiling(u, reset, self.now())
            if five < ceiling:
                return
            end = max(self.now() + 60, resume_at(u, five, reset or 0))
            self.log("usage_wait_5h", {"five_hour": five, "ceiling": ceiling, "until": end,
                                       "window_resets": reset})
            self._wait_until(end, control)
            self._forget()  # re-probe: the window may have reset, or more may have been used
