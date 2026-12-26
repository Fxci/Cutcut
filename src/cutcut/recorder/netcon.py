"""TCP client for CS2's built-in -netconport developer console."""

from __future__ import annotations

import logging
import re
import socket
import time
from pathlib import PureWindowsPath
from typing import Self

logger = logging.getLogger(__name__)

_MARKED_TICK = re.compile(r"Marked tick (\d+) in '([^'\r\n]+)'", re.IGNORECASE)

# Older console formats accepted by parse_tick_from_console:
#   "Currently playing demo.dem at tick 12345 / 98765"
#   "tick: 12345"
#   "Tick 12345"
_TICK_PATTERNS = (
    re.compile(r"at\s+tick\s+(\d+)", re.IGNORECASE),
    re.compile(r"current\s+tick\s*[:=]?\s*(\d+)", re.IGNORECASE),
    re.compile(r"\btick\s*[:=]\s*(\d+)", re.IGNORECASE),
    re.compile(r"\btick\s+(\d+)\s*/\s*\d+", re.IGNORECASE),
)


def parse_tick_from_console(output: str) -> int | None:
    """Extract the latest demo tick number reported by CS2 console output."""
    if marks := _MARKED_TICK.findall(output):
        return int(marks[-1][0])
    matches: list[int] = []
    for pattern in _TICK_PATTERNS:
        for found in pattern.findall(output):
            try:
                matches.append(int(found))
            except ValueError:
                continue
    return matches[-1] if matches else None


class CS2NetconClient:
    """Synchronous TCP client for sending commands and reading console output from CS2."""

    def __init__(self, host: str = "127.0.0.1", port: int = 2121, timeout: float = 2.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def connect(self, retry_timeout_sec: float = 30.0, retry_interval_sec: float = 0.5) -> None:
        """Connect to CS2 netcon TCP server, retrying until CS2 finishes starting."""
        deadline = time.monotonic() + retry_timeout_sec
        last_err: Exception | None = None

        while True:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            try:
                sock.connect((self.host, self.port))
                self._sock = sock
                return
            except OSError as exc:
                sock.close()
                last_err = exc
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Could not connect to CS2 netcon at {self.host}:{self.port} "
                        f"within {retry_timeout_sec:.1f}s. "
                        f"Ensure CS2 was launched with `-netconport {self.port}`."
                    ) from last_err
                time.sleep(retry_interval_sec)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def send(self, command: str) -> None:
        """Send a single console command to CS2."""
        if self._sock is None:
            raise RuntimeError("CS2NetconClient is not connected.")
        payload = (command.strip() + "\n").encode("utf-8")
        self._sock.sendall(payload)

    def read_available(self, wait_sec: float = 0.15) -> str:
        """Drain any pending output currently buffered on the TCP socket."""
        if self._sock is None:
            raise RuntimeError("CS2NetconClient is not connected.")

        chunks: list[bytes] = []
        end_time = time.monotonic() + wait_sec
        prev_timeout = self._sock.gettimeout()
        try:
            while True:
                remaining = end_time - time.monotonic()
                if remaining <= 0:
                    break
                self._sock.settimeout(min(0.05, remaining))
                try:
                    data = self._sock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
                except TimeoutError:
                    if chunks:
                        break
                except OSError:
                    break
        finally:
            self._sock.settimeout(prev_timeout)

        return b"".join(chunks).decode("utf-8", errors="replace")

    def query(self, command: str, wait_sec: float = 0.25) -> str:
        """Drain stale output, send command, and collect its console response."""
        self.read_available(wait_sec=0.02)
        self.send(command)
        return self.read_available(wait_sec=wait_sec)

    def get_current_tick(
        self, wait_sec: float = 0.2, *, demo_name: str | None = None
    ) -> int | None:
        """Read a demo-relative tick. demo_info only prints file metadata on CS2."""
        response = self.query("demo_marktick", wait_sec=wait_sec)
        # Ignore unrelated game ticks and asynchronous seek diagnostics.
        marks = _MARKED_TICK.findall(response)
        if not marks:
            return None
        tick, name = marks[-1]
        if demo_name and PureWindowsPath(name) != PureWindowsPath(demo_name):
            return None
        return int(tick)

    def wait_for_tick(
        self,
        target_tick: int,
        *,
        fallback_duration_sec: float,
        poll_interval_sec: float = 0.15,
        timeout_margin_sec: float = 10.0,
        demo_name: str | None = None,
        demo_end_grace_sec: float = 0.75,
        stall_timeout_sec: float = 2.5,
    ) -> int | None:
        """Wait until demo reaches `target_tick`, falling back to wall-clock duration.

        If CS2 replies to `demo_marktick` with parseable tick numbers, we stop as soon
        as `current_tick >= target_tick`. On the final round of a demo, CS2 may finish
        playback and exit back to the menu (or freeze on the last tick) before reaching
        `target_tick`; detecting consecutive missing ticks or a prolonged tick stall lets
        us stop cleanly instead of recording 10s of lobby/frozen tail.
        """
        start = time.monotonic()
        hard_deadline = start + max(fallback_duration_sec, 1.0) + timeout_margin_sec
        fallback_deadline = start + max(fallback_duration_sec, 0.1)

        observed_valid_tick = False
        last_tick: int | None = None
        missing_since: float | None = None
        stalled_since: float | None = None

        while True:
            now = time.monotonic()
            if now >= hard_deadline:
                return last_tick

            tick = self.get_current_tick(
                wait_sec=min(0.15, poll_interval_sec),
                demo_name=demo_name,
            )
            if tick is not None:
                missing_since = None
                if last_tick is not None and tick <= last_tick:
                    if stalled_since is None:
                        stalled_since = now
                    elif stall_timeout_sec > 0 and (now - stalled_since) >= stall_timeout_sec:
                        logger.warning(
                            "CS2 demo tick 在 %s 处停滞超过 %.1fs（疑似末回合结束），提前收尾停录",
                            tick,
                            stall_timeout_sec,
                        )
                        return last_tick
                else:
                    stalled_since = None
                observed_valid_tick = True
                last_tick = tick
                if tick >= target_tick:
                    return tick
            elif observed_valid_tick:
                if missing_since is None:
                    missing_since = now
                elif demo_end_grace_sec > 0 and (now - missing_since) >= demo_end_grace_sec:
                    logger.warning(
                        "CS2 demo 疑似已播放结束返回大厅 (last_tick=%s, target=%s)，提前收尾停录",
                        last_tick,
                        target_tick,
                    )
                    return last_tick
            elif now >= fallback_deadline:
                return None

            sleep_for = min(poll_interval_sec, max(0.0, hard_deadline - time.monotonic()))
            if sleep_for > 0:
                time.sleep(sleep_for)
