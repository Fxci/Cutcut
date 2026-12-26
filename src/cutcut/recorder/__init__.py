"""CS2 demo automation and native / OBS recording backends."""

from __future__ import annotations

from collections.abc import Callable

from cutcut.config import CutcutConfig
from cutcut.models import HighlightClip
from cutcut.recorder.base import CaptureClientProtocol, RecorderBackend
from cutcut.recorder.cs2_obs import CS2OBSRecorder
from cutcut.recorder.native import (
    NativeCaptureClient,
    NativeCaptureDiagnostics,
    inspect_native_capture,
    resolve_capture_exe,
)
from cutcut.recorder.netcon import CS2NetconClient
from cutcut.recorder.obs import OBSRecorderClient


def create_recorder(
    config: CutcutConfig,
    *,
    on_clip_progress: Callable[[int, int, HighlightClip, str], None] | None = None,
) -> RecorderBackend:
    """Instantiate the configured recorder backend (`native` WGC+WASAPI or fallback `obs`)."""
    if config.recorder.backend == "obs":
        return CS2OBSRecorder(
            config.cs2,
            config.obs,
            on_clip_progress=on_clip_progress,
            backend_label="OBS",
            use_obs_recording_dir=True,
        )
    return CS2OBSRecorder(
        config.cs2,
        config.obs,
        obs_factory=lambda: NativeCaptureClient(config.recorder, config.render),
        on_clip_progress=on_clip_progress,
        backend_label="NATIVE",
        use_obs_recording_dir=False,
    )


__all__ = [
    "CS2NetconClient",
    "CS2OBSRecorder",
    "CaptureClientProtocol",
    "NativeCaptureClient",
    "NativeCaptureDiagnostics",
    "OBSRecorderClient",
    "RecorderBackend",
    "create_recorder",
    "inspect_native_capture",
    "resolve_capture_exe",
]
