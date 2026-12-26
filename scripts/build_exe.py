"""Build a standalone Windows desktop `.exe` for Cutcut Studio using PyInstaller.

Usage (on Windows PC with `build` extra installed):
    uv sync --extra build
    uv run --extra build python scripts/build_exe.py            # dist/Cutcut/Cutcut.exe (fast)
    uv run --extra build python scripts/build_exe.py --onefile  # dist/Cutcut.exe (single file)
"""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
ENTRY_SCRIPT = ROOT_DIR / "src" / "cutcut" / "web" / "desktop.py"
STATIC_DIR = ROOT_DIR / "src" / "cutcut" / "web" / "static"
CAPTURE_BIN_CANDIDATES = (
    ROOT_DIR / "src" / "cutcut" / "recorder" / "bin" / "cutcut-capture.exe",
    ROOT_DIR
    / "native"
    / "cutcut-capture"
    / "target"
    / "x86_64-pc-windows-gnu"
    / "release"
    / "cutcut-capture.exe",
    ROOT_DIR / "native" / "cutcut-capture" / "target" / "release" / "cutcut-capture.exe",
)


def find_capture_binary() -> Path | None:
    """Locate the prebuilt native WGC+WASAPI capture helper binary if present."""
    for candidate in CAPTURE_BIN_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def build_pyinstaller_command(
    *,
    onefile: bool = False,
    console: bool = False,
    name: str = "Cutcut",
    dist_dir: Path | None = None,
    work_dir: Path | None = None,
    python_exe: str | None = None,
) -> list[str]:
    """Construct the canonical PyInstaller CLI command for bundling Cutcut Studio."""
    sep = ";" if sys.platform == "win32" else ":"
    py = python_exe or sys.executable
    dist_path = dist_dir or (ROOT_DIR / "dist")
    build_path = work_dir or (ROOT_DIR / "build" / "pyinstaller")

    cmd = [
        py,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name",
        name,
        "--onefile" if onefile else "--onedir",
        "--console" if console else "--windowed",
        "--distpath",
        str(dist_path),
        "--workpath",
        str(build_path),
        "--specpath",
        str(build_path),
        "--paths",
        str(ROOT_DIR / "src"),
        "--add-data",
        f"{STATIC_DIR}{sep}cutcut/web/static",
        "--collect-all",
        "webview",
        "--collect-all",
        "demoparser2",
        "--hidden-import",
        "uvicorn.logging",
        "--hidden-import",
        "uvicorn.loops.auto",
        "--hidden-import",
        "uvicorn.protocols.http.auto",
        "--hidden-import",
        "uvicorn.protocols.websockets.auto",
        "--hidden-import",
        "uvicorn.lifespan.on",
        "--hidden-import",
        "uvicorn.lifespan.off",
    ]

    if sys.platform == "win32":
        cmd.extend(
            [
                "--collect-all",
                "pythonnet",
                "--collect-all",
                "clr_loader",
            ]
        )

    capture_bin = find_capture_binary()
    if capture_bin is not None:
        cmd.extend(["--add-binary", f"{capture_bin}{sep}."])

    cmd.append(str(ENTRY_SCRIPT))
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Cutcut Studio Windows .exe via PyInstaller")
    parser.add_argument(
        "--onefile",
        action="store_true",
        help="打包为单个 dist/Cutcut.exe（默认 --onedir，启动更快且更稳）",
    )
    parser.add_argument(
        "--console",
        action="store_true",
        help="保留黑色控制台窗口以便排查日志（默认隐藏控制台）",
    )
    parser.add_argument("--name", default="Cutcut", help="输出应用名称（默认 Cutcut）")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅打印 PyInstaller 命令，不执行实际打包",
    )
    args = parser.parse_args(argv)

    cmd = build_pyinstaller_command(
        onefile=args.onefile,
        console=args.console,
        name=args.name,
    )
    if args.dry_run:
        print(" ".join(f'"{c}"' if " " in c else c for c in cmd))
        return 0

    missing = [pkg for pkg in ("webview", "PyInstaller") if importlib.util.find_spec(pkg) is None]
    if missing:
        print(
            f"缺少打包依赖: {', '.join(missing)}\n"
            "请先执行:\n"
            "  uv sync --extra build\n"
            "然后再运行:\n"
            "  uv run --extra build python scripts/build_exe.py",
            file=sys.stderr,
        )
        return 1

    print(f"开始打包 {args.name} ({'onefile' if args.onefile else 'onedir'})...")
    result = subprocess.run(cmd, cwd=str(ROOT_DIR), check=False)
    if result.returncode != 0:
        return result.returncode

    artifact = (
        ROOT_DIR / "dist" / f"{args.name}.exe"
        if args.onefile
        else ROOT_DIR / "dist" / args.name / f"{args.name}.exe"
    )
    print(f"\n打包完成！可执行文件位于: {artifact}")
    print("直接双击即可启动，会自动识别项目根目录的 cutcut.toml、output/、bgm/ 与 styles/。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
