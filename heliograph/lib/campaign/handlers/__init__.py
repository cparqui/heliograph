from __future__ import annotations

from typing import Callable

from . import build, design, experiment

# epic ``kind:`` label -> handler(epic_id, ctx) -> Result.
# A new workflow kind registers itself here.
REGISTRY: dict[str, Callable] = {
    "build": build.run,
    "experiment": experiment.run,
    "design": design.run,
}
