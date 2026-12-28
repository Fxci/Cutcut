"""Native Windows Graphics Capture + WASAPI Process Loopback client.

Drives the bundled `cutcut-capture.exe` Rust helper process, which captures the
`cs2.exe` window via WGC and isolates its audio via WASAPI Process Loopback,
piping synchronized video/audio directly into FFmpeg NVENC / libx264.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cutcut.composer.ffmpeg import FFmpegDiagnostics, inspect_ffmpeg
from cutcut.config import RecorderConfig, RenderConfig

logger = logging.getLogger(__name__)

CAPTURE_EXE_NAME = "cutcut-capture.exe"
MIN_PROCESS_LOOPBACK_BUILD = 20348
MIN_WGC_BUILD = 18362
DEFAULT_STARTUP_TIMEOUT_SEC = 15.0

RunnerFn = Callable[[list[str]], subprocess.CompletedProcess[str]]
InspectFFmpegFn = Callable[[str], FFmpegDiagnostics]


@dataclass
class NativeCaptureDiagnostics:
    """Preflight diagnostics for the native Windows WGC + WASAPI capture helper."""

    available: bool
    exe_path: str | None = None
    windows_build: int | None = None
    wgc_supported: bool = False
    process_loopback_supported: bool = False
    cursor_toggle_supported: bool = False
    border_toggle_supported: bool = False
    detail: str = ""


def get_windows_build() -> int | None:
    """Return the Windows OS build number on win32, else None."""
    if sys.platform != "win32":
        return None
    try:
        return int(sys.getwindowsversion().build)
    except Exception:
        return None


def resolve_capture_exe(configured_path: str = "") -> Path | None:
    """Locate `cutcut-capture.exe` from config, bundle, package bin, repo build, or PATH."""
    if configured_path.strip():
        explicit = Path(configured_path.strip())
        if explicit.is_file():
            return explicit.resolve()
        found = shutil.which(configured_path.strip())
        if found:
            return Path(found).resolve()
        return None

    candidates: list[Path] = []

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / CAPTURE_EXE_NAME)
        candidates.append(Path(sys.executable).resolve().parent / CAPTURE_EXE_NAME)

    pkg_dir = Path(__file__).resolve().parent
    candidates.append(pkg_dir / "bin" / CAPTURE_EXE_NAME)

    repo_root = pkg_dir.parents[2] if len(pkg_dir.parents) >= 3 else pkg_dir
    if repo_root.name == "src" and repo_root.parent.exists():
        repo_root = repo_root.parent
    candidates.append(
        repo_root
        / "native"
        / "cutcut-capture"
        / "target"
        / "x86_64-pc-windows-gnu"
        / "release"
        / CAPTURE_EXE_NAME
    )
    candidates.append(
        repo_root / "native" / "cutcut-capture" / "target" / "release" / CAPTURE_EXE_NAME
    )
    candidates.append(Path.cwd() / CAPTURE_EXE_NAME)

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()

    for name in (CAPTURE_EXE_NAME, "cutcut-capture"):
        found = shutil.which(name)
        if found:
            return Path(found).resolve()

    return None


def _default_check_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 10.0,
        "check": False,
    }
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if creationflags:
        kwargs["creationflags"] = creationflags
    return subprocess.run(cmd, **kwargs)


def inspect_native_capture(
    recorder_config: RecorderConfig | None = None,
    *,
    runner: RunnerFn | None = None,
    windows_build: int | None = None,
) -> NativeCaptureDiagnostics:
    """Probe `cutcut-capture.exe` and Windows WGC/WASAPI capability."""
    cfg = recorder_config or RecorderConfig()
    exe = resolve_capture_exe(cfg.capture_exe_path)
    build = windows_build if windows_build is not None else get_windows_build()

    if exe is None:
        return NativeCaptureDiagnostics(
            available=False,
            windows_build=build,
            detail=(
                "未找到原生录屏组件 cutcut-capture.exe。"
                "可编译 native/cutcut-capture 或在 cutcut.toml "
                '设置 [recorder].backend = "obs" 回退。'
            ),
        )

    wgc_ok = build is None or build >= MIN_WGC_BUILD
    loopback_ok = build is None or build >= MIN_PROCESS_LOOPBACK_BUILD
    cursor_ok = build is None or build >= 19041
    border_ok = build is None or build >= MIN_PROCESS_LOOPBACK_BUILD

    # Run `cutcut-capture.exe check` when on Windows or when a test runner is explicitly supplied.
    if runner is not None or sys.platform == "win32":
        exec_runner = runner or _default_check_runner
        try:
            proc = exec_runner([str(exe), "check", "--audio-mode", cfg.audio_mode])
        except Exception as exc:
            return NativeCaptureDiagnostics(
                available=False,
                exe_path=str(exe),
                windows_build=build,
                detail=f"执行 {exe.name} check 失败: {exc}",
            )

        payload: dict[str, Any] = {}
        for line in reversed((proc.stdout or "").splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                with contextlib.suppress(json.JSONDecodeError):
                    payload = json.loads(line)
                break

        if payload:
            build = payload.get("windows_build", build)
            wgc_ok = bool(payload.get("wgc_supported", wgc_ok))
            loopback_ok = bool(payload.get("process_loopback_supported", loopback_ok))
            cursor_ok = bool(payload.get("cursor_toggle_supported", cursor_ok))
            border_ok = bool(payload.get("border_toggle_supported", border_ok))
            ok = bool(payload.get("ok", proc.returncode == 0))
            if cfg.audio_mode == "process_loopback" and not loopback_ok:
                ok = False
            msg = str(payload.get("message") or "").strip()
            if not ok:
                return NativeCaptureDiagnostics(
                    available=False,
                    exe_path=str(exe),
                    windows_build=build,
                    wgc_supported=wgc_ok,
                    process_loopback_supported=loopback_ok,
                    cursor_toggle_supported=cursor_ok,
                    border_toggle_supported=border_ok,
                    detail=msg
                    or (
                        f"当前系统 Build {build} 不支持 WASAPI 进程级音频回环"
                        f"（需要 >= {MIN_PROCESS_LOOPBACK_BUILD}），"
                        '请改用 [recorder].backend = "obs" 或 audio_mode = "none"。'
                    ),
                )
        elif proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            return NativeCaptureDiagnostics(
                available=False,
                exe_path=str(exe),
                windows_build=build,
                detail=f"{exe.name} 自检返回 {proc.returncode}: {err or '未知错误'}",
            )

    if cfg.audio_mode == "process_loopback" and not loopback_ok:
        return NativeCaptureDiagnostics(
            available=False,
            exe_path=str(exe),
            windows_build=build,
            wgc_supported=wgc_ok,
            process_loopback_supported=False,
            cursor_toggle_supported=cursor_ok,
            border_toggle_supported=border_ok,
            detail=(
                f"当前 Windows Build {build} 低于 {MIN_PROCESS_LOOPBACK_BUILD}，"
                "不支持 WASAPI 进程回环音频；请升级 Win11 或设置 [recorder].backend = \"obs\"。"
            ),
        )

    audio_label = "WASAPI 进程回环" if cfg.audio_mode == "process_loopback" else "静音"
    build_str = f"Win Build {build}" if build is not None else "已就绪"
    return NativeCaptureDiagnostics(
        available=wgc_ok,
        exe_path=str(exe),
        windows_build=build,
        wgc_supported=wgc_ok,
        process_loopback_supported=loopback_ok,
        cursor_toggle_supported=cursor_ok,
        border_toggle_supported=border_ok,
        detail=(
            f"{exe.name} ({build_str}) · WGC 窗口采集 + {audio_label} · "
            f"无光标={'开' if not cfg.capture_cursor else '关'} · "
            f"客户区裁剪={'开' if cfg.crop_client_area else '关'}"
        ),
    )


def _close_stream(stream: Any) -> None:
    if stream is not None:
        with contextlib.suppress(Exception):
            stream.close()


def _parse_event_line(raw_line: str) -> dict[str, Any] | None:
    line = raw_line.strip()
    if not line.startswith("{"):
        return None
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _terminate_process_tree(proc: Any, *, timeout: float = 3.0) -> None:
    """Terminate `proc` and its descendant tree (e.g. FFmpeg) and reap the handle."""
    if proc.poll() is not None:
        return

    pid = getattr(proc, "pid", None)
    if os.name == "nt" and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "timeout": timeout,
            "check": False,
        }
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if creationflags:
            kwargs["creationflags"] = creationflags
        with contextlib.suppress(Exception):
            res = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], **kwargs)
            if res.returncode == 0:
                proc.wait(timeout=timeout)
                return

    with contextlib.suppress(Exception):
        proc.terminate()
    try:
        proc.wait(timeout=min(2.0, timeout))
    except Exception:
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=min(2.0, timeout))


class NativeCaptureClient:
    """CaptureClientProtocol implementation powered by `cutcut-capture.exe` + FFmpeg."""

    backend_label: str = "NATIVE"

    def __init__(
        self,
        recorder_config: RecorderConfig,
        render_config: RenderConfig,
        *,
        popen_factory: Callable[..., Any] | None = None,
        inspect_ffmpeg_fn: InspectFFmpegFn = inspect_ffmpeg,
        windows_build: int | None = None,
        startup_timeout_sec: float = DEFAULT_STARTUP_TIMEOUT_SEC,
    ) -> None:
        self.recorder_config = recorder_config
        self.render_config = render_config
        self._popen_factory = popen_factory or subprocess.Popen
        self._inspect_ffmpeg = inspect_ffmpeg_fn
        self._windows_build = windows_build
        self._startup_timeout_sec = startup_timeout_sec

        self._capture_exe: Path | None = None
        self._ffmpeg_exe: str | None = None
        self._resolved_encoder: str = "libx264"
        self._record_dir: Path = Path(".")
        self._target_pid: int | None = None
        self._process_name: str = "cs2.exe"
        self._next_stem: str | None = None
        self._clip_counter: int = 0

        self._proc: Any | None = None
        self._active_output: Path | None = None
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._stderr_tail: deque[str] = deque(maxlen=40)
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None

    def set_target_process(
        self,
        pid: int | None = None,
        process_name: str = "cs2.exe",
    ) -> None:
        self._target_pid = pid
        self._process_name = process_name

    def set_next_output_stem(self, stem: str | None) -> None:
        self._next_stem = stem

    def connect(self) -> None:
        """Preflight capture binary, OS build, and FFmpeg before launching CS2."""
        exe = resolve_capture_exe(self.recorder_config.capture_exe_path)
        if exe is None:
            raise FileNotFoundError(
                "未找到原生录屏组件 cutcut-capture.exe。"
                "请先构建 native/cutcut-capture，"
                '或在 cutcut.toml 设置 [recorder].backend = "obs"。'
            )

        build = self._windows_build if self._windows_build is not None else get_windows_build()
        if (
            build is not None
            and self.recorder_config.audio_mode == "process_loopback"
            and build < MIN_PROCESS_LOOPBACK_BUILD
        ):
            raise RuntimeError(
                f"当前 Windows Build {build} 不支持 WASAPI 进程级回环音频"
                f"（需要 >= {MIN_PROCESS_LOOPBACK_BUILD}），"
                '请在 cutcut.toml 切换 [recorder].backend = "obs" 或 audio_mode = "none"。'
            )

        ff = self._inspect_ffmpeg(self.render_config.ffmpeg_path)
        if not ff.available or not ff.ffmpeg_path:
            raise FileNotFoundError(
                f"未找到 FFmpeg ({self.render_config.ffmpeg_path})，原生录屏需要 FFmpeg 编码落盘。"
            )

        if self.render_config.encoder in ("auto", "copy"):
            self._resolved_encoder = "h264_nvenc" if "h264_nvenc" in ff.encoders else "libx264"
        else:
            self._resolved_encoder = self.render_config.encoder

        self._capture_exe = exe
        self._ffmpeg_exe = ff.ffmpeg_path

    def prepare_capture(self) -> None:
        """No-op: cursor/border/crop flags are passed directly on each recording spawn."""

    def set_record_directory(self, directory: str | Path) -> None:
        target = Path(directory).resolve()
        target.mkdir(parents=True, exist_ok=True)
        self._record_dir = target

    def is_recording(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def build_record_command(self, output_path: Path) -> list[str]:
        """Build the `cutcut-capture.exe record ...` CLI command."""
        if self._capture_exe is None or self._ffmpeg_exe is None:
            raise RuntimeError("NativeCaptureClient is not connected.")

        fps = self.render_config.fps or 60
        cmd = [
            str(self._capture_exe),
            "record",
            "--output",
            str(output_path),
            "--ffmpeg",
            self._ffmpeg_exe,
            "--fps",
            str(fps),
            "--encoder",
            self._resolved_encoder,
            "--nvenc-preset",
            self.render_config.nvenc_preset,
            "--cq",
            str(self.render_config.cq),
            "--crf",
            str(self.render_config.crf),
            "--audio-mode",
            self.recorder_config.audio_mode,
            "--audio-bitrate",
            self.render_config.audio_bitrate,
            "--cursor",
            "true" if self.recorder_config.capture_cursor else "false",
            "--hide-border",
            "true" if self.recorder_config.hide_border else "false",
            "--crop-client-area",
            "true" if self.recorder_config.crop_client_area else "false",
        ]
        if self._target_pid is not None and self._target_pid > 0:
            cmd.extend(["--pid", str(self._target_pid)])
        else:
            cmd.extend(["--process-name", self._process_name])
        return cmd

    def _start_pipe_readers(self, proc: Any) -> None:
        self._stdout_queue = queue.Queue()
        self._stderr_tail = deque(maxlen=40)

        def _pump_stdout() -> None:
            stream = getattr(proc, "stdout", None)
            if stream is None:
                self._stdout_queue.put(None)
                return
            try:
                with contextlib.suppress(Exception):
                    for line in stream:
                        self._stdout_queue.put(line)
            finally:
                _close_stream(stream)
                self._stdout_queue.put(None)

        def _pump_stderr() -> None:
            stream = getattr(proc, "stderr", None)
            if stream is None:
                return
            try:
                with contextlib.suppress(Exception):
                    for line in stream:
                        text = line.rstrip()
                        if text:
                            self._stderr_tail.append(text)
            finally:
                _close_stream(stream)

        self._stdout_thread = threading.Thread(target=_pump_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=_pump_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _join_pipe_readers(self, timeout: float = 1.0) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        for attr in ("_stdout_thread", "_stderr_thread"):
            thread = getattr(self, attr, None)
            if thread is None:
                continue
            remaining = deadline - time.monotonic()
            if thread.is_alive() and remaining > 0:
                thread.join(timeout=remaining)
            if not thread.is_alive():
                setattr(self, attr, None)

    def _drain_stdout_queue(self) -> list[str]:
        lines: list[str] = []
        while True:
            try:
                item = self._stdout_queue.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                lines.append(item)
        return lines

    def _format_stderr_tail(self) -> str:
        if not self._stderr_tail:
            return ""
        return " | stderr: " + " ; ".join(list(self._stderr_tail)[-6:])

    def _terminate_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        _close_stream(getattr(proc, "stdin", None))
        _terminate_process_tree(proc)
        self._join_pipe_readers(timeout=1.0)
        if self._stdout_thread is None:
            _close_stream(getattr(proc, "stdout", None))
        if self._stderr_thread is None:
            _close_stream(getattr(proc, "stderr", None))
        self._stdout_thread = None
        self._stderr_thread = None

    def start_record(self) -> None:
        if self.is_recording():
            raise RuntimeError("原生录屏正在录制，请先结束当前录制。")

        self._clip_counter += 1
        stem = self._next_stem or f"clip{self._clip_counter:02d}"
        self._next_stem = None
        output_path = self._record_dir / f"{stem}.mp4"
        cmd = self.build_record_command(output_path)

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if creationflags:
            popen_kwargs["creationflags"] = creationflags

        logger.info("Starting native capture: %s", " ".join(cmd))
        proc = self._popen_factory(cmd, **popen_kwargs)
        self._proc = proc
        self._active_output = output_path
        self._start_pipe_readers(proc)

        deadline = time.monotonic() + self._startup_timeout_sec
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._terminate_proc()
                raise TimeoutError(
                    f"原生录屏启动超时（>{self._startup_timeout_sec:.0f}s 未就绪）"
                    f"{self._format_stderr_tail()}"
                )
            try:
                raw_line = self._stdout_queue.get(timeout=min(0.25, remaining))
            except queue.Empty:
                if proc.poll() is not None:
                    self._join_pipe_readers(timeout=1.0)
                    for drained in self._drain_stdout_queue():
                        evt = _parse_event_line(drained)
                        if evt is not None and evt.get("event") == "error":
                            msg = str(evt.get("message") or "未知采集错误")
                            self._terminate_proc()
                            raise RuntimeError(
                                f"原生录屏启动失败: {msg}{self._format_stderr_tail()}"
                            ) from None
                    rc = proc.returncode
                    self._terminate_proc()
                    raise RuntimeError(
                        f"原生录屏进程提前退出 (code={rc}){self._format_stderr_tail()}"
                    ) from None
                continue

            if raw_line is None:
                self._join_pipe_readers(timeout=1.0)
                rc = proc.poll()
                self._terminate_proc()
                raise RuntimeError(
                    f"原生录屏未发出 ready 事件即退出 (code={rc}){self._format_stderr_tail()}"
                )

            evt = _parse_event_line(raw_line)
            if evt is None:
                continue

            event_name = evt.get("event")
            if event_name == "ready":
                logger.info(
                    "Native capture ready: %sx%s pid=%s audio=%s",
                    evt.get("width"),
                    evt.get("height"),
                    evt.get("pid"),
                    evt.get("audio"),
                )
                return
            if event_name == "error":
                msg = str(evt.get("message") or "未知采集错误")
                self._terminate_proc()
                raise RuntimeError(f"原生录屏启动失败: {msg}{self._format_stderr_tail()}")

    def stop_record(self) -> str:
        proc = self._proc
        expected_out = self._active_output
        if proc is None:
            return str(expected_out) if expected_out is not None else ""

        try:
            stdin = getattr(proc, "stdin", None)
            if stdin is not None:
                with contextlib.suppress(OSError, ValueError):
                    stdin.write("stop\n")
                    stdin.flush()
                with contextlib.suppress(OSError, ValueError):
                    stdin.close()

            deadline = time.monotonic() + self.recorder_config.stop_timeout_sec
            stopped_output: str | None = None
            error_msg: str | None = None

            def _consume_stop_line(raw_line: str) -> None:
                nonlocal stopped_output, error_msg
                evt = _parse_event_line(raw_line)
                if evt is None:
                    return
                event_name = evt.get("event")
                if event_name == "stopped":
                    stopped_output = str(evt.get("output") or "")
                elif event_name == "error":
                    error_msg = str(evt.get("message") or "停录失败")

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"原生录屏停录与封装超时（>{self.recorder_config.stop_timeout_sec:.0f}s）"
                        f"{self._format_stderr_tail()}"
                    )
                try:
                    raw_line = self._stdout_queue.get(timeout=min(0.25, remaining))
                except queue.Empty:
                    if proc.poll() is not None:
                        self._join_pipe_readers(timeout=1.0)
                        for drained in self._drain_stdout_queue():
                            _consume_stop_line(drained)
                        break
                    continue

                if raw_line is None:
                    self._join_pipe_readers(timeout=1.0)
                    break

                _consume_stop_line(raw_line)

            wait_left = max(0.5, deadline - time.monotonic())
            rc = proc.wait(timeout=wait_left)
            self._join_pipe_readers(timeout=1.0)
            for drained in self._drain_stdout_queue():
                _consume_stop_line(drained)
            if error_msg is not None:
                raise RuntimeError(f"原生录屏失败: {error_msg}{self._format_stderr_tail()}")
            if rc != 0:
                raise RuntimeError(
                    f"原生录屏异常退出 (code={rc}){self._format_stderr_tail()}"
                )

            final_path = stopped_output or (str(expected_out) if expected_out else "")
            if not final_path or not Path(final_path).exists():
                raise RuntimeError(
                    f"原生录屏未生成有效输出文件: {final_path}{self._format_stderr_tail()}"
                )
            return final_path
        finally:
            self._terminate_proc()
            self._active_output = None

    def close(self) -> None:
        self._terminate_proc()
        self._active_output = None
