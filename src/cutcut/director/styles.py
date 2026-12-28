"""Multi-style library management (built-in native preset + user-imported style recipes)."""

from __future__ import annotations

import contextlib
import glob
import os
import re
import threading
import tomllib
from collections.abc import Sequence
from pathlib import Path

from cutcut.config import EXAMPLE_TOML, CutcutConfig
from cutcut.director.models import StyleBlueprint

NATIVE_STYLE_NAME = "native"
IMPORTED_STYLE_NAME = "imported"
LEGACY_DEFAULT_STYLE = "default_fragmovie"

VIDEO_EXTENSIONS = frozenset({".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi"})
_STYLE_NAME_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9_\-\u4e00-\u9fff]{0,63}$")


def normalize_style_name(name: str) -> str:
    """Validate and normalize a style library name (safe filename, no traversal)."""
    cleaned = name.strip()
    if cleaned.lower().endswith(".json"):
        cleaned = cleaned[:-5]
    if not cleaned or not _STYLE_NAME_RE.match(cleaned):
        raise ValueError(
            f"无效的风格名称 `{name}`：仅支持中英文、数字、下划线或短横线，且不能以 `_` 开头。"
        )
    return cleaned


def build_native_style() -> StyleBlueprint:
    """Built-in baseline style: chronological, zero effects, pure native game footage."""
    return StyleBlueprint(
        name=NATIVE_STYLE_NAME,
        description=(
            "原生顺序剪辑：按比赛回合与击杀先后顺序直接硬切拼接，"
            "保留游戏原生画面与原生音效，无片头片尾、无转场特效、无变速与外置 BGM。"
        ),
        builtin=True,
        status="ready",
        effects_enabled=False,
        source_videos=[],
        avg_shot_sec=8.0,
        hard_cut_ratio=1.0,
        beat_sync_enabled=False,
        ordering_strategy="chronological",
        preferred_transitions=["hard_cut"],
        intro_duration_sec=0.0,
        outro_duration_sec=0.0,
        bgm_volume=0.0,
        game_volume=1.0,
        duck_on_kills=False,
        min_clip_speed=1.0,
        max_clip_speed=1.0,
        min_keep_ratio=1.0,
        outro_slowmo_sec=0.0,
        outro_slowmo_speed=1.0,
        editing_notes=[
            "严格按比赛回合与时间先后顺序（chronological）依次拼接高光，不打乱叙事顺序。",
            "全程使用原生硬切（hard_cut），各片段内不添加任何画面转场、滤镜特效或变速。",
            "关闭片头片尾卡片与外置 BGM，完整保留游戏原生画面与原生枪声音效。",
        ],
    )


def build_imported_style() -> StyleBlueprint:
    """Initial second style slot ready for importing reference fragmovie videos."""
    return StyleBlueprint(
        name=IMPORTED_STYLE_NAME,
        description=(
            "自定义导入风格（待导入参考视频）：导入优秀集锦后将自动替换为提取出的风格参数；"
            "导入前暂使用高能克制型默认参数兜底。"
        ),
        builtin=False,
        status="pending_import",
        effects_enabled=True,
        source_videos=[],
        avg_shot_sec=5.5,
        hard_cut_ratio=0.72,
        beat_sync_enabled=True,
        ordering_strategy="climax_at_drop",
        preferred_transitions=["hard_cut", "flash_black", "zoom_blur", "whip_left"],
        intro_duration_sec=2.4,
        outro_duration_sec=2.8,
        bgm_volume=0.38,
        game_volume=1.0,
        duck_on_kills=True,
        min_clip_speed=0.95,
        max_clip_speed=1.05,
        min_keep_ratio=0.75,
        outro_slowmo_sec=0.8,
        outro_slowmo_speed=0.5,
        editing_notes=[
            "同回合连杀优先硬切保持枪感连贯，不堆砌花哨转场。",
            "跨回合或大高潮前使用 0.25s 闪黑/推进模糊转场承接。",
            "将得分最高的多杀或残局放在音乐副歌 Drop 或压轴位置。",
            "保持原生枪声清晰，BGM 在交火瞬间适度闪避压低。",
        ],
    )


def ensure_style_library(
    styles_dir: str | Path = "styles",
    *,
    seed_imported: bool = False,
) -> Path:
    """Ensure style library dir exists with built-in `native` and initial `imported` slots."""
    root = Path(styles_dir)
    is_new_dir = not root.exists()
    root.mkdir(parents=True, exist_ok=True)

    native_path = root / f"{NATIVE_STYLE_NAME}.json"
    if not native_path.exists():
        build_native_style().save_json(native_path)

    imported_path = root / f"{IMPORTED_STYLE_NAME}.json"
    if (is_new_dir or seed_imported) and not imported_path.exists():
        build_imported_style().save_json(imported_path)

    return root


def list_styles(styles_dir: str | Path = "styles") -> list[StyleBlueprint]:
    """Return all styles in `styles_dir`, ordered with `native` and `imported` first."""
    root = ensure_style_library(styles_dir)
    styles: list[StyleBlueprint] = []
    for json_file in sorted(root.glob("*.json")):
        if json_file.name.startswith("_"):
            continue
        styles.append(StyleBlueprint.load_json(json_file))

    def _sort_key(bp: StyleBlueprint) -> tuple[int, str]:
        if bp.name == NATIVE_STYLE_NAME:
            return (0, bp.name)
        if bp.name == IMPORTED_STYLE_NAME:
            return (1, bp.name)
        return (2, bp.name.lower())

    return sorted(styles, key=_sort_key)


def load_style_blueprint(
    style_ref: str | Path | None,
    styles_dir: str | Path = "styles",
) -> StyleBlueprint:
    """Load a StyleBlueprint by name or explicit JSON file path."""
    root = ensure_style_library(styles_dir)
    if not style_ref:
        return StyleBlueprint.load_json(root / f"{NATIVE_STYLE_NAME}.json")

    ref_str = str(style_ref).strip()
    if ref_str == LEGACY_DEFAULT_STYLE:
        legacy_file = root / f"{LEGACY_DEFAULT_STYLE}.json"
        if legacy_file.exists():
            return StyleBlueprint.load_json(legacy_file)
        imported_file = root / f"{IMPORTED_STYLE_NAME}.json"
        if imported_file.exists():
            return StyleBlueprint.load_json(imported_file)
        return build_imported_style()

    direct = Path(ref_str)
    if direct.exists() and direct.is_file():
        return StyleBlueprint.load_json(direct)

    try:
        clean_name = normalize_style_name(ref_str)
    except ValueError as exc:
        raise FileNotFoundError(f"未找到风格配方 `{style_ref}`：{exc}") from exc

    by_name = root / f"{clean_name}.json"
    if by_name.exists():
        return StyleBlueprint.load_json(by_name)

    available = ", ".join(bp.name for bp in list_styles(root))
    raise FileNotFoundError(
        f"未找到风格配方 `{style_ref}`（当前可用风格: {available}）。"
        "可运行 `cutcut style list` 查看，或运行 `cutcut style import` 导入参考视频。"
    )


def create_style_blueprint(
    name: str,
    styles_dir: str | Path = "styles",
    *,
    base_style: str | None = None,
    description: str | None = None,
    overwrite: bool = False,
) -> tuple[StyleBlueprint, Path]:
    """Create a new custom style slot (optionally cloned from an existing style)."""
    root = ensure_style_library(styles_dir)
    clean_name = normalize_style_name(name)
    if clean_name == NATIVE_STYLE_NAME:
        raise ValueError("`native` 为受保护的内置风格，请使用其他自定义风格名称。")

    target = root / f"{clean_name}.json"
    if target.exists() and not overwrite:
        raise FileExistsError(f"风格 `{clean_name}` 已存在: {target}（如需覆盖请加 --force）")

    if base_style:
        base = load_style_blueprint(base_style, root)
        bp = base.model_copy(
            update={
                "name": clean_name,
                "builtin": False,
                "source_videos": [],
                "status": "pending_import" if base.effects_enabled else "ready",
            }
        )
    else:
        bp = build_imported_style().model_copy(
            update={
                "name": clean_name,
                "description": (
                    f"自定义风格 `{clean_name}`（待导入参考视频；"
                    "导入后将自动替换为提取出的风格参数）。"
                ),
            }
        )

    if description is not None and description.strip():
        bp = bp.model_copy(update={"description": description.strip()})

    saved = bp.save_json(target)
    return bp, saved


def delete_style_blueprint(
    name: str,
    styles_dir: str | Path = "styles",
) -> Path:
    """Delete a custom style blueprint from the library (built-in styles are protected)."""
    root = ensure_style_library(styles_dir)
    clean_name = normalize_style_name(name)
    target = root / f"{clean_name}.json"
    if not target.exists():
        raise FileNotFoundError(f"未找到风格 `{clean_name}`: {target}")

    bp = StyleBlueprint.load_json(target)
    if bp.builtin or clean_name == NATIVE_STYLE_NAME:
        raise ValueError(f"内置风格 `{clean_name}` 受保护，不能删除。")

    target.unlink()
    return target


def collect_reference_videos(inputs: Sequence[str | Path]) -> list[Path]:
    """Resolve video file paths from explicit files, directories, or glob patterns."""
    if not inputs:
        raise ValueError("请至少提供 1 个参考视频文件或包含视频的目录。")

    collected: list[Path] = []
    seen: set[Path] = set()

    def _add_file(path: Path) -> None:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            collected.append(resolved)

    for raw in inputs:
        raw_str = str(raw).strip()
        if not raw_str:
            continue

        if any(ch in raw_str for ch in ("*", "?", "[")):
            matches = sorted(Path(m) for m in glob.glob(raw_str))
            video_matches = [
                m for m in matches if m.is_file() and m.suffix.lower() in VIDEO_EXTENSIONS
            ]
            if not video_matches:
                raise FileNotFoundError(f"通配符未匹配到任何视频文件: {raw_str}")
            for match in video_matches:
                _add_file(match)
            continue

        p = Path(raw_str)
        if not p.exists():
            raise FileNotFoundError(f"参考视频或目录不存在: {p}")

        if p.is_dir():
            dir_videos = sorted(
                child
                for child in p.iterdir()
                if child.is_file() and child.suffix.lower() in VIDEO_EXTENSIONS
            )
            if not dir_videos:
                exts = ", ".join(sorted(VIDEO_EXTENSIONS))
                raise ValueError(f"目录 `{p}` 中未找到支持的视频文件（支持: {exts}）。")
            for child in dir_videos:
                _add_file(child)
        else:
            _add_file(p)

    if not collected:
        raise ValueError("未收集到任何有效的参考视频文件。")
    return collected


def set_default_style_in_config(
    style_name: str,
    config_path: Path | None = None,
    *,
    styles_dir: str | Path | None = None,
) -> tuple[StyleBlueprint, Path]:
    """Persist `default_style` under `[director]` in cutcut.toml while preserving comments."""
    target_cfg = config_path if config_path is not None else Path("cutcut.toml")

    if styles_dir is not None:
        effective_styles_dir: str | Path = styles_dir
    elif target_cfg.exists():
        effective_styles_dir = CutcutConfig.load(target_cfg).director.styles_dir
    else:
        effective_styles_dir = "styles"

    blueprint = load_style_blueprint(style_name, styles_dir=effective_styles_dir)
    clean_name = normalize_style_name(blueprint.name)
    text = target_cfg.read_text(encoding="utf-8") if target_cfg.exists() else EXAMPLE_TOML
    lines = text.splitlines()

    section_start: int | None = None
    section_end = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if stripped == "[director]":
                section_start = idx
            elif section_start is not None:
                section_end = idx
                break

    new_line = f'default_style = "{clean_name}"'
    if section_start is None:
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.extend(["[director]", new_line])
    else:
        replaced = False
        for idx in range(section_start + 1, section_end):
            if re.match(r"^\s*default_style\s*=", lines[idx]):
                lines[idx] = new_line
                replaced = True
                break
        if not replaced:
            lines.insert(section_end, new_line)

    updated = "\n".join(lines) + "\n"
    # Verify TOML remains valid before writing to disk
    tomllib.loads(updated)
    target_cfg.parent.mkdir(parents=True, exist_ok=True)
    tmp_cfg = target_cfg.parent / f".{target_cfg.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp_cfg.write_text(updated, encoding="utf-8")
        os.replace(tmp_cfg, target_cfg)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_cfg.unlink(missing_ok=True)
        raise
    return blueprint, target_cfg
