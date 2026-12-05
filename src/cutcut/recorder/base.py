"""Abstract interface for Cutcut recording backends (OBS, future HLAE, etc.)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from cutcut.models import TimelinePlan


class RecorderBackend(ABC):
    """Contract for turning a TimelinePlan's selected clips into recorded raw video files."""

    @abstractmethod
    def record_plan(
        self,
        plan: TimelinePlan,
        output_dir: str | Path,
        *,
        dry_run: bool = False,
    ) -> TimelinePlan:
        """Record all selected clips in `plan` and populate each clip's `recorded_path`."""
