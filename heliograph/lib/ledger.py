"""Machine-wide usage ledger shared by every heliograph run (campaigns, run-epic, experiment series).

One JSON file, guarded by an flock, holds what all runs must agree on:

- ``reading``: the latest 5-hour / weekly utilization (any process's probe or call refreshes it for all);
- ``history``: recent readings, used to see usage rise while no run of ours is live (owner activity);
- ``leases``: the budget each live run was granted before it launched (fraction of the 5-hour window + $ cap);
- ``calib``: how many USD of API-equivalent spend fill the whole 5-hour window, learned from finished runs;
- ``spend``: what our finished runs cost, kept long enough for the longest window (campaign-attributed usage);
- ``busy_until``: the owner said "I'm working" (``python3 -m usage busy 2h``).

Location: ``$HELIOGRAPH_USAGE_DIR/ledger.json``, default ``~/.heliograph/usage/ledger.json``.
``HELIOGRAPH_USAGE_DIR=off`` disables the ledger (each gate then works alone, as before).
See heliograph/lib/campaign/USAGE.md.
"""
from __future__ import annotations

import fcntl
import json
import os
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

HISTORY_S = 8 * 3600
SPEND_S = 32 * 86400        # longer than the longest limit window
SPEND_MAX = 20000
SAMPLE_RISE = 0.02         # longer windows move slowly: pool solo runs until they rose this much
SOLO_SLACK_S = 60          # a reading taken this soon after a lease ended may still be catching up with it


def default_dir() -> Path | None:
    env = os.environ.get("HELIOGRAPH_USAGE_DIR")
    if env and env.lower() in ("off", "none", "0"):
        return None
    return Path(env) if env else Path.home() / ".heliograph" / "usage"


def default_ledger() -> "Ledger | None":
    d = default_dir()
    return Ledger(d / "ledger.json") if d else None


def _pid_alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _empty() -> dict:
    return {"reading": {}, "history": [], "leases": {}, "calib": {},
            "foreign": {}, "busy_until": None, "last_lease_end": None, "spend": []}


class Ledger:
    def __init__(self, path: Path):
        self.path = Path(path)

    # -- storage -----------------------------------------------------------------------------
    @contextmanager
    def locked(self) -> Iterator[dict]:
        """Read-modify-write under an exclusive lock; the yielded dict is written back on exit."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "a+") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                st = _empty()
                if self.path.is_file():
                    try:
                        st.update(json.loads(self.path.read_text()))
                    except (OSError, ValueError):
                        pass
                yield st
                tmp = self.path.with_suffix(f".tmp{os.getpid()}")
                tmp.write_text(json.dumps(st, indent=1))
                tmp.replace(self.path)
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    def read(self) -> dict:
        with self.locked() as st:
            return json.loads(json.dumps(st))

    # -- readings ----------------------------------------------------------------------------
    @staticmethod
    def record(st: dict, usage: dict, now: float, foreign_min_rise: float = 0.01) -> None:
        """Store a reading (if newer than the one held) and flag usage that rose while no run of ours was live."""
        if not usage or usage.get("read_at", 0) < (st["reading"] or {}).get("read_at", 0):
            return
        prev = st["reading"] or {}
        st["reading"] = usage
        five, reset = usage.get("five_hour"), (usage.get("resets") or {}).get("five_hour")
        if five is None:
            return
        hist = [h for h in st["history"] if h[0] > now - HISTORY_S]
        hist.append([usage.get("read_at", now), five, reset])
        st["history"] = hist[-500:]
        p_five, p_at = prev.get("five_hour"), prev.get("read_at")
        p_reset = (prev.get("resets") or {}).get("five_hour")
        if p_five is None or not p_at or p_reset != reset or usage.get("read_at", now) <= p_at:
            return
        quiet = not st["leases"] and (st.get("last_lease_end") or 0) < p_at - SOLO_SLACK_S
        rise = five - p_five
        if quiet and rise >= foreign_min_rise:
            dt = max(60.0, usage.get("read_at", now) - p_at)
            st["foreign"] = {"last_at": usage.get("read_at", now), "rise": rise, "per_hour": rise * 3600 / dt}

    # -- leases ------------------------------------------------------------------------------
    @staticmethod
    def outstanding(st: dict) -> float:
        """Window fraction granted to live runs and not yet visible in the reading.

        Sum of live grants, minus how far usage has risen since the oldest of them started (that rise is
        at least partly theirs). Conservative: a rise caused by the owner also lowers it, never raises it."""
        live = list(st["leases"].values())
        if not live:
            return 0.0
        five = (st["reading"] or {}).get("five_hour") or 0.0
        reset = ((st["reading"] or {}).get("resets") or {}).get("five_hour")
        granted = sum(float(l["pct"]) for l in live)
        same = [l for l in live if l.get("reset0") == reset and l.get("five0") is not None]
        seen = max(0.0, five - min(float(l["five0"]) for l in same)) if len(same) == len(live) else 0.0
        return max(0.0, granted - seen)

    @staticmethod
    def add_lease(st: dict, *, label: str, kind: str, pct: float, usd: float, now: float, ttl_s: float,
                  pid: int | None = None) -> str:
        lid = f"{int(now)}-{uuid.uuid4().hex[:6]}"
        reading = st["reading"] or {}
        for other in st["leases"].values():
            other["solo"] = False
        st["leases"][lid] = {"label": label, "kind": kind, "pct": round(pct, 4), "usd": round(usd, 2), "t": now,
                             "until": now + ttl_s, "five0": reading.get("five_hour"),
                             "reset0": (reading.get("resets") or {}).get("five_hour"),
                             "solo": not st["leases"], "pid": pid, "result": None,
                             "at0": {k: [v, (reading.get("resets") or {}).get(k)] for k, v in reading.items()
                                     if k not in ("resets", "read_at", "five_hour") and isinstance(v, (int, float))}}
        return lid

    @staticmethod
    def end_lease(st: dict, lid: str, now: float, cost_usd: float | None = None, alpha: float = 0.3) -> dict | None:
        """Finish a lease; with its cost, a solo lease in an unchanged window adds a calibration sample."""
        lease = st["leases"].pop(lid, None)
        if lease is None:
            return None
        st["last_lease_end"] = max(st.get("last_lease_end") or 0, now)
        if cost_usd is None:
            return lease
        st["spend"] = ([s for s in st.get("spend") or [] if s[0] > now - SPEND_S]
                       + [[now, cost_usd, lease["label"], lease["t"]]])[-SPEND_MAX:]
        reading = st["reading"] or {}
        five, reset = reading.get("five_hour"), (reading.get("resets") or {}).get("five_hour")
        foreign_at = (st.get("foreign") or {}).get("last_at") or 0
        fresh = reading.get("read_at", 0) >= lease["t"] and reading.get("read_at", 0) <= now + SOLO_SLACK_S
        if lease.get("solo") and fresh and foreign_at < lease["t"] and cost_usd > 0:
            Ledger._calibrate_longer(st, lease, cost_usd, alpha)
        if (lease.get("solo") and fresh and five is not None and lease.get("five0") is not None
                and reset == lease.get("reset0") and foreign_at < lease["t"]):
            rise = five - float(lease["five0"])
            if rise >= 0.01 and cost_usd > 0:
                sample = min(5000.0, max(5.0, cost_usd / rise))
                c = st.setdefault("calib", {})
                old = c.get("usd_per_window")
                c["usd_per_window"] = round(sample if old is None else (1 - alpha) * old + alpha * sample, 2)
                c["n"] = int(c.get("n", 0)) + 1
                c["last_sample"] = round(sample, 2)
        return lease

    @staticmethod
    def _calibrate_longer(st: dict, lease: dict, cost_usd: float, alpha: float) -> None:
        """$ per window for every window but the 5-hour one, pooled over solo runs (see SAMPLE_RISE)."""
        reading = st["reading"] or {}
        for name, (before, reset) in (lease.get("at0") or {}).items():
            after = reading.get(name)
            if before is None or after is None or (reading.get("resets") or {}).get(name) != reset or after < before:
                continue
            c = st.setdefault("calib", {}).setdefault("windows", {}).setdefault(name, {})
            c["cost"], c["rise"] = c.get("cost", 0.0) + cost_usd, c.get("rise", 0.0) + after - before
            if c["rise"] < SAMPLE_RISE - 1e-9:
                continue
            sample, old = min(100000.0, max(5.0, c["cost"] / c["rise"])), c.get("usd_per_window")
            c.update(usd_per_window=round(sample if old is None else (1 - alpha) * old + alpha * sample, 2),
                     n=int(c.get("n", 0)) + 1, cost=0.0, rise=0.0)

    @staticmethod
    def spent_usd(st: dict, since: float) -> float:
        """Cost of our finished runs after `since`; a run spanning `since` counts pro rata."""
        total = 0.0
        for entry in st.get("spend") or []:
            end, cost = entry[0], entry[1]
            start = entry[3] if len(entry) > 3 else end
            if end >= since:
                total += cost * (1.0 if start >= since else (end - since) / (end - start))
        return total

    @staticmethod
    def prune(st: dict, now: float, read_cost: Callable[[str], float | None] | None = None) -> list[dict]:
        """Finish leases whose run is over: result file written (cost read from it), pid dead, or ttl passed."""
        read_cost = read_cost or result_cost
        ended = []
        for lid, lease in list(st["leases"].items()):
            res = lease.get("result")
            if res and Path(res).is_file():
                ended.append(Ledger.end_lease(st, lid, now, read_cost(res)))
            elif lease.get("pid") and not _pid_alive(lease["pid"]):
                ended.append(Ledger.end_lease(st, lid, now))
            elif lease.get("until") and lease["until"] < now:
                ended.append(Ledger.end_lease(st, lid, now))
        return [e for e in ended if e]


def result_cost(path: str) -> float | None:
    """total_cost_usd of a `claude -p --output-format json` result file, if readable."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if isinstance(data, list):  # some versions emit the whole event list
        data = next((e for e in reversed(data) if isinstance(e, dict) and e.get("type") == "result"), {})
    cost = (data or {}).get("total_cost_usd")
    return float(cost) if isinstance(cost, (int, float)) else None
