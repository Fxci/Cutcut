"""OBS Studio WebSocket v5 client wrapper powered by obsws-python."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Protocol, Self

from cutcut.config import OBSConfig


class OBSClientProtocol(Protocol):
    """Minimal protocol implemented by OBSRecorderClient (and test doubles)."""

    def connect(self) -> None: ...
    def close(self) -> None: ...
    def set_record_directory(self, directory: str | Path) -> None: ...
    def is_recording(self) -> bool: ...
    def start_record(self) -> None: ...
    def stop_record(self) -> str: ...


class OBSRecorderClient:
    """Thin wrapper over `obsws_python.ReqClient` for recording automation."""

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

    def set_record_directory(self, directory: str | Path) -> None:
        target = Path(directory).resolve()
        target.mkdir(parents=True, exist_ok=True)
        self._require_client().set_record_directory(str(target))

    def get_record_directory(self) -> str:
        resp = self._require_client().get_record_directory()
        return str(getattr(resp, "record_directory", ""))

    def is_recording(self) -> bool:
        status = self._require_client().get_record_status()
        return bool(getattr(status, "output_active", False))

    def start_record(self) -> None:
        client = self._require_client()
        if self.is_recording():
            client.stop_record()
            time.sleep(self.config.post_stop_settle_sec)
        client.start_record()

    def stop_record(self) -> str:
        client = self._require_client()
        resp = client.stop_record()
        output_path = str(getattr(resp, "output_path", ""))
        if self.config.post_stop_settle_sec > 0:
            time.sleep(self.config.post_stop_settle_sec)
        return output_path
