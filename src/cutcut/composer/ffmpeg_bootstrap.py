"""Automatic FFmpeg detection, local portable installation, and Windows setup dialogs."""

from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from cutcut import __version__
from cutcut.config import CutcutConfig, RenderConfig

FFMPEG_DOWNLOAD_URLS: tuple[tuple[str, str], ...] = (
    (
        "gyan.dev 官方发行版",
        "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    ),
    (
        "GitHub BtbN 镜像",
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
    ),
)

DOWNLOAD_CHUNK_BYTES = 256 * 1024
DOWNLOAD_TIMEOUT_SEC = 30.0
MIN_BINARY_BYTES = 1024 * 1024  # 1 MiB sanity floor for static Windows ffmpeg/ffprobe
_PROGRESS_THROTTLE_SEC = 0.08

ProgressCallback = Callable[[str, float | None], None]
VerifyRunnerFn = Callable[[list[str]], subprocess.CompletedProcess[str]]


class FFmpegDownloadCancelledError(RuntimeError):
    """Raised when the user cancels FFmpeg download or installation."""


def _exe_name(stem: str) -> str:
    return f"{stem}.exe" if sys.platform == "win32" else stem


def _is_bare_command(value: str) -> bool:
    return "/" not in value and "\\" not in value


def local_ffmpeg_search_dirs(
    workdir: Path | None = None,
    *,
    executable: Path | None = None,
    frozen: bool | None = None,
) -> list[Path]:
    """Return ordered local directories where Cutcut stores/discovers portable FFmpeg."""
    candidates: list[Path] = []
    base = (workdir or Path.cwd()).resolve()
    candidates.append(base / "bin")

    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    if is_frozen or executable is not None:
        exe_dir = (executable or Path(sys.executable)).resolve().parent
        candidates.append(exe_dir / "bin")

    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(Path(local_app_data) / "Cutcut" / "bin")

    deduped: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = os.path.normcase(os.path.normpath(str(path)))
        if key not in seen:
            seen.add(key)
            deduped.append(path)
    return deduped


def _is_dir_writable(directory: Path) -> bool:
    """Test write access without leaving behind empty subdirectories on cancellation."""
    probe_root = directory if directory.exists() else directory.parent
    if not probe_root.is_dir():
        return False
    probe = probe_root / f".cutcut_write_probe_{os.getpid()}_{time.monotonic_ns()}"
    try:
        probe.write_bytes(b"ok")
        return True
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            probe.unlink(missing_ok=True)


def select_local_ffmpeg_dir(workdir: Path | None = None) -> Path:
    """Choose the best writable local install directory (`<workdir>/bin`, else `%LOCALAPPDATA%`)."""
    preferred = (workdir or Path.cwd()).resolve() / "bin"
    if _is_dir_writable(preferred):
        return preferred

    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "Cutcut" / "bin"
    return Path.home() / ".cutcut" / "bin"


def _resolve_tool(
    configured: str,
    default_stem: str,
    extra_dirs: Sequence[Path],
) -> Path | None:
    raw = (configured or "").strip() or default_stem
    direct = Path(raw)
    if direct.is_file():
        return direct.resolve()

    on_path = shutil.which(raw)
    if on_path:
        return Path(on_path).resolve()

    if _is_bare_command(raw):
        target_names = [raw]
        exe_default = _exe_name(default_stem)
        if exe_default.lower() not in {n.lower() for n in target_names}:
            target_names.append(exe_default)
        if default_stem.lower() not in {n.lower() for n in target_names}:
            target_names.append(default_stem)
        for directory in extra_dirs:
            for name in target_names:
                candidate = directory / name
                if candidate.is_file():
                    return candidate.resolve()
    return None


def find_ffmpeg_toolchain(
    render_cfg: RenderConfig,
    *,
    workdir: Path | None = None,
    search_dirs: Sequence[Path] | None = None,
) -> tuple[Path | None, Path | None]:
    """Locate both `ffmpeg` and `ffprobe` from config, system PATH, or local Cutcut `bin/` dirs."""
    extra_dirs = (
        list(search_dirs) if search_dirs is not None else local_ffmpeg_search_dirs(workdir)
    )
    ffmpeg_exe = _resolve_tool(render_cfg.ffmpeg_path, "ffmpeg", extra_dirs)

    probe_dirs = list(extra_dirs)
    if ffmpeg_exe is not None and ffmpeg_exe.parent not in probe_dirs:
        probe_dirs.insert(0, ffmpeg_exe.parent)
    ffprobe_exe = _resolve_tool(render_cfg.ffprobe_path, "ffprobe", probe_dirs)
    return ffmpeg_exe, ffprobe_exe


def prepend_to_path(directory: Path) -> None:
    """Prepend `directory` to the current process `PATH` once (no system/registry changes)."""
    dir_str = str(directory.resolve())
    norm_target = os.path.normcase(os.path.normpath(dir_str))
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    for entry in parts:
        if os.path.normcase(os.path.normpath(entry)) == norm_target:
            return
    os.environ["PATH"] = f"{dir_str}{os.pathsep}{current}" if current else dir_str


def activate_local_ffmpeg(
    render_cfg: RenderConfig,
    *,
    workdir: Path | None = None,
    search_dirs: Sequence[Path] | None = None,
) -> tuple[Path | None, Path | None]:
    """Discover local portable FFmpeg/FFprobe and prepend their directory to process `PATH`."""
    ffmpeg_exe, ffprobe_exe = find_ffmpeg_toolchain(
        render_cfg,
        workdir=workdir,
        search_dirs=search_dirs,
    )
    if ffmpeg_exe is not None and shutil.which(render_cfg.ffmpeg_path) is None:
        prepend_to_path(ffmpeg_exe.parent)
    if ffprobe_exe is not None and shutil.which(render_cfg.ffprobe_path) is None:
        prepend_to_path(ffprobe_exe.parent)
    return ffmpeg_exe, ffprobe_exe


def _default_verify_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 15.0,
        "check": False,
    }
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if creationflags:
        kwargs["creationflags"] = creationflags
    return subprocess.run(cmd, **kwargs)


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise FFmpegDownloadCancelledError("已取消 FFmpeg 下载。")


def _emit_progress(
    on_progress: ProgressCallback | None,
    message: str,
    fraction: float | None,
) -> None:
    if on_progress is not None:
        on_progress(message, fraction)


def _download_archive(
    url: str,
    label: str,
    dest_path: Path,
    *,
    on_progress: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    opener: Callable[..., Any] | None = None,
) -> None:
    _check_cancelled(cancel_event)
    _emit_progress(on_progress, f"正在连接下载源（{label}）...", None)

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"Cutcut/{__version__}",
            "Accept": "*/*",
        },
    )
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=DOWNLOAD_TIMEOUT_SEC) as resp:
        total_raw = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
        total_bytes = int(total_raw) if total_raw and str(total_raw).isdigit() else 0
        downloaded = 0
        last_emit = 0.0

        with dest_path.open("wb") as out:
            while True:
                _check_cancelled(cancel_event)
                chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)

                now = time.monotonic()
                if now - last_emit >= _PROGRESS_THROTTLE_SEC or (
                    total_bytes > 0 and downloaded >= total_bytes
                ):
                    last_emit = now
                    dl_mb = downloaded / (1024 * 1024)
                    if total_bytes > 0:
                        total_mb = total_bytes / (1024 * 1024)
                        ratio = min(1.0, downloaded / total_bytes)
                        _emit_progress(
                            on_progress,
                            f"正在下载 FFmpeg：{dl_mb:.1f} / {total_mb:.1f} MB "
                            f"({ratio * 100:.0f}%)",
                            ratio * 0.88,
                        )
                    else:
                        _emit_progress(
                            on_progress,
                            f"正在下载 FFmpeg：已下载 {dl_mb:.1f} MB...",
                            None,
                        )

    if total_bytes > 0 and downloaded < total_bytes:
        raise RuntimeError(
            f"下载不完整（已接收 {downloaded} / {total_bytes} 字节），请检查网络连接。"
        )


def _extract_binaries_from_zip(
    archive_path: Path,
    stage_ffmpeg: Path,
    stage_ffprobe: Path,
    *,
    on_progress: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    min_binary_bytes: int = MIN_BINARY_BYTES,
) -> None:
    _check_cancelled(cancel_event)
    _emit_progress(on_progress, "正在解压 ffmpeg.exe 与 ffprobe.exe...", 0.90)

    targets = {
        "ffmpeg.exe": stage_ffmpeg,
        "ffprobe.exe": stage_ffprobe,
    }
    extracted: set[str] = set()

    with zipfile.ZipFile(archive_path, "r") as zf:
        members: dict[str, zipfile.ZipInfo] = {}
        for info in zf.infolist():
            if info.is_dir():
                continue
            leaf = PurePosixPath(info.filename.replace("\\", "/")).name.lower()
            if leaf in targets and leaf not in members:
                members[leaf] = info

        missing = [name for name in targets if name not in members]
        if missing:
            raise RuntimeError(f"下载的压缩包缺少必需文件：{', '.join(missing)}")

        for idx, (name, dest) in enumerate(targets.items()):
            _check_cancelled(cancel_event)
            _emit_progress(
                on_progress,
                f"正在解压 {name} ({idx + 1}/2)...",
                0.92 + idx * 0.03,
            )
            with zf.open(members[name], "r") as src, dest.open("wb") as out:
                while True:
                    _check_cancelled(cancel_event)
                    buf = src.read(DOWNLOAD_CHUNK_BYTES)
                    if not buf:
                        break
                    out.write(buf)

            size = dest.stat().st_size
            if size < min_binary_bytes:
                raise RuntimeError(f"解压后的 {name} 文件异常过小 ({size} 字节)。")
            with dest.open("rb") as fp:
                magic = fp.read(2)
            if magic != b"MZ":
                raise RuntimeError(f"解压后的 {name} 不是有效的 Windows 可执行文件。")
            extracted.add(name)

    if len(extracted) != len(targets):
        raise RuntimeError("未能完整提取 ffmpeg.exe 与 ffprobe.exe。")


def download_and_install_ffmpeg(
    target_dir: Path,
    *,
    urls: Sequence[tuple[str, str]] = FFMPEG_DOWNLOAD_URLS,
    on_progress: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    opener: Callable[..., Any] | None = None,
    verify_runner: VerifyRunnerFn | None = None,
    min_binary_bytes: int = MIN_BINARY_BYTES,
) -> tuple[Path, Path]:
    """Download official Windows FFmpeg zip and atomically install `ffmpeg.exe`/`ffprobe.exe`."""
    _check_cancelled(cancel_event)
    target_dir = target_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    pid = os.getpid()
    archive_path = target_dir / f".ffmpeg-download-{pid}.zip.part"
    stage_ffmpeg = target_dir / f"._ffmpeg_stage_{pid}.exe"
    stage_ffprobe = target_dir / f"._ffprobe_stage_{pid}.exe"
    final_ffmpeg = target_dir / "ffmpeg.exe"
    final_ffprobe = target_dir / "ffprobe.exe"

    runner = verify_runner or _default_verify_runner
    errors: list[str] = []

    try:
        for idx, (label, url) in enumerate(urls):
            _check_cancelled(cancel_event)
            for tmp in (archive_path, stage_ffmpeg, stage_ffprobe):
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)
            try:
                _download_archive(
                    url,
                    label,
                    archive_path,
                    on_progress=on_progress,
                    cancel_event=cancel_event,
                    opener=opener,
                )
                _extract_binaries_from_zip(
                    archive_path,
                    stage_ffmpeg,
                    stage_ffprobe,
                    on_progress=on_progress,
                    cancel_event=cancel_event,
                    min_binary_bytes=min_binary_bytes,
                )
                _check_cancelled(cancel_event)
                _emit_progress(on_progress, "正在验证 FFmpeg 可用性...", 0.98)

                staged_bins = (
                    ("ffmpeg.exe", stage_ffmpeg),
                    ("ffprobe.exe", stage_ffprobe),
                )
                for bin_name, staged in staged_bins:
                    proc = runner([str(staged), "-version"])
                    if proc.returncode != 0:
                        detail = (proc.stderr or proc.stdout or "").strip()[:160]
                        raise RuntimeError(
                            f"{bin_name} 启动自检失败 (exit={proc.returncode}): {detail}"
                        )

                _check_cancelled(cancel_event)
                os.replace(stage_ffmpeg, final_ffmpeg)
                os.replace(stage_ffprobe, final_ffprobe)
                _emit_progress(on_progress, "FFmpeg 安装完成，正在启动 Cutcut...", 1.0)
                return final_ffmpeg, final_ffprobe
            except FFmpegDownloadCancelledError:
                raise
            except (
                OSError,
                urllib.error.URLError,
                TimeoutError,
                zipfile.BadZipFile,
                RuntimeError,
            ) as exc:
                errors.append(f"{label}: {exc}")
                if idx + 1 < len(urls):
                    _emit_progress(on_progress, f"{label} 失败，正在切换备用下载源...", None)
                    continue

        summary = "\n".join(errors) if errors else "未知网络错误"
        raise RuntimeError(summary)
    finally:
        for tmp in (archive_path, stage_ffmpeg, stage_ffprobe):
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)


def _confirm_ffmpeg_download(target_dir: Path) -> bool:
    """Show a native Windows OK/Cancel prompt asking consent to download FFmpeg locally."""
    if sys.platform != "win32":
        return False
    mb_okcancel = 0x00000001
    mb_iconinformation = 0x00000040
    mb_setforeground = 0x00010000
    idok = 1

    message = (
        "未在当前电脑检测到 FFmpeg（录屏编码与视频压制必需组件）。\n\n"
        "点击「确定」即同意自动下载并安装到 Cutcut 本地目录\n"
        "（免管理员权限，不修改系统环境变量，删除 Cutcut 目录即可一并卸载）：\n"
        f"  • 安装位置：{target_dir}\n"
        "  • 下载体积：约 100 MB（解压后自动清理压缩包）\n"
        "  • 磁盘占用：约 200~280 MB（仅保留 ffmpeg.exe 与 ffprobe.exe）\n\n"
        "点击「取消」将直接关闭 Cutcut。"
    )
    result = ctypes.windll.user32.MessageBoxW(
        None,
        message,
        "Cutcut — 缺少必需组件 FFmpeg",
        mb_okcancel | mb_iconinformation | mb_setforeground,
    )
    return int(result) == idok


def _confirm_ffmpeg_retry(error_message: str) -> bool:
    """Show a native Windows Retry/Cancel dialog when FFmpeg download fails."""
    if sys.platform != "win32":
        return False
    mb_retrycancel = 0x00000005
    mb_iconerror = 0x00000010
    mb_setforeground = 0x00010000
    idretry = 4

    clipped = error_message.strip()
    if len(clipped) > 360:
        clipped = clipped[:357] + "..."
    message = (
        f"自动下载或安装 FFmpeg 失败：\n{clipped}\n\n"
        "请检查网络连接或代理设置后点击「重试」；\n"
        "也可以手动安装 FFmpeg（如执行 winget install Gyan.FFmpeg）后重新打开 Cutcut。\n\n"
        "点击「取消」将关闭 Cutcut。"
    )
    result = ctypes.windll.user32.MessageBoxW(
        None,
        message,
        "Cutcut — FFmpeg 安装失败",
        mb_retrycancel | mb_iconerror | mb_setforeground,
    )
    return int(result) == idretry


def _run_with_win32_progress_dialog(
    target_dir: Path,
    work_fn: Callable[[ProgressCallback, threading.Event], tuple[Path, Path]],
    *,
    icon_path: Path | None = None,
) -> tuple[Path, Path]:
    """Run FFmpeg download/extraction in a background thread with a native Win32 progress window.

    Uses pure Win32 (`user32` + `comctl32` + `gdi32`) instead of WinForms so it never conflicts
    with `pywebview`'s later `Application.SetCompatibleTextRenderingDefault(False)` call.
    """
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    comctl32 = ctypes.WinDLL("comctl32", use_last_error=True)

    lresult_t = ctypes.c_ssize_t
    wparam_t = ctypes.c_size_t
    lparam_t = ctypes.c_ssize_t
    wndproc_t = ctypes.WINFUNCTYPE(lresult_t, wintypes.HWND, wintypes.UINT, wparam_t, lparam_t)

    class _INITCOMMONCONTROLSEX(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("dwICC", wintypes.DWORD)]

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", wndproc_t),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HCURSOR),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    # Explicit 64-bit safe prototypes
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
    comctl32.InitCommonControlsEx.argtypes = [ctypes.POINTER(_INITCOMMONCONTROLSEX)]
    comctl32.InitCommonControlsEx.restype = wintypes.BOOL
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wparam_t, lparam_t]
    user32.DefWindowProcW.restype = lresult_t
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wparam_t, lparam_t]
    user32.SendMessageW.restype = lresult_t
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wparam_t, lparam_t]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.SetWindowTextW.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.UpdateWindow.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.EnableWindow.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = lresult_t
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetSysColorBrush.argtypes = [ctypes.c_int]
    user32.GetSysColorBrush.restype = wintypes.HBRUSH
    user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    user32.LoadCursorW.restype = wintypes.HCURSOR
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    user32.SetWindowLongW.restype = ctypes.c_long
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL
    gdi32.CreateFontW.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = wintypes.HFONT
    gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.SetBkMode.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

    icc = _INITCOMMONCONTROLSEX(ctypes.sizeof(_INITCOMMONCONTROLSEX), 0x00000020 | 0x00004000)
    comctl32.InitCommonControlsEx(ctypes.byref(icc))

    wm_destroy = 0x0002
    wm_close = 0x0010
    wm_setfont = 0x0030
    wm_seticon = 0x0080
    wm_command = 0x0111
    wm_timer = 0x0113
    wm_ctlcolorstatic = 0x0138
    wm_app_progress = 0x8001
    wm_app_done = 0x8002

    ws_overlapped = 0x00000000
    ws_caption = 0x00C00000
    ws_sysmenu = 0x00080000
    ws_clipchildren = 0x02000000
    ws_child = 0x40000000
    ws_visible = 0x10000000
    ws_tabstop = 0x00010000
    ss_noprefix = 0x00000080
    ss_pathellipsis = 0x00008000
    ss_endellipsis = 0x00004000
    bs_pushbutton = 0x00000000
    pbs_smooth = 0x01
    pbs_marquee = 0x08
    pbm_setpos = 0x0402
    pbm_setrange32 = 0x0406
    pbm_setmarquee = 0x040A
    gwl_style = -16
    color_btnface = 15
    cancel_btn_id = 2
    cancel_timer_id = 1

    dpi = 96
    get_dpi = getattr(user32, "GetDpiForSystem", None)
    if get_dpi is not None:
        get_dpi.argtypes = []
        get_dpi.restype = wintypes.UINT
        with contextlib.suppress(Exception):
            dpi = int(get_dpi()) or 96
    scale = dpi / 96.0

    def _px(val: int) -> int:
        return max(1, round(val * scale))

    hinstance = kernel32.GetModuleHandleW(None)
    hbr_bg = user32.GetSysColorBrush(color_btnface)
    hicon_big = None
    hicon_small = None
    if icon_path is not None and icon_path.is_file():
        ico_str = str(icon_path.resolve())
        big_w = user32.GetSystemMetrics(11) or 32
        big_h = user32.GetSystemMetrics(12) or 32
        sm_w = user32.GetSystemMetrics(49) or 16
        sm_h = user32.GetSystemMetrics(50) or 16
        hicon_big = user32.LoadImageW(None, ico_str, 1, big_w, big_h, 0x0010)
        hicon_small = user32.LoadImageW(None, ico_str, 1, sm_w, sm_h, 0x0010)

    cancel_event = threading.Event()
    state_lock = threading.Lock()
    state: dict[str, Any] = {
        "status": "正在准备下载 FFmpeg...",
        "fraction": None,
        "marquee": True,
        "result": None,
        "error": None,
        "closing": False,
    }
    hwnd_refs: dict[str, Any] = {"main": None, "status": None, "pb": None, "cancel": None}

    def _begin_cancel(hwnd: Any) -> None:
        cancel_event.set()
        if state["closing"]:
            return
        state["closing"] = True
        if hwnd_refs["cancel"]:
            user32.EnableWindow(hwnd_refs["cancel"], False)
        if hwnd_refs["status"]:
            user32.SetWindowTextW(hwnd_refs["status"], "正在取消并清理临时文件...")
        # Force-close the window after 1.5s if a blocking connect cannot unwind immediately.
        user32.SetTimer(hwnd, cancel_timer_id, 1500, None)

    def _wnd_proc(hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
        if msg == wm_ctlcolorstatic:
            gdi32.SetBkMode(ctypes.c_void_p(wparam), 1)
            return ctypes.c_ssize_t(hbr_bg).value if hbr_bg else 0
        if msg == wm_command and (wparam & 0xFFFF) == cancel_btn_id:
            _begin_cancel(hwnd)
            return 0
        if msg == wm_close:
            _begin_cancel(hwnd)
            return 0
        if msg == wm_timer and wparam == cancel_timer_id:
            user32.KillTimer(hwnd, cancel_timer_id)
            user32.DestroyWindow(hwnd)
            return 0
        if msg == wm_app_progress:
            with state_lock:
                status_text = state["status"]
                fraction = state["fraction"]
            if hwnd_refs["status"] and not state["closing"]:
                user32.SetWindowTextW(hwnd_refs["status"], status_text)
            pb = hwnd_refs["pb"]
            if pb:
                if fraction is None:
                    if not state["marquee"]:
                        style = user32.GetWindowLongW(pb, gwl_style)
                        user32.SetWindowLongW(pb, gwl_style, style | pbs_marquee)
                        user32.SendMessageW(pb, pbm_setmarquee, 1, 30)
                        state["marquee"] = True
                else:
                    if state["marquee"]:
                        user32.SendMessageW(pb, pbm_setmarquee, 0, 0)
                        style = user32.GetWindowLongW(pb, gwl_style)
                        user32.SetWindowLongW(pb, gwl_style, style & ~pbs_marquee)
                        state["marquee"] = False
                    pos = max(0, min(1000, round(fraction * 1000)))
                    user32.SendMessageW(pb, pbm_setpos, pos, 0)
            return 0
        if msg == wm_app_done:
            user32.KillTimer(hwnd, cancel_timer_id)
            user32.DestroyWindow(hwnd)
            return 0
        if msg == wm_destroy:
            user32.PostQuitMessage(0)
            return 0
        return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    wnd_proc_cb = wndproc_t(_wnd_proc)
    class_name = f"CutcutFFmpegSetup_{os.getpid()}_{time.monotonic_ns()}"
    wc = _WNDCLASSEXW(
        cbSize=ctypes.sizeof(_WNDCLASSEXW),
        style=0,
        lpfnWndProc=wnd_proc_cb,
        cbClsExtra=0,
        cbWndExtra=0,
        hInstance=hinstance,
        hIcon=hicon_big,
        hCursor=user32.LoadCursorW(None, ctypes.c_void_p(32512)),  # IDC_ARROW
        hbrBackground=hbr_bg,
        lpszMenuName=None,
        lpszClassName=class_name,
        hIconSm=hicon_small,
    )
    if not user32.RegisterClassExW(ctypes.byref(wc)):
        raise RuntimeError(f"无法注册安装进度窗口类 (err={ctypes.get_last_error()})")

    hfont_main = None
    hfont_sub = None
    main_hwnd = None

    try:
        win_w = _px(480)
        win_h = _px(188)
        screen_w = user32.GetSystemMetrics(0) or 1920
        screen_h = user32.GetSystemMetrics(1) or 1080
        pos_x = max(0, (screen_w - win_w) // 2)
        pos_y = max(0, (screen_h - win_h) // 2)

        main_hwnd = user32.CreateWindowExW(
            0,
            class_name,
            "Cutcut — 正在安装 FFmpeg",
            ws_overlapped | ws_caption | ws_sysmenu | ws_clipchildren,
            pos_x,
            pos_y,
            win_w,
            win_h,
            None,
            None,
            hinstance,
            None,
        )
        if not main_hwnd:
            raise RuntimeError(f"无法创建 FFmpeg 安装进度窗口 (err={ctypes.get_last_error()})")
        hwnd_refs["main"] = main_hwnd

        if hicon_big:
            user32.SendMessageW(main_hwnd, wm_seticon, 1, hicon_big)
        if hicon_small:
            user32.SendMessageW(main_hwnd, wm_seticon, 0, hicon_small)

        hfont_main = gdi32.CreateFontW(
            -_px(14), 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI"
        )
        hfont_sub = gdi32.CreateFontW(
            -_px(12), 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI"
        )

        pad = _px(20)
        content_w = win_w - _px(54)

        status_hwnd = user32.CreateWindowExW(
            0,
            "STATIC",
            state["status"],
            ws_child | ws_visible | ss_noprefix | ss_endellipsis,
            pad,
            _px(18),
            content_w,
            _px(22),
            main_hwnd,
            None,
            hinstance,
            None,
        )
        path_hwnd = user32.CreateWindowExW(
            0,
            "STATIC",
            f"安装目录：{target_dir}",
            ws_child | ws_visible | ss_noprefix | ss_pathellipsis,
            pad,
            _px(44),
            content_w,
            _px(20),
            main_hwnd,
            None,
            hinstance,
            None,
        )
        pb_hwnd = user32.CreateWindowExW(
            0,
            "msctls_progress32",
            None,
            ws_child | ws_visible | pbs_smooth | pbs_marquee,
            pad,
            _px(76),
            content_w,
            _px(20),
            main_hwnd,
            None,
            hinstance,
            None,
        )
        btn_w = _px(88)
        btn_h = _px(28)
        cancel_hwnd = user32.CreateWindowExW(
            0,
            "BUTTON",
            "取消",
            ws_child | ws_visible | ws_tabstop | bs_pushbutton,
            pad + content_w - btn_w,
            _px(110),
            btn_w,
            btn_h,
            main_hwnd,
            ctypes.c_void_p(cancel_btn_id),
            hinstance,
            None,
        )

        hwnd_refs["status"] = status_hwnd
        hwnd_refs["pb"] = pb_hwnd
        hwnd_refs["cancel"] = cancel_hwnd

        if hfont_main:
            user32.SendMessageW(status_hwnd, wm_setfont, hfont_main, 1)
            user32.SendMessageW(cancel_hwnd, wm_setfont, hfont_main, 1)
        if hfont_sub:
            user32.SendMessageW(path_hwnd, wm_setfont, hfont_sub, 1)
        user32.SendMessageW(pb_hwnd, pbm_setrange32, 0, 1000)
        user32.SendMessageW(pb_hwnd, pbm_setmarquee, 1, 30)

        def _on_progress(message: str, fraction: float | None) -> None:
            with state_lock:
                state["status"] = message
                state["fraction"] = fraction
            if hwnd_refs["main"]:
                user32.PostMessageW(hwnd_refs["main"], wm_app_progress, 0, 0)

        def _worker() -> None:
            try:
                res = work_fn(_on_progress, cancel_event)
                with state_lock:
                    state["result"] = res
            except BaseException as exc:
                with state_lock:
                    state["error"] = exc
            finally:
                if hwnd_refs["main"]:
                    user32.PostMessageW(hwnd_refs["main"], wm_app_done, 0, 0)

        user32.ShowWindow(main_hwnd, 5)  # SW_SHOW
        user32.UpdateWindow(main_hwnd)

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        worker.join(timeout=0.5)
    finally:
        hwnd_refs["main"] = None
        if hfont_main:
            gdi32.DeleteObject(hfont_main)
        if hfont_sub:
            gdi32.DeleteObject(hfont_sub)
        if hicon_big:
            user32.DestroyIcon(hicon_big)
        if hicon_small:
            user32.DestroyIcon(hicon_small)
        user32.UnregisterClassW(class_name, hinstance)

    with state_lock:
        err = state["error"]
        result = state["result"]

    if cancel_event.is_set():
        raise FFmpegDownloadCancelledError("已取消 FFmpeg 下载。")
    if err is not None:
        raise err
    if result is None:
        raise RuntimeError("FFmpeg 安装未返回有效路径。")
    return result


def ensure_desktop_ffmpeg(
    config: CutcutConfig,
    *,
    workdir: Path,
    icon_path: Path | None = None,
    prompt_confirm: Callable[[Path], bool] | None = None,
    prompt_retry: Callable[[str], bool] | None = None,
    installer: Callable[..., tuple[Path, Path]] | None = None,
    use_gui: bool | None = None,
) -> bool:
    """Ensure FFmpeg & FFprobe are ready before launching Cutcut Studio desktop window.

    Returns `True` when FFmpeg is ready to use, or `False` if the user declined/cancelled
    and Cutcut should exit immediately.
    """
    ffmpeg_exe, ffprobe_exe = activate_local_ffmpeg(config.render, workdir=workdir)
    if ffmpeg_exe is not None and ffprobe_exe is not None:
        return True

    target_dir = select_local_ffmpeg_dir(workdir)
    confirm_fn = prompt_confirm or _confirm_ffmpeg_download
    if not confirm_fn(target_dir):
        return False

    retry_fn = prompt_retry or _confirm_ffmpeg_retry
    install_fn = installer or download_and_install_ffmpeg
    show_gui = (sys.platform == "win32") if use_gui is None else use_gui

    while True:
        try:
            if show_gui:
                installed_ff, installed_probe = _run_with_win32_progress_dialog(
                    target_dir,
                    lambda cb, ev: install_fn(target_dir, on_progress=cb, cancel_event=ev),
                    icon_path=icon_path,
                )
            else:
                installed_ff, installed_probe = install_fn(target_dir)
        except FFmpegDownloadCancelledError:
            return False
        except Exception as exc:
            if not retry_fn(str(exc)):
                return False
            continue

        prepend_to_path(installed_ff.parent)
        if shutil.which(config.render.ffmpeg_path) is None:
            config.render.ffmpeg_path = str(installed_ff)
        if shutil.which(config.render.ffprobe_path) is None:
            config.render.ffprobe_path = str(installed_probe)
        return True
