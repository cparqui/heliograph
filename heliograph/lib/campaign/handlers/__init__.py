from __future__ import annotations

from typing import Callable

from . import build, design, experiment, feature, plan

# epic ``kind:`` label -> handler(epic_id, ctx) -> Result.
# A new workflow kind registers itself here.
REGISTRY: dict[str, Callable] = {
    "build": build.run,
    "experiment": experiment.run,
    "design": design.run,
    "feature": feature.run,
    # stage nodes created by pull for needs:plan / needs:charter epics
    "plan": plan.run,
    "charter": feature.run_charter_stage,
}
