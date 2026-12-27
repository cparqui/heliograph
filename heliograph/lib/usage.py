"""Claude usage gate: decides whether the *next* step may start, and how much budget a run gets.

Port of the budget logic of the series driver (amoeba-lab/workflows/experiment/driver.py:
record_usage, probe, five_hour_ceiling, resume_at, wait_until, check_budget), extended with a
machine-wide ledger (lib/ledger.py) so every campaign, run-epic and experiment series shares one
budget: before a run launches the gate grants it a lease (a slice of the 5-hour window, turned into
its `--max-budget-usd`), and while the owner is working (lib/activity.py) the campaign holds back.
See heliograph/lib/campaign/USAGE.md.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from activity import owner_active
from ledger import Ledger

WINDOW_S = 5 * 3600

DEFAULTS: dict[str, Any] = {
    "five_hour_ceiling": 0.50,           # flat ceiling from the moment the 5-hour window opens ...
    "five_hour_ramp_start": 0.50,        # ... until this fraction of the window has passed, then ...
    "five_hour_ceiling_at_reset": 1.00,  # ... rising linearly to this when it resets
    "weekly_ceiling": 0.70,
    "weekly_share": 0.30,
    "call_guard_usd": 6,                 # hard upper bound on one run's --max-budget-usd
    "probe_max_age_s": 600,
    # per-run grants (need the shared ledger)
    "run_share": 0.5,                    # a run may take at most this share of the current headroom
    "min_run_pct": 0.02,                 # wait rather than launch a run with less than this (window fraction)
    "min_run_usd": 1.5,                  # never launch a run with less, unless no window could grant it
    "usd_per_window": 100.0,             # seed for $ that fill the 5-hour window; learned from finished runs
    "grant_max_age_s": 120,              # re-probe before a grant when the reading is older
    "lease_ttl_s": 7200,                 # a lease whose run never reports back is dropped after this
    "owner_active": {                    # hold back while the owner works (see lib/activity.py)
        "reserve": 0.0,                  # lower the ceiling by this while the owner is active
        "run_share": 0.5,                # and grant runs this share of the headroom instead
        "hold_s": 1200,                  # foreign usage counts as activity for this long
        "local_idle_s": 600,             # a local session counts if its transcript changed this recently
        "foreign_min_rise": 0.01,
        "detect_local": True,
    },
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


def _ramp(u: dict) -> tuple[float, float, float]:
    """(flat ceiling, ceiling at reset, fraction of the window at which the ramp starts)."""
    start = u["five_hour_ceiling"]
    ramp_start = float(u.get("five_hour_ramp_start", DEFAULTS["five_hour_ramp_start"]))
    return start, u.get("five_hour_ceiling_at_reset", start), min(1.0, max(0.0, ramp_start))


def five_hour_ceiling(u: dict, reset: float | None, at: float) -> float:
    """Ceiling at time `at`: flat at `five_hour_ceiling` until `five_hour_ramp_start` of the window has
    passed, then linear to `five_hour_ceiling_at_reset` (window resets); flat if the reset is unknown."""
    start, end, ramp_start = _ramp(u)
    if not reset:
        return start
    elapsed = min(1.0, max(0.0, 1 - (reset - at) / WINDOW_S))
    if elapsed <= ramp_start:
        return start
    return start + (end - start) * (elapsed - ramp_start) / (1 - ramp_start)


def resume_at(u: dict, five: float, reset: float) -> float:
    """When the ceiling passes the level `five` (if usage stays put), else just after the reset."""
    start, end, ramp_start = _ramp(u)
    if five < end and end > start:
        # below the flat ceiling there has been room since the window opened
        passed = 0.0 if five < start else ramp_start + (1 - ramp_start) * (five - start) / (end - start)
        return reset - WINDOW_S * (1 - passed) + 60
    return reset + 60


def _clock(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%a %d %b %H:%M")


class BudgetStop(RuntimeError):
    """A Claude call ran out of budget or usage. Not a failure: wait and retry."""


BUDGET_WORDS = ("error_max_budget_usd", "usage limit", "hit your limit", "rate limit")
MODEL_FLOOR_USD = {"opus": 1.5, "sonnet": 0.75}


def step_floor_usd(calls: list, step: str, model: str) -> float:
    """Smallest sensible grant for this step: the median recorded spend, at least the model's floor."""
    spent = sorted(c["usd_est"] for c in calls
                   if c.get("step") == step and c.get("model") == model and c.get("usd_est"))
    floor = next((v for k, v in MODEL_FLOOR_USD.items() if k in model), 0.0)
    return max(floor, spent[len(spent) // 2] if spent else 0.0)


@dataclass
class Lease:
    """Budget granted to one run before it launches. `usd` is its --max-budget-usd."""
    id: str | None
    pct: float | None
    usd: float
    gate: "UsageGate | None" = None

    def attach(self, result: str | Path | None = None, pid: int | None = None) -> None:
        """Tell the ledger how to see the run end: its `--output-format json` result file, or its pid."""
        if self.gate and self.id:
            self.gate.attach(self, result=result, pid=pid)

    def release(self, cost_usd: float | None = None) -> None:
        if self.gate and self.id:
            self.gate.release(self, cost_usd)
            self.id = None


class UsageGate:
    def __init__(self, state_path: Path | None, cfg: dict | Callable[[], dict] | None = None,
                 probe: Callable[[], dict] | None = None,
                 now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 log: Callable[[str, dict], None] | None = None,
                 state: dict | None = None, persist: Callable[[], None] | None = None,
                 ledger: Ledger | None = None, local: Callable[[float, float], str | None] | None = None):
        """`cfg` may be a callable, re-read on every pass (so edits to goals.yaml apply while waiting).
        `state`, if given, is the caller's own dict (e.g. a series' state.json contents) used in place of
        the gate's own file: missing keys are filled in, and `persist()` replaces writing `state_path`.
        `ledger` (lib/ledger.py) makes the gate share readings, the weekly baseline and per-run leases with
        every other run on the machine; without it the gate works alone and grants every run call_guard_usd.
        `local` replaces the local-session check of lib/activity.py (tests)."""
        self.path = Path(state_path) if state_path else None
        self._cfg = cfg
        self.probe = probe or claude_probe
        self.now, self.sleep = now, sleep
        self.log = log or (lambda event, data: None)
        self._persist = persist
        self.ledger = ledger
        self._local = local
        self._min_read_at = 0.0  # ledger readings older than this are not taken (after _forget)
        self.outstanding, self.active = 0.0, None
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
        u = {**DEFAULTS, **(cfg or {})}
        u["owner_active"] = {**DEFAULTS["owner_active"], **(u.get("owner_active") or {})}
        return u

    def save(self) -> None:
        self._push()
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
        self._min_read_at = self.now()

    # -- the shared ledger -------------------------------------------------
    def _take(self, L: dict) -> None:
        """Adopt the ledger's reading if newer, and the global weekly baseline (latest week wins)."""
        mine, theirs = self.st["usage"] or {}, L.get("reading") or {}
        if theirs.get("read_at", 0) >= self._min_read_at and theirs.get("read_at", 0) > mine.get("read_at", 0):
            self.st["usage"] = json.loads(json.dumps(theirs))
        if L.get("baseline_weekly") is not None and (L.get("week_reset") or 0) >= (self.st.get("week_reset") or 0):
            self.st["baseline_weekly"], self.st["week_reset"] = L["baseline_weekly"], L.get("week_reset")

    def _sync(self) -> None:
        """Pull the shared state: newer reading, live leases' outstanding grant, owner activity."""
        if not self.ledger:
            return
        u, now = self.u, self.now()
        with self.ledger.locked() as L:
            for lease in Ledger.prune(L, now):
                self.log("usage_lease_end", {"label": lease["label"], "usd": lease["usd"]})
            self._take(L)
            self.outstanding = Ledger.outstanding(L)
            self.active = owner_active(L, now, u["owner_active"], self._local)

    def _push(self) -> None:
        if not self.ledger:
            return
        u = self.u
        with self.ledger.locked() as L:
            Ledger.record(L, self.st["usage"], self.now(), float(u["owner_active"]["foreign_min_rise"]))
            if self.st.get("baseline_weekly") is not None and (
                    L.get("baseline_weekly") is None or (self.st.get("week_reset") or 0) >= (L.get("week_reset") or 0)):
                L["baseline_weekly"], L["week_reset"] = self.st["baseline_weekly"], self.st.get("week_reset")

    def _wait_until(self, end: float, control: Callable[[], str | None] | None) -> None:
        while self.now() < end:
            c = control() if control else None
            if c:
                raise UsageInterrupted(c)
            self.sleep(min(30, max(0.0, end - self.now())) or 1)

    # -- the gate ----------------------------------------------------------
    def wait_for_room(self, control: Callable[[], str | None] | None = None,
                      claude_step: bool = True, max_age_s: float | None = None) -> None:
        """Block until there is room under the ceilings; raise UsageHalt if there never will be,
        UsageInterrupted if `control()` returns "paused"/"stopped" meanwhile.
        With claude_step=False (the next step makes no Claude call) only the weekly limits apply and an
        old reading is not refreshed. With a ledger, the 5-hour test counts the live runs' outstanding
        grants as used, and lowers the ceiling by owner_active.reserve while the owner is working."""
        failed = 0
        while True:
            u = self.u
            c = control() if control else None
            if c:
                raise UsageInterrupted(c)
            self._sync()
            us = self.st["usage"]
            max_age = u["probe_max_age_s"] if max_age_s is None else max_age_s
            if not us or (claude_step and self.now() - us.get("read_at", 0) > max_age):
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
                self._sync()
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
            reserve = float(u["owner_active"]["reserve"]) if self.active else 0.0
            ceiling = five_hour_ceiling(u, reset, self.now()) - reserve
            if five + self.outstanding < ceiling:
                return
            end = max(self.now() + 60, resume_at(u, five + self.outstanding + reserve, reset or 0))
            if self.outstanding or self.active:  # live runs may end, the owner may stop: look again sooner
                end = min(end, self.now() + 300)
            self.log("usage_wait_5h", {"five_hour": five, "ceiling": ceiling, "until": end,
                                       "window_resets": reset, "outstanding": round(self.outstanding, 4),
                                       "owner_active": self.active})
            self._wait_until(end, control)
            self._forget()  # re-probe: the window may have reset, or more may have been used

    # -- per-run grants ----------------------------------------------------
    def acquire(self, label: str, kind: str = "worker", control: Callable[[], str | None] | None = None,
                ttl_s: float | None = None, pid: int | None = None, min_usd: float = 0.0) -> Lease:
        """Block until a run may launch, then grant it a slice of the remaining 5-hour room.

        The slice is run_share (owner_active.run_share while the owner works) of the headroom
        ceiling(t) - usage - outstanding grants; it becomes the run's --max-budget-usd through the learned
        $-per-window, clamped to [min_run_usd, call_guard_usd] but never more than the headroom itself.
        Below min_run_pct, or with less than min_run_usd of headroom, it waits instead.
        Without a ledger: wait_for_room, then a lease of call_guard_usd (the old behaviour)."""
        while True:
            u = self.u
            guard = float(u["call_guard_usd"])
            self.wait_for_room(control, max_age_s=u["grant_max_age_s"] if self.ledger else None)
            if not self.ledger:
                return Lease(None, None, guard, None)
            now = self.now()
            oa = u["owner_active"]
            with self.ledger.locked() as L:
                Ledger.prune(L, now)
                self._take(L)
                us = self.st["usage"]
                five, reset = us.get("five_hour") or 0.0, (us.get("resets") or {}).get("five_hour")
                out = Ledger.outstanding(L)
                active = owner_active(L, now, oa, self._local)
                reserve = float(oa["reserve"]) if active else 0.0
                head = five_hour_ceiling(u, reset, now) - reserve - five - out
                share = float(oa["run_share"] if active else u["run_share"])
                pct = head * share
                per_window = float((L.get("calib") or {}).get("usd_per_window") or u["usd_per_window"])
                # never launch with less than the step needs; capped at what an empty window could grant
                most = min(guard, max(0.0, five_hour_ceiling(u, reset, now) - reserve) * share * per_window)
                floor = min(max(float(u["min_run_usd"]), float(min_usd)), most)
                if (pct >= float(u["min_run_pct"]) and head * per_window >= floor
                        and (not min_usd or pct * per_window >= floor)):
                    usd = math.floor(min(guard, max(floor, pct * per_window)) * 100 + 1e-6) / 100  # never round up
                    lid = Ledger.add_lease(L, label=label, kind=kind, pct=usd / per_window, usd=usd, now=now,
                                           ttl_s=float(ttl_s or u["lease_ttl_s"]), pid=pid)
                    grant = {"label": label, "usd": usd, "pct": round(usd / per_window, 4), "five_hour": five,
                             "headroom": round(head, 4), "outstanding": round(out, 4), "owner_active": active,
                             "usd_per_window": per_window}
                    lease = Lease(lid, usd / per_window, usd, self)
                else:
                    lease = None
            if lease:
                self.log("usage_grant", grant)
                return lease
            need = five + out + reserve + max(max(float(u["min_run_pct"]), min_usd / per_window) / max(share, 1e-6),
                                              min(float(u["min_run_usd"]), most) / per_window)
            end = max(now + 60, min(resume_at(u, need, reset or 0), now + 300))
            self.log("usage_wait_grant", {"label": label, "five_hour": five, "headroom": round(head, 4),
                                          "outstanding": round(out, 4), "owner_active": active, "until": end})
            self._wait_until(end, control)
            self._forget()

    def attach(self, lease: Lease, result: str | Path | None = None, pid: int | None = None) -> None:
        if not (self.ledger and lease.id):
            return
        with self.ledger.locked() as L:
            rec = L["leases"].get(lease.id)
            if rec is not None:
                rec["result"] = str(result) if result else rec.get("result")
                rec["pid"] = pid or rec.get("pid")

    def release(self, lease: Lease, cost_usd: float | None = None) -> None:
        if not (self.ledger and lease.id):
            return
        with self.ledger.locked() as L:
            self._push_into(L)
            Ledger.end_lease(L, lease.id, self.now(), cost_usd)

    def _push_into(self, L: dict) -> None:
        Ledger.record(L, self.st["usage"], self.now(), float(self.u["owner_active"]["foreign_min_rise"]))


# -- CLI: python3 -m usage status | busy <duration> | idle ---------------------------------------
def _duration(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", text.strip())
    if not m:
        raise SystemExit(f"bad duration {text!r}: use e.g. 90m, 2h, 1.5h")
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "": 60}[m.group(2)]


def status_lines(ledger: Ledger, cfg: dict | None = None, now: float | None = None,
                 local: Callable[[float, float], str | None] | None = None) -> list[str]:
    """Human summary of the shared budget: usage, ceiling now, live leases, calibration, owner activity."""
    now = time.time() if now is None else now
    u = UsageGate(None, cfg).u
    with ledger.locked() as L:
        Ledger.prune(L, now)
        r = L.get("reading") or {}
        out = Ledger.outstanding(L)
        active = owner_active(L, now, u["owner_active"], local)
        leases = list(L["leases"].values())
        calib = L.get("calib") or {}
    reset = (r.get("resets") or {}).get("five_hour")
    ceiling = five_hour_ceiling(u, reset, now) - (u["owner_active"]["reserve"] if active else 0)
    lines = [f"5h usage {(r.get('five_hour') or 0):.0%}, week {(r.get('seven_day') or 0):.0%}"
             + (f" (read {int((now - r['read_at']) / 60)} min ago)" if r.get("read_at") else " (no reading yet)"),
             f"ceiling now {ceiling:.0%}" + (f", window resets {_clock(reset)}" if reset else "")
             + f"; outstanding grants {out:.0%}",
             f"owner: {'ACTIVE: ' + active if active else 'idle'}",
             f"$ per 5h window: {calib.get('usd_per_window') or u['usd_per_window']:g}"
             + (f" (learned from {calib['n']} run(s))" if calib.get("n") else " (seed; not yet learned)")]
    for le in leases:
        lines.append(f"  live: {le['label']} ${le['usd']:g} ({le['pct']:.1%} of window) since {_clock(le['t'])}")
    return lines


def main(argv: list[str] | None = None) -> int:
    from ledger import default_ledger
    argv = sys.argv[1:] if argv is None else argv
    ledger = default_ledger()
    if ledger is None:
        print("usage ledger disabled (HELIOGRAPH_USAGE_DIR=off)")
        return 1
    cmd = argv[0] if argv else "status"
    if cmd == "busy":
        until = time.time() + _duration(argv[1] if len(argv) > 1 else "2h")
        with ledger.locked() as L:
            L["busy_until"] = until
        print(f"campaigns hold back until {_clock(until)} (python3 -m usage idle to end it)")
    elif cmd == "idle":
        with ledger.locked() as L:
            L["busy_until"] = None
        print("busy flag cleared")
    elif cmd == "status":
        print("\n".join(status_lines(ledger)))
    else:
        print("usage: python3 -m usage [status | busy <90m|2h> | idle]", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
