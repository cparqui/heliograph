"""`design` handler: not implemented (v1). Parks the epic so a human picks it up."""
from __future__ import annotations

from ..types import Ctx, Result


def run(epic_id: str, ctx: Ctx) -> Result:
    return Result("parked", "design workflow not implemented", reason="design epics are handled by a human for now")
