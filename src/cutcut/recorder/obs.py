"""OBS Studio WebSocket v5 client wrapper powered by obsws-python."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Self

from cutcut.config import OBSConfig
from cutcut.recorder.base import CaptureClientProtocol

logger = logging.getLogger(__name__)

# Backward-compatible alias retained for callers and tests importing OBSClientProtocol.
OBSClientProtocol = CaptureClientProtocol


class OBSRecorderClient:
    """Thin wrapper over `obsws_python.ReqClient` for recording automation."""

    backend_label: str = "OBS"

    def __init__(self, config: OBSConfig) -> None:
        self.config = config
        self._client: Any | None = None

    def connect(self) -> None:
        import obsws_python as obs

        self._client = obs.ReqClient(
            host=self.config.host,
            port=self.config.port,
            password=self.config.password,
            timeout=self.config.timeout_sec,
        )

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.disconnect()
            except Exception:
                pass
            finally:
                self._client = None

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _require_client(self) -> Any:
        if self._client is None:
            raise RuntimeError("OBSRecorderClient is not connected.")
        return self._client

    def cursor_sources(self) -> list[tuple[str, str, bool]]:
        """List enabled cursor settings as (source, key, explicitly targets CS2)."""
        client = self._require_client()
        scene = client.get_current_program_scene().current_program_scene_name
        sources = []
        for item in client.get_scene_item_list(scene).scene_items:
            kind = item["inputKind"]
            if not item["sceneItemEnabled"] or kind not in (
                "game_capture",
                "window_capture",
                "monitor_capture",
            ):
                continue
            name = item["sourceName"]
            defaults = client.get_input_default_settings(kind).default_input_settings
            settings = {**defaults, **client.get_input_settings(name).input_settings}
            key = "capture_cursor" if "capture_cursor" in settings else "cursor"
            targets_cs2 = (
                kind == "window_capture"
                or (kind == "game_capture" and settings.get("capture_mode") == "window")
            ) and (settings.get("window") or "").lower().endswith(":cs2.exe")
            if settings.get(key):
                sources.append((name, key, targets_cs2))
        return sources

    def prepare_capture(self) -> None:
        """Keep cursor capture disabled on explicitly bound CS2 inputs."""
        client = self._require_client()
        sources = self.cursor_sources()
        if not sources:
            return
        streaming = bool(client.get_stream_status().output_active)
        for name, key, targets_cs2 in sources:
            if not targets_cs2 or streaming:
                logger.warning("OBS 源 %s 仍会捕获光标，请在源属性中取消勾选「捕获光标」", name)
                continue
            client.set_input_settings(name, {key: False}, True)
            if client.get_input_settings(name).input_settings.get(key) is not False:
                raise RuntimeError(f"无法关闭 OBS 源 {name} 的「捕获光标」")

    def set_record_directory(self, directory: str | Path) -> None:
        target = Path(directory).resolve()
        target.mkdir(parents=True, exist_ok=True)
        self._require_client().set_record_directory(str(target))

    def set_target_process(
        self,
        pid: int | None = None,
        process_name: str = "cs2.exe",
    ) -> None:
        """No-op: OBS sources bind their capture target in OBS scene settings."""

    def set_next_output_stem(self, stem: str | None) -> None:
        """No-op: OBS chooses raw filenames and Cutcut relocates after stop."""

    def get_record_directory(self) -> str:
        resp = self._require_client().get_record_directory()
        return str(getattr(resp, "record_directory", ""))

    def is_recording(self) -> bool:
        status = self._require_client().get_record_status()
        return bool(getattr(status, "output_active", False))

    def start_record(self) -> None:
        client = self._require_client()
        if self.is_recording():
            raise RuntimeError("OBS 正在录制，请先结束当前录制。")
        client.start_record()

    def stop_record(self) -> str:
        client = self._require_client()
        resp = client.stop_record()
        output_path = str(getattr(resp, "output_path", ""))
        deadline = time.monotonic() + max(5.0, self.config.timeout_sec)
        while time.monotonic() < deadline and self.is_recording():
            time.sleep(0.2)
        if self.config.post_stop_settle_sec > 0:
            time.sleep(self.config.post_stop_settle_sec)
        return output_path
