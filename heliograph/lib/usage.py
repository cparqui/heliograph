"""Claude usage gate: decides whether the *next* step may start, and how much budget a run gets.

Port of the budget logic of the series driver (amoeba-lab/workflows/experiment/driver.py:
record_usage, probe, five_hour_ceiling, resume_at, wait_until, check_budget), extended with a
machine-wide ledger (lib/ledger.py) so every campaign, run-epic and experiment series shares one
budget: before a run launches the gate grants it a lease (turned into its `--max-budget-usd`).

One rule for every limit window the probe reports: campaigns may themselves use half of it in its first half,
rising linearly to all of it at reset. The owner's usage does not count against that; total utilization is
only the hard bound (100%).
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
from ledger import Ledger, result_cost

WINDOW_S = 5 * 3600
REMOVED = ("weekly_share", "weekly_ceiling", "owner_active.reserve")  # accepted in old configs, ignored
LONG_WINDOW_FACTOR = 10              # seed: a longer window holds this many 5-hour windows' worth of $
_COUNTS = {w: i for i, w in enumerate("one two three four five six seven".split(), 1)} | {"fourteen": 14, "thirty": 30}
_UNITS = {"hour": 3600, "day": 86400, "week": 7 * 86400}

DEFAULTS: dict[str, Any] = {
    "five_hour_ceiling": 0.50,           # flat ceiling from the moment the 5-hour window opens ...
    "five_hour_ramp_start": 0.50,        # ... until this fraction of the window has passed, then ...
    "five_hour_ceiling_at_reset": 1.00,  # ... rising linearly to this when it resets
    "call_guard_usd": 6,                 # hard upper bound on one run's --max-budget-usd
    "probe_max_age_s": 600,
    # per-run grants (need the shared ledger)
    "run_share": 0.5,                    # a run may take at most this share of the current headroom
    "min_run_pct": 0.02,                 # wait rather than launch a run with less than this (window fraction)
    "min_run_usd": 1.5,                  # never launch a run with less, unless no window could grant it
    "usd_per_window": 100.0,             # seed for $ that fill the 5-hour window; learned from finished runs
    "grant_max_age_s": 120,              # re-probe before a grant when the reading is older
    "lease_ttl_s": 7200,                 # a lease whose run never reports back is dropped after this
    "owner_active": {                    # is the owner working? (see lib/activity.py)
        "run_share": 0.5,                # grant runs this share of the headroom then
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


def window_length(name: str) -> float | None:
    """Length in seconds of a limit window, from its name (five_hour, seven_day, seven_day_opus, ...)."""
    part = name.split("_")
    if len(part) >= 2 and part[0] in _COUNTS and part[1] in _UNITS:
        return _COUNTS[part[0]] * _UNITS[part[1]]
    return None


def five_hour_ceiling(u: dict, reset: float | None, at: float, length: float | None = WINDOW_S) -> float:
    """The allowance at time `at`, for any window (`length`, `reset`): flat at `five_hour_ceiling` until
    `five_hour_ramp_start` of the window has passed, then linear to `five_hour_ceiling_at_reset`; flat if
    the reset or the length is unknown. (The name and config keys predate the other windows.)"""
    start, end, ramp_start = _ramp(u)
    if not reset or not length:
        return start
    elapsed = min(1.0, max(0.0, 1 - (reset - at) / length))
    if elapsed <= ramp_start:
        return start
    return start + (end - start) * (elapsed - ramp_start) / (1 - ramp_start)


def resume_at(u: dict, level: float, reset: float, length: float = WINDOW_S) -> float:
    """When the allowance passes `level` (if usage stays put), else just after the reset."""
    start, end, ramp_start = _ramp(u)
    if level < end and end > start:
        # below the flat ceiling there has been room since the window opened
        passed = 0.0 if level < start else ramp_start + (1 - ramp_start) * (level - start) / (end - start)
        return reset - length * (1 - passed) + 60
    return reset + 60


def usd_per_window(u: dict, L: dict | None, name: str) -> float:
    """$ of API-equivalent spend that fill window `name`: learned from finished runs, else seeded."""
    calib = (L or {}).get("calib") or {}
    five = float(calib.get("usd_per_window") or u["usd_per_window"])
    if name == "five_hour":
        return five
    learned = ((calib.get("windows") or {}).get(name) or {}).get("usd_per_window")
    length = window_length(name)
    return float(learned or five * (LONG_WINDOW_FACTOR if length and length > WINDOW_S else 1))


def window_states(u: dict, usage: dict, L: dict | None, now: float) -> list[dict]:
    """Per limit window: what campaigns used of it, their allowance and the headroom (window fractions).

    Our usage is the ledger's spend inside the window divided by the learned $-per-window (never more than the
    window's total utilization), plus the live grants. Without a ledger nothing can be attributed: it is 0."""
    leases = list(((L or {}).get("leases") or {}).values())
    usd_live = sum(float(le["usd"]) for le in leases)
    granted = sum(float(le["pct"]) for le in leases)
    unseen = Ledger.outstanding(L) / granted if granted else 0.0  # share of the grants not yet in the readings
    out = []
    for name, total in usage.items():
        if name in ("resets", "read_at") or not isinstance(total, (int, float)):
            continue
        length, reset = window_length(name), (usage.get("resets") or {}).get(name)
        if reset and reset <= now:
            reset = None
        per = usd_per_window(u, L, name)
        since = reset - length if reset and length else now - (length or WINDOW_S)
        spent = min(total, Ledger.spent_usd(L, since) / per) if L else 0.0
        grants = usd_live / per
        allow = five_hour_ceiling(u, reset, now, length)
        head = min(allow - spent - grants, 1.0 - total - grants * unseen)
        out.append({"name": name, "length": length, "reset": reset, "total": total, "spent": spent,
                    "grants": grants, "used": spent + grants, "allowance": allow, "usd_per_window": per,
                    "outstanding": grants * unseen, "head": head})
    return out


def wake_at(u: dict, windows: list[dict], need_usd: float, now: float) -> float:
    """When every window has room for `need_usd`, if usage stays put; looks again at least every 5 hours."""
    ends = []
    for w in windows:
        need = need_usd / w["usd_per_window"]
        if w["head"] > need:
            continue
        if not (w["reset"] and w["length"]):
            ends.append(now + 600)
        elif 1.0 - w["total"] - w["outstanding"] <= need:
            ends.append(w["reset"] + 60)  # really used up: only the reset frees it
        else:
            ends.append(resume_at(u, w["used"] + need, w["reset"], w["length"]))
    return max(now + 60, min(max(ends, default=now), now + WINDOW_S + 60))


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
        `ledger` (lib/ledger.py) makes the gate share readings, spend and per-run leases with every other run
        on the machine; without it nothing is attributed (only the 100% bound holds) and every run gets
        call_guard_usd.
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
        self._reported: tuple = ()
        self._limited = False  # waiting out a limit: probe failures must not halt then
        self.st: dict[str, Any] = state if state is not None else {}
        self.st.setdefault("usage", {})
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

    def _report_ignored(self) -> None:
        keys = tuple(ignored_keys(self.u))
        if keys and keys != self._reported:
            self.log("usage_config_ignored", {"keys": list(keys)})
        self._reported = keys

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
        self.save()

    def _forget(self) -> None:
        self.st["usage"] = {}
        self._min_read_at = self.now()

    # -- the shared ledger -------------------------------------------------
    def _take(self, L: dict) -> None:
        """Adopt the ledger's reading if newer."""
        mine, theirs = self.st["usage"] or {}, L.get("reading") or {}
        if theirs.get("read_at", 0) >= self._min_read_at and theirs.get("read_at", 0) > mine.get("read_at", 0):
            self.st["usage"] = json.loads(json.dumps(theirs))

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
            self._taint(L, self.active)

    @staticmethod
    def _taint(L: dict, active: str | None) -> None:
        """While the owner works, a run's rise in utilization is not all its own: do not calibrate from it."""
        if active:
            for lease in L["leases"].values():
                lease["solo"] = False

    def _push(self) -> None:
        if not self.ledger:
            return
        u = self.u
        with self.ledger.locked() as L:
            Ledger.record(L, self.st["usage"], self.now(), float(u["owner_active"]["foreign_min_rise"]))

    def _wait_until(self, end: float, control: Callable[[], str | None] | None) -> None:
        while self.now() < end:
            c = control() if control else None
            if c:
                raise UsageInterrupted(c)
            self.sleep(min(30, max(0.0, end - self.now())) or 1)

    # -- the gate ----------------------------------------------------------
    def wait_for_room(self, control: Callable[[], str | None] | None = None,
                      claude_step: bool = True, max_age_s: float | None = None) -> None:
        """Block until every window has room; raise UsageInterrupted if `control()` returns
        "paused"/"stopped" meanwhile. A limit is always waited out; UsageHalt only if the probe never works.
        With claude_step=False (the next step makes no Claude call) it returns at once."""
        failed = 0
        while True:
            u = self.u
            c = control() if control else None
            if c:
                raise UsageInterrupted(c)
            self._report_ignored()
            if not claude_step:
                return
            self._sync()
            us = self.st["usage"]
            max_age = u["probe_max_age_s"] if max_age_s is None else max_age_s
            if not us or self.now() - us.get("read_at", 0) > max_age:
                self._forget()
                try:
                    self.record_usage(self.probe())
                except Exception as exc:  # noqa: BLE001 - probe failures are retried
                    if not self.st["usage"]:
                        failed += not self._limited
                        if failed > 36:
                            raise UsageHalt(f"usage probe keeps failing: {exc}") from exc
                        self.log("usage_probe_failed", {"error": str(exc)[:200]})
                        self._wait_until(self.now() + 600, control)
                        continue
                self._sync()
                us = self.st["usage"]
            now = self.now()
            if any(t and us.get("read_at", 0) < t <= now for t in (us.get("resets") or {}).values()):
                self._forget()  # a window ended since that reading
                continue
            L = self.ledger.read() if self.ledger else None
            windows = window_states(u, us, L, now)
            full = [w for w in windows if w["head"] <= 1e-9]
            if not full:
                self._limited = False
                return
            self._limited = True
            end = wake_at(u, windows, 0.0, now)
            if self.outstanding or self.active:  # live runs may end: look again sooner
                end = min(end, now + 300)
            w = max(full, key=lambda w: w["reset"] or 0)
            self.log("usage_wait", {"window": w["name"], "used": round(w["used"], 4), "total": w["total"],
                                    "allowance": round(w["allowance"], 4), "until": end,
                                    "window_resets": w["reset"], "outstanding": round(self.outstanding, 4),
                                    "owner_active": self.active})
            self._wait_until(end, control)
            self._forget()  # re-probe: the window may have reset, or more may have been used

    # -- per-run grants ----------------------------------------------------
    def acquire(self, label: str, kind: str = "worker", control: Callable[[], str | None] | None = None,
                ttl_s: float | None = None, pid: int | None = None, min_usd: float = 0.0) -> Lease:
        """Block until a run may launch, then grant it a slice of the remaining room.

        The slice is run_share (owner_active.run_share while the owner works) of the smallest headroom in $ over
        all windows (window_states); it becomes the run's --max-budget-usd, clamped to
        [min_run_usd, call_guard_usd] but never more than the headroom itself. Below min_run_pct (of a 5-hour
        window), or with less than min_run_usd of headroom, it waits instead.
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
                out = Ledger.outstanding(L)
                active = owner_active(L, now, oa, self._local)
                self._taint(L, active)
                windows = window_states(u, self.st["usage"], L, now)
                share = float(oa["run_share"] if active else u["run_share"])
                per_window = usd_per_window(u, L, "five_hour")
                head_usd = min((w["head"] * w["usd_per_window"] for w in windows), default=guard)
                usd_share = head_usd * share
                # never launch with less than the step needs; capped at what empty windows could grant
                most = min([guard] + [w["allowance"] * w["usd_per_window"] * share for w in windows])
                floor = min(max(float(u["min_run_usd"]), float(min_usd)), most)
                least = float(u["min_run_pct"]) * per_window
                if usd_share >= least and head_usd >= floor and (not min_usd or usd_share >= floor):
                    usd = math.floor(min(guard, max(floor, usd_share)) * 100 + 1e-6) / 100  # never round up
                    lid = Ledger.add_lease(L, label=label, kind=kind, pct=usd / per_window, usd=usd, now=now,
                                           ttl_s=float(ttl_s or u["lease_ttl_s"]), pid=pid)
                    if active:
                        L["leases"][lid]["solo"] = False
                    grant = {"label": label, "usd": usd, "pct": round(usd / per_window, 4),
                             "five_hour": self.st["usage"].get("five_hour"), "headroom_usd": round(head_usd, 2),
                             "outstanding": round(out, 4), "owner_active": active, "usd_per_window": per_window}
                    lease = Lease(lid, usd / per_window, usd, self)
                else:
                    lease = None
            if lease:
                self.log("usage_grant", grant)
                return lease
            need = max(max(least, min_usd) / max(share, 1e-6), floor)
            end = min(wake_at(u, windows, need, now), now + 300)
            self.log("usage_wait_grant", {"label": label, "headroom_usd": round(head_usd, 2),
                                          "outstanding": round(out, 4), "owner_active": active, "until": end})
            self._limited = True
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
            rec = L["leases"].get(lease.id)
            if cost_usd is None and rec and rec.get("result"):
                cost_usd = result_cost(rec["result"])
            self._taint(L, owner_active(L, self.now(), self.u["owner_active"], self._local))
            Ledger.end_lease(L, lease.id, self.now(), cost_usd)

    def _push_into(self, L: dict) -> None:
        Ledger.record(L, self.st["usage"], self.now(), float(self.u["owner_active"]["foreign_min_rise"]))


# -- CLI: python3 -m usage status | busy <duration> | idle ---------------------------------------
def _duration(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", text.strip())
    if not m:
        raise SystemExit(f"bad duration {text!r}: use e.g. 90m, 2h, 1.5h")
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "": 60}[m.group(2)]


def ignored_keys(u: dict) -> list[str]:
    """Removed settings that a config still carries."""
    return [k for k in REMOVED if (k.split(".")[1] in u["owner_active"] if "." in k else k in u)]


def window_line(w: dict) -> str:
    return (f"{w['name']}: total {w['total']:.0%}; campaigns {w['used']:.0%} of {w['allowance']:.0%} allowed"
            f" (${w['usd_per_window']:g} per window)"
            + (f", resets {_clock(w['reset'])}" if w["reset"] else ", reset unknown"))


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
        windows = window_states(u, r, L, now)
    lines = [f"reading {int((now - r['read_at']) / 60)} min old" if r.get("read_at") else "no reading yet"]
    lines += [window_line(w) for w in windows]
    lines += [f"outstanding grants {out:.0%}", f"owner: {'ACTIVE: ' + active if active else 'idle'}",
              f"$ per 5h window: {calib.get('usd_per_window') or u['usd_per_window']:g}"
              + (f" (learned from {calib['n']} run(s))" if calib.get("n") else " (seed; not yet learned)")]
    if ignored_keys(u):
        lines.append(f"ignored settings (removed): {', '.join(ignored_keys(u))}")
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
        print(f"owner marked busy until {_clock(until)} (python3 -m usage idle to end it)")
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
