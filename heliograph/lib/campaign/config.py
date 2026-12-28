"""Campaign configuration: defaults overlaid with <meta_repo>/.heliograph/campaign.yaml."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = {
    "initiative": None,            # slug or list of slugs: pull only epics labelled initiative:<slug>; required by pull
    "retry_parked": False,         # pull epics again after they parked or failed in an earlier campaign
    # Epics carrying one of these labels are never pulled. needs:plan / needs:charter are NOT here: such epics are
    # pulled with plan / charter stage nodes in front of them (see USAGE.md, "Campaign subgraph").
    "exclude_labels": ["hold"],
    "kinds": ["build", "experiment", "design", "feature"],  # epic kinds with a handler; any other kind: label is excluded
    "stage_work": {"plan": 1.0, "charter": 1.0, "gate": 0.0},
    "satisfied_by_done_kinds": ["experiment"],   # kinds whose handler's `done` satisfies dependents (others need the epic closed)
    # An experiment epic's charter stage comes `after` its open blockers of these kinds (the build it measures);
    # [] switches this off. Experiment blockers count when their kind is in satisfied_by_done_kinds.
    "charter_waits_for": ["build"],
    # Auto-retry of parked items in the running campaign, by park kind (see Result.kind): backoff_min per attempt, then
    # the item is `stopped` and the owner is told. question / review / other are never retried automatically.
    "retry": {"transient": {"backoff_min": [1, 5, 15], "max": 3}, "crash": {"backoff_min": [1], "max": 1}},
    "gate_poll_s": 60,             # how often a waiting campaign re-reads its awaited gates
    "wait_gate_h": 24,             # a campaign that only waits on gates ends `halted: awaiting human` after this long
    "require_kind": True,          # epics without a kind:<x> label are never pulled
    "campaigns_dir": "campaigns",  # relative to the meta repo
    # a draft is filled to target_hours; an experiment stops at a series boundary after experiment_cap_h and carries
    # over. max_work (abstract units) now only bounds plan-approval extensions.
    "campaign": {"max_items": 8, "max_work": 12.0, "target_hours": 20.0, "experiment_cap_h": 10.0,
                 "default_hours": {"experiment": 8.0, "build": 2.0, "design": 1.0, "feature": 3.0, "plan": 0.5,
                                   "charter": 0.5}},
    "extend_max_work": None,       # cap on a campaign's total work after plan-approval extensions; None = 2x campaign.max_work
    "plan_identity": None,         # identity that drafts plans (gets the architect task); None = first one holding the architect role
    "work_weights": {"gpu_h": 1.0, "claude": 20.0, "build_h": 1.0, "default": 1.0},
    "ranking": {"alternate_tracks": True},
    "continuation": {
        "policy": "manual",        # manual | gate | timeout | auto
        "timeout_h": 12,           # timeout policy: auto-approve after this long without a veto
        "max_campaigns_per_day": 2,
        "gate_assignee": "tai",
    },
    "report": {"every_h": 24, "notify_cmd": None},
    "budget": {},                  # passed to handlers as ctx.budget
    "usage": {                     # Claude usage gate, see USAGE.md (more keys: lib/usage.py DEFAULTS)
        "five_hour_ceiling": 0.50,
        "five_hour_ramp_start": 0.50,
        "five_hour_ceiling_at_reset": 1.00,
        "call_guard_usd": 6,
        "probe_max_age_s": 600,
    },
    "repos": [],                   # repos (slug under the meta repo, or a path) synced at campaign start; [] = only the epics' own
    "sync": {"enabled": True},     # fetch + fast-forward project repos (lib/gitsync.py); never touches dirty/diverged checkouts
    "max_wall_h": 48,
    "max_consecutive_failures": 2,
    "actor": "campaign",
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def initiatives(cfg: dict | None) -> list[str]:
    """The `initiative` setting as a list: one slug, a list of slugs, or unset (empty list)."""
    v = (cfg or {}).get("initiative")
    vals = v if isinstance(v, (list, tuple)) else [v]
    return list(dict.fromkeys(str(x) for x in vals if x))


def load(meta_repo: Path, overrides: dict | None = None) -> dict:
    env = os.environ.get("HELIOGRAPH_CAMPAIGN_CONFIG")  # explicit config file, e.g. to keep a trial run out of the project
    path = Path(env) if env else Path(meta_repo) / ".heliograph" / "campaign.yaml"
    cfg = copy.deepcopy(DEFAULTS)
    if path.exists():
        cfg = _merge(cfg, yaml.safe_load(path.read_text()) or {})
    if overrides:
        cfg = _merge(cfg, overrides)
    return cfg


def campaigns_root(meta_repo: Path, cfg: dict) -> Path:
    return Path(meta_repo) / cfg["campaigns_dir"]
