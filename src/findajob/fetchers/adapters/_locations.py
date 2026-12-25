"""Per-tenant target location reader (#372)."""

from __future__ import annotations

from pathlib import Path

from findajob.location_gate import DEFAULT_TARGETS, target_lines
from findajob.paths import BASE


def _path() -> Path:
    return Path(BASE) / "config" / "target_locations.txt"


def read_target_locations(path: Path | None = None) -> list[str]:
    """Return per-tenant target locations; ``location_gate.DEFAULT_TARGETS`` if absent/empty."""
    return target_lines(path or _path()) or list(DEFAULT_TARGETS)
