"""Native desktop window launcher for Cutcut Studio powered by pywebview (Edge WebView2)."""

from __future__ import annotations

import argparse
import multiprocessing
import os
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from cutcut.config import CutcutConfig
from cutcut.web.app import create_app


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

        webview_module.create_window(
            title="Cutcut — CS2 智能高光卡点控台",
            url=url,
            width=width,
            height=height,
            min_size=(1024, 680),
            resizable=True,
            text_select=True,
        )
        gui = "edgechromium" if sys.platform == "win32" else None
        webview_module.start(gui=gui, debug=debug)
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

    cfg = CutcutConfig.load(args.config) if args.config else CutcutConfig.load()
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


if __name__ == "__main__":
    main()
