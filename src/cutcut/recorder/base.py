"""Abstract interfaces for Cutcut recording and capture backends (native WGC/WASAPI, OBS)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from cutcut.models import HighlightClip, TimelinePlan


class CaptureClientProtocol(Protocol):
    """Minimal capture lifecycle protocol shared by native and OBS capture clients."""

    backend_label: str

    def connect(self) -> None: ...
    def close(self) -> None: ...
    def prepare_capture(self) -> None: ...
    def set_record_directory(self, directory: str | Path) -> None: ...
    def set_target_process(
        self,
        pid: int | None = None,
        process_name: str = "cs2.exe",
    ) -> None: ...
    def set_next_output_stem(self, stem: str | None) -> None: ...
    def is_recording(self) -> bool: ...
    def start_record(self) -> None: ...
    def stop_record(self) -> str: ...


class RecorderBackend(ABC):
    """Contract for turning a TimelinePlan's selected clips into recorded raw video files."""

    @abstractmethod
    def record_plan(
        self,
        plan: TimelinePlan,
        output_dir: str | Path,
        *,
        dry_run: bool = False,
        force: bool = False,
        on_clip_saved: Callable[[TimelinePlan, HighlightClip], None] | None = None,
    ) -> TimelinePlan:
        """Record all selected clips in `plan` and populate each clip's `recorded_path`."""
