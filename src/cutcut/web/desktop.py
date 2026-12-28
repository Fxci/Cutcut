"""Native desktop window launcher for Cutcut Studio powered by pywebview (Edge WebView2)."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import multiprocessing
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path
from typing import Any

from cutcut.composer.ffmpeg_bootstrap import ensure_desktop_ffmpeg
from cutcut.config import EXAMPLE_TOML, CutcutConfig
from cutcut.web.app import STATIC_DIR, create_app

APP_USER_MODEL_ID = "Cutcut.Studio.Desktop"
WINDOW_TITLE = "Cutcut — CS2 智能高光卡点控台"
_LOADED_HICONS: list[int] = []


def resolve_icon_path() -> Path | None:
    """Locate the bundled Windows `.ico` icon for taskbar, title bar, and `.exe`."""
    candidates = [STATIC_DIR / "icon.ico"]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "cutcut" / "web" / "static" / "icon.ico")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def ensure_runtime_config(workdir: Path, *, frozen: bool | None = None) -> Path | None:
    """Auto-initialize `cutcut.toml` on first double-click launch of a standalone `.exe`."""
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    cfg_path = workdir / "cutcut.toml"
    if cfg_path.exists():
        return cfg_path
    if not is_frozen:
        return None
    workdir.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(EXAMPLE_TOML, encoding="utf-8")
    for folder in ("demo", "bgm", "video", "work", "output"):
        (workdir / folder).mkdir(exist_ok=True)
    return cfg_path


def _set_windows_app_id(app_id: str = APP_USER_MODEL_ID) -> None:
    """Assign an explicit AppUserModelID so Windows shows Cutcut's own taskbar icon."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)


def _apply_windows_window_icon(
    window: Any,
    icon_path: Path,
    title: str = WINDOW_TITLE,
) -> bool:
    """Apply `icon.ico` to both the Windows taskbar (BIG) and title bar (SMALL) icons."""
    if sys.platform != "win32" or not icon_path.is_file():
        return False

    applied = False
    ico_str = str(icon_path.resolve())
    user32 = ctypes.windll.user32

    # 1. Try WinForms native Form.Icon first (EdgeWebView2 / pythonnet backend on Windows)
    hwnd = 0
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        native = getattr(window, "native", None)
        if native is not None:
            with contextlib.suppress(Exception):
                import System.Drawing  # type: ignore[import-not-found]

                native.Icon = System.Drawing.Icon(ico_str)
                applied = True
            with contextlib.suppress(Exception):
                hwnd = int(native.Handle.ToInt64())
        if not hwnd:
            with contextlib.suppress(Exception):
                hwnd = int(user32.FindWindowW(None, title))
        if hwnd:
            break
        time.sleep(0.05)

    if not hwnd:
        return applied

    # 2. Also send Win32 WM_SETICON + SetClassLongPtrW so taskbar & Alt+Tab stay crisp at all DPIs
    image_icon = 1
    lr_loadfromfile = 0x0010
    lr_defaultsize = 0x0040
    wm_seticon = 0x0080
    icon_small = 0
    icon_big = 1
    gclp_hicon = -14
    gclp_hiconsm = -34
    sm_cxicon = 11
    sm_cyicon = 12
    sm_cxsmicon = 49
    sm_cysmicon = 50

    with contextlib.suppress(Exception):
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.LoadImageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        big_w = int(user32.GetSystemMetrics(sm_cxicon)) or 32
        big_h = int(user32.GetSystemMetrics(sm_cyicon)) or 32
        sm_w = int(user32.GetSystemMetrics(sm_cxsmicon)) or 16
        sm_h = int(user32.GetSystemMetrics(sm_cysmicon)) or 16

        hicon_big = int(
            user32.LoadImageW(None, ico_str, image_icon, big_w, big_h, lr_loadfromfile) or 0
        )
        hicon_small = int(
            user32.LoadImageW(None, ico_str, image_icon, sm_w, sm_h, lr_loadfromfile) or 0
        )
        if not hicon_big:
            hicon_big = int(
                user32.LoadImageW(
                    None, ico_str, image_icon, 0, 0, lr_loadfromfile | lr_defaultsize
                )
                or 0
            )
        set_class_long = getattr(user32, "SetClassLongPtrW", user32.SetClassLongW)
        if hicon_big:
            _LOADED_HICONS.append(hicon_big)
            user32.SendMessageW(hwnd, wm_seticon, icon_big, hicon_big)
            with contextlib.suppress(Exception):
                set_class_long(hwnd, gclp_hicon, hicon_big)
            applied = True
        if hicon_small:
            _LOADED_HICONS.append(hicon_small)
            user32.SendMessageW(hwnd, wm_seticon, icon_small, hicon_small)
            with contextlib.suppress(Exception):
                set_class_long(hwnd, gclp_hiconsm, hicon_small)
            applied = True

    return applied


def _show_windows_error_dialog(title: str, message: str) -> None:
    """Display a native Windows error dialog when a `--windowed` `.exe` fails to launch."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        ctypes.windll.user32.MessageBoxW(None, message, title, 0x00000010)


def resolve_runtime_workdir(
    *,
    cwd: Path | None = None,
    executable: Path | None = None,
    frozen: bool | None = None,
) -> Path:
    """Resolve the project workspace directory when launched from a frozen `.exe`.

    If `cutcut.toml` is already in `cwd`, keep `cwd`. Otherwise, when running as a
    PyInstaller bundle (e.g. `dist/Cutcut/Cutcut.exe` or `dist/Cutcut.exe`), walk up
    to 2 parent directories from the executable to locate the repo's `cutcut.toml`.
    """
    base_cwd = (cwd or Path.cwd()).resolve()
    if (base_cwd / "cutcut.toml").exists():
        return base_cwd

    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    if not is_frozen:
        return base_cwd

    exe_dir = (executable or Path(sys.executable)).resolve().parent
    candidates = [exe_dir, exe_dir.parent, exe_dir.parent.parent]
    for candidate in candidates:
        if (candidate / "cutcut.toml").exists():
            return candidate
    return exe_dir


def pick_free_port(host: str = "127.0.0.1", preferred: int = 0) -> int:
    """Return `preferred` if bindable, otherwise allocate an ephemeral local TCP port."""
    if preferred > 0:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, preferred))
                return preferred
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def wait_for_server(url: str, *, timeout_sec: float = 10.0) -> bool:
    """Wait until the local FastAPI `/api/bootstrap` endpoint answers HTTP 200.

    Uses an empty ProxyHandler so Windows system proxies never intercept `127.0.0.1`.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    probe_url = f"{url.rstrip('/')}/api/bootstrap"
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            with opener.open(probe_url, timeout=0.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.08)
    return False


def launch_desktop_app(
    config: CutcutConfig,
    *,
    initial_demo: str | None = None,
    initial_player: str | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    width: int = 1440,
    height: int = 920,
    debug: bool = False,
    webview_module: Any | None = None,
) -> None:
    """Start local FastAPI in-process and open Cutcut Studio in a native desktop window."""
    if webview_module is None:
        try:
            import webview as webview_module
        except ImportError as exc:
            raise RuntimeError(
                "未安装桌面窗口依赖 `pywebview`。请先在项目目录执行：\n"
                "  uv sync --extra desktop\n"
                "然后再运行 `uv run cutcut app`。"
            ) from exc

    import uvicorn

    bound_port = pick_free_port(host, port)
    url = f"http://{host}:{bound_port}"
    web_app = create_app(
        config,
        initial_demo=initial_demo,
        initial_player=initial_player,
    )

    # `log_config=None` prevents Uvicorn from crashing under PyInstaller `--windowed`
    # where `sys.stdout` / `sys.stderr` may be `None`.
    uv_config = uvicorn.Config(
        web_app,
        host=host,
        port=bound_port,
        log_level="warning",
        log_config=None,
    )
    server = uvicorn.Server(uv_config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    try:
        if not wait_for_server(url, timeout_sec=10.0):
            raise RuntimeError(f"本地 Cutcut 服务未能在预期时间内就绪 ({url})。")

        _set_windows_app_id()
        window = webview_module.create_window(
            title=WINDOW_TITLE,
            url=url,
            width=width,
            height=height,
            min_size=(1024, 680),
            resizable=True,
            text_select=True,
        )
        gui = "edgechromium" if sys.platform == "win32" else None
        icon_path = resolve_icon_path()
        start_kwargs: dict[str, Any] = {"gui": gui, "debug": debug}
        if sys.platform == "win32" and icon_path is not None:
            start_kwargs["func"] = _apply_windows_window_icon
            start_kwargs["args"] = (window, icon_path, WINDOW_TITLE)
        webview_module.start(**start_kwargs)
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)


def main(argv: list[str] | None = None) -> None:
    """Standalone entry point used by the PyInstaller `.exe` desktop bundle."""
    multiprocessing.freeze_support()

    parser = argparse.ArgumentParser(description="Cutcut Desktop Studio")
    parser.add_argument("demo", nargs="?", default=None, help="可选：启动时载入的 .dem 文件")
    parser.add_argument("-p", "--player", default=None, help="可选：默认目标玩家")
    parser.add_argument("-c", "--config", default=None, help="可选：cutcut.toml 路径")
    parser.add_argument("--port", type=int, default=0, help="本地端口（0 表示自动选择空闲端口）")
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=920)
    parser.add_argument("--debug", action="store_true", help="开启 WebView 开发者工具")
    args = parser.parse_args(argv)

    workdir = resolve_runtime_workdir()
    os.chdir(workdir)
    is_frozen = bool(getattr(sys, "frozen", False))

    try:
        if not args.config:
            ensure_runtime_config(workdir, frozen=is_frozen)
        cfg = CutcutConfig.load(args.config) if args.config else CutcutConfig.load()
        _set_windows_app_id()
        if sys.platform == "win32":
            if not ensure_desktop_ffmpeg(
                cfg,
                workdir=workdir,
                icon_path=resolve_icon_path(),
            ):
                raise SystemExit(0)
        initial_demo = str(Path(args.demo).resolve()) if args.demo else None
        launch_desktop_app(
            cfg,
            initial_demo=initial_demo,
            initial_player=args.player,
            port=args.port,
            width=args.width,
            height=args.height,
            debug=args.debug,
        )
    except Exception as exc:
        if is_frozen:
            log_path = workdir / "cutcut_desktop_error.log"
            with contextlib.suppress(OSError):
                log_path.write_text(traceback.format_exc(), encoding="utf-8")
            _show_windows_error_dialog(
                "Cutcut Studio 启动失败",
                f"{exc}\n\n详细日志已写入：{log_path}",
            )
            raise SystemExit(1) from exc
        raise


if __name__ == "__main__":
    main()
