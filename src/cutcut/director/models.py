"""Pydantic schemas for v2A StyleBlueprint, AudioAnalysis, and DirectorPlan (EDL)."""

from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


def _atomic_write_text(path: str | Path, text: str) -> Path:
    """Write UTF-8 text atomically via a unique sibling temp file and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    return target

TransitionType = Literal[
    "hard_cut",
    "flash_black",
    "flash_white",
    "zoom_blur",
    "whip_left",
    "crossfade",
]


class AudioAnalysis(BaseModel):
    """Beat, BPM, and energy drop metadata extracted from a BGM track."""

    audio_path: str
    duration_sec: float
    bpm: float = 120.0
    beats_sec: list[float] = Field(default_factory=list)
    strong_beats_sec: list[float] = Field(default_factory=list)
    drop_sec: float | None = None
    high_energy_windows: list[tuple[float, float]] = Field(default_factory=list)


class ShotCutSummary(BaseModel):
    """Objective shot-boundary statistics extracted from a reference fragmovie."""

    video_path: str
    duration_sec: float
    cuts_sec: list[float] = Field(default_factory=list)
    avg_shot_sec: float = 0.0
    bpm: float | None = None
    drop_sec: float | None = None


class StyleBlueprint(BaseModel):
    """Reusable editing style recipe extracted from reference CS2 fragmovies."""

    name: str = "imported"
    description: str = "高能克制型 CS2 集锦风格：以踩拍硬切为主，大回合切换轻转场，高潮段压轴。"
    builtin: bool = False
    status: Literal["ready", "pending_import"] = "ready"
    effects_enabled: bool = True
    source_videos: list[str] = Field(default_factory=list)
    avg_shot_sec: float = 5.5
    hard_cut_ratio: float = Field(default=0.72, ge=0.0, le=1.0)
    beat_sync_enabled: bool = True
    ordering_strategy: Literal["climax_at_drop", "chronological", "hook_then_build"] = (
        "climax_at_drop"
    )
    preferred_transitions: list[TransitionType] = Field(
        default_factory=lambda: ["hard_cut", "flash_black", "zoom_blur", "whip_left"]
    )
    intro_duration_sec: float = Field(default=2.4, ge=0.0, le=10.0)
    outro_duration_sec: float = Field(default=2.8, ge=0.0, le=10.0)
    bgm_volume: float = Field(default=0.38, ge=0.0, le=1.5)
    game_volume: float = Field(default=1.0, ge=0.0, le=2.0)
    duck_on_kills: bool = True
    min_clip_speed: float = Field(default=0.95, ge=0.5, le=1.0)
    max_clip_speed: float = Field(default=1.05, ge=1.0, le=2.0)
    min_keep_ratio: float = Field(default=0.75, ge=0.0, le=1.0)
    target_min_duration_sec: float | None = Field(default=None, ge=10.0, le=600.0)
    target_max_duration_sec: float | None = Field(default=None, ge=10.0, le=600.0)
    outro_slowmo_sec: float = Field(default=0.0, ge=0.0, le=6.0)
    outro_slowmo_speed: float = Field(default=0.5, ge=0.25, le=1.0)
    editing_notes: list[str] = Field(
        default_factory=lambda: [
            "同回合连杀优先硬切保持枪感连贯，不堆砌花哨转场。",
            "跨回合或大高潮前使用 0.25s 闪黑/推进模糊转场承接。",
            "将得分最高的多杀或残局放在音乐副歌 Drop 或压轴位置。",
            "保持原生枪声清晰，BGM 在交火瞬间适度闪避压低。",
        ]
    )

    def save_json(self, path: str | Path) -> Path:
        return _atomic_write_text(path, self.model_dump_json(indent=2))

    @classmethod
    def load_json(cls, path: str | Path) -> StyleBlueprint:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))


class IntroCardSpec(BaseModel):
    """Title card configuration prepended before the first clip."""

    enabled: bool = True
    duration_sec: float = Field(default=2.4, ge=0.0, le=10.0)
    title: str = "CS2 HIGHLIGHTS"
    subtitle: str = ""
    accent_color: str = "#38bdf8"
    fade_sec: float = Field(default=0.35, ge=0.0, le=2.0)


class OutroCardSpec(BaseModel):
    """Closing stats/sign-off card appended after the final clip."""

    enabled: bool = True
    duration_sec: float = Field(default=2.8, ge=0.0, le=10.0)
    title: str = "GG WP"
    subtitle: str = ""
    accent_color: str = "#22c55e"
    fade_sec: float = Field(default=0.5, ge=0.0, le=2.0)


class DirectedClipSpec(BaseModel):
    """Per-clip editorial instruction inside a DirectorPlan."""

    clip_id: str
    source_path: str
    source_match_index: int = 1
    source_map_name: str = ""
    round_num: int = 0
    title: str = ""
    keep: bool = True
    order_index: int = 0
    trim_start_sec: float = Field(default=0.0, ge=0.0)
    duration_sec: float = Field(gt=0.0)
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    tail_slowmo_sec: float = Field(default=0.0, ge=0.0, le=6.0)
    tail_slowmo_speed: float = Field(default=1.0, ge=0.25, le=1.0)
    target_beat_sec: float | None = None
    transition_after: TransitionType = "hard_cut"
    transition_duration_sec: float = Field(default=0.25, ge=0.0, le=1.5)
    kill_offsets_sec: list[float] = Field(default_factory=list)
    score: float = 0.0
    tags: list[str] = Field(default_factory=list)
    reason: str = ""


class DirectorPlan(BaseModel):
    """Complete Edit Decision List (EDL) generated by AI Director and rendered by FFmpeg."""

    schema_version: str = "2.0"
    demo_path: str
    timeline_path: str = ""
    map_name: str = "unknown"
    player_name: str = ""
    style_name: str = "native"
    provider: str = "rule"
    bgm_path: str | None = None
    bgm_start_offset_sec: float = Field(default=0.0, ge=0.0)
    bgm_volume: float = Field(default=0.38, ge=0.0, le=1.5)
    game_volume: float = Field(default=1.0, ge=0.0, le=2.0)
    duck_on_kills: bool = True
    intro: IntroCardSpec = Field(default_factory=IntroCardSpec)
    outro: OutroCardSpec = Field(default_factory=OutroCardSpec)
    clips: list[DirectedClipSpec] = Field(default_factory=list)
    reasoning_summary: str = ""
    final_output_path: str | None = None

    @property
    def active_clips(self) -> list[DirectedClipSpec]:
        return sorted([c for c in self.clips if c.keep], key=lambda c: c.order_index)

    def save_json(self, path: str | Path) -> Path:
        return _atomic_write_text(path, self.model_dump_json(indent=2))

    @classmethod
    def load_json(cls, path: str | Path) -> DirectorPlan:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))
