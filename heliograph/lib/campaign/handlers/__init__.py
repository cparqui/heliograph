from __future__ import annotations

from typing import Callable

from . import build, design, experiment, plan

# epic ``kind:`` label -> handler(epic_id, ctx) -> Result.
# A new workflow kind registers itself here.
REGISTRY: dict[str, Callable] = {
    "build": build.run,
    "experiment": experiment.run,
    "design": design.run,
    # stage nodes created by pull for needs:plan / needs:charter epics
    "plan": plan.run,
    "charter": experiment.run_charter,
}
