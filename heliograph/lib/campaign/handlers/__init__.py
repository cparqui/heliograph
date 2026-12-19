from __future__ import annotations

from typing import Callable

from . import build

# epic ``kind:`` label -> handler(epic_id, ctx) -> Result.
# Other handler kinds register themselves here.
REGISTRY: dict[str, Callable] = {
    "build": build.run,
}
