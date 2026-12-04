"""Pure load/capacity helpers shared by every layer (design doc §2.3).

This module is a leaf: it imports nothing from the project, so the routing
algorithms, the repositories and the services can all depend on it without
forming a cycle. It exists because ``effective_weight`` used to live in
``route_algorithm/least_connection.py`` and ``repositories/servers.py`` had to
import it lazily to avoid a circular import (the old comment there read "a
module-level import makes every cold CLI entry point die on the cycle").
"""
from __future__ import annotations

from typing import Any


def effective_weight(server: Any) -> int:
    """Server capacity multiplier. Falls back to 1 for missing/invalid values."""
    weight = getattr(server, "weight", 1)
    try:
        weight = int(weight)
    except (TypeError, ValueError):
        weight = 1
    return weight if weight >= 1 else 1


def normalized_load(server: Any, load: float) -> float:
    """In-flight load divided by the server's capacity multiplier."""
    return load / effective_weight(server)
