"""Build a standalone Windows desktop `.exe` for Cutcut Studio using PyInstaller.

Usage (on Windows PC with `build` extra installed):
    uv sync --extra build
    uv run --extra build python scripts/build_exe.py            # dist/Cutcut/Cutcut.exe (fast)
    uv run --extra build python scripts/build_exe.py --onefile  # dist/Cutcut.exe (single file)
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
ENTRY_SCRIPT = ROOT_DIR / "src" / "cutcut" / "web" / "desktop.py"
STATIC_DIR = ROOT_DIR / "src" / "cutcut" / "web" / "static"
ICON_FILE = STATIC_DIR / "icon.ico"
STYLES_DIR = ROOT_DIR / "styles"
LICENSE_FILE = ROOT_DIR / "LICENSE"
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


def sync_bundle_sidecars(bundle_dir: Path, *, styles_src: Path | None = None) -> list[Path]:
    """Copy preset `styles/*.json` and `LICENSE` into a `--onedir` bundle without clobbering."""
    copied: list[Path] = []
    if LICENSE_FILE.is_file():
        dest_license = bundle_dir / "LICENSE"
        if not dest_license.exists():
            dest_license.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(LICENSE_FILE, dest_license)
            copied.append(dest_license)

    src_dir = styles_src or STYLES_DIR
    if not src_dir.is_dir():
        return copied
    dest_styles = bundle_dir / "styles"
    dest_styles.mkdir(parents=True, exist_ok=True)
    for style_file in sorted(src_dir.glob("*.json")):
        target = dest_styles / style_file.name
        if not target.exists():
            shutil.copy2(style_file, target)
            copied.append(target)
    return copied


def pack_release_zip(
    bundle_dir: Path,
    *,
    version: str,
    name: str = "Cutcut",
    output_dir: Path | None = None,
) -> Path:
    """Package `dist/Cutcut/` (`Cutcut.exe`, `_internal/`, `styles/`) into a Release zip."""
    bundle_dir = bundle_dir.resolve()
    exe_file = bundle_dir / f"{name}.exe"
    if not exe_file.is_file():
        raise FileNotFoundError(f"未找到可执行文件：{exe_file}")

    dest_dir = (output_dir or bundle_dir.parent).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    ver_tag = version if version.startswith("v") else f"v{version}"
    zip_path = dest_dir / f"{name}-{ver_tag}-win64.zip"

    include_entries = [
        exe_file,
        bundle_dir / "LICENSE",
        bundle_dir / "_internal",
        bundle_dir / "styles",
    ]
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for entry in include_entries:
            if entry.is_file():
                arcname = f"{name}/{entry.name}"
                zf.write(entry, arcname=arcname)
            elif entry.is_dir():
                for child in sorted(entry.rglob("*")):
                    if child.is_file():
                        rel = child.relative_to(bundle_dir).as_posix()
                        zf.write(child, arcname=f"{name}/{rel}")
    return zip_path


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
        if ICON_FILE.is_file():
            cmd.extend(["--icon", str(ICON_FILE)])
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
        "--zip",
        action="store_true",
        help="打包完成后将整个 dist/Cutcut/ 压缩为 dist/Cutcut-vX.Y.Z-win64.zip 便于上传 Release",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅打印 PyInstaller 命令，不执行实际打包",
    )
    args = parser.parse_args(argv)

    if args.onefile and args.zip:
        print("`--zip` 仅适用于默认 `--onedir` 分发目录模式。", file=sys.stderr)
        return 2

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
    if not args.onefile:
        sync_bundle_sidecars(artifact.parent)

    print(f"\n打包完成！可执行文件位于: {artifact}")
    if args.zip and not args.onefile:
        sys.path.insert(0, str(ROOT_DIR / "src"))
        from cutcut import __version__

        zip_file = pack_release_zip(artifact.parent, version=__version__, name=args.name)
        print(f"Release 压缩包已生成: {zip_file}")
    print(
        "日常使用无需再打开 CMD / PowerShell，"
        "直接双击 Cutcut.exe（或固定到任务栏 / 发送桌面快捷方式）即可启动。"
    )
    print(
        "在仓库目录下运行会自动读取根目录 cutcut.toml；"
        "复制到独立目录首次双击会自动生成 cutcut.toml 与默认目录。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
