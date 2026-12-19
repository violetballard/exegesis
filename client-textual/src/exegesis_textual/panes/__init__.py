from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PaneCopy:
    pane_id: str
    title: str
    summary: str
    bullets: tuple[str, ...]


__all__ = ["PaneCopy"]
