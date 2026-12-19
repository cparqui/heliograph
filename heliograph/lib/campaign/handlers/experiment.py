"""`experiment` handler: runs a series (propose -> implement -> run -> evaluate) in the lab repo.

Placeholder in this skeleton: the series driver is moved into heliograph in the next step. Until then an
experiment epic is parked so a campaign that contains one reports it instead of silently skipping it.
"""
from __future__ import annotations

from ..types import Ctx, Result


def run(epic_id: str, ctx: Ctx) -> Result:
    return Result("parked", "experiment handler not installed yet", reason="experiment handler is a placeholder")
