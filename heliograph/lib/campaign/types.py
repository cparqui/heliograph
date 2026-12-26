from __future__ import annotations
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

@dataclass
class Ctx:
    meta_repo: Path                      # parhelion root (where .beads and dispatch.sh's meta-repo live)
    campaign_id: str
    campaign_dir: Path                   # contains PAUSE / STOP files, decisions.jsonl
    budget: dict[str, Any] = field(default_factory=dict)
    dry_run: bool = False
    br: Callable[..., Any] | None = None        # injectable: br(*args, json=True) -> parsed output
    dispatch: Callable[..., Any] | None = None  # injectable: dispatch(task_id, action=None, dry_run=False) -> dict
    log: Callable[[str, dict], None] = lambda event, data: None  # decision/event logger
    sleep: Callable[[float], None] | None = None  # injectable for tests
    now: Callable[[], float] | None = None
    usage_gate: Callable[[], None] | None = None  # blocks until usage has room; raises UsageHalt / UsageInterrupted
    usage_lease: Callable[[str], Any] | None = None  # usage_lease(label) -> usage.Lease: blocks, then grants one run its budget
    worker_usd: float | None = None      # --max-budget-usd for the next dispatch (set from its lease)
    budget_resume: bool = False          # the next dispatch resumes a budget-stopped worker
    cap_s: float | None = None           # experiment run time after which it carries over at a series boundary
    awaiting_ok: bool = False            # run by the campaign driver: a handler may return Result(awaiting=<gate>) instead of parking

@dataclass
class Result:
    status: Literal["done", "parked", "failed"]
    summary: str
    reason: str | None = None            # why parked/failed
    artifacts: list[str] = field(default_factory=list)  # PR/branch/gate ids, log paths
    cost: dict[str, Any] = field(default_factory=dict)  # e.g. {"dispatches": 3, "wall_s": 5400}
    retry: bool = False                  # parked only temporarily (paused/stopped/usage): a resumed run picks it up again
    kind: str = "other"                  # park class: transient | question | review | crash | other (drives auto-retry / resume)
    outcome: str | None = None           # experiment that ran to the end: "met" | "not-met" (the epic is closed)
    carried: bool = False                # stopped at the time cap, unfinished: the next pull continues it
    wait_s: float | None = None          # not finished, nothing to decide: run the handler again after this long
    awaiting: str | None = None          # id of the human gate the handler filed/found: the driver waits on it instead of parking
