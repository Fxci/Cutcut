"""Core domain models for Cutcut CS2 highlight detection and compilation."""

from __future__ import annotations

import contextlib
import glob
import hashlib
import os
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


class PlayerInfo(BaseModel):
    """Static roster metadata for a player in a CS2 match."""

    steamid: str
    name: str
    team_number: int | None = None  # 2 = T, 3 = CT
    user_id: int | None = None


class KillEvent(BaseModel):
    """Normalized kill event extracted from a CS2 .dem file."""

    tick: int
    round_num: int
    attacker_steamid: str
    attacker_name: str
    attacker_team: int | None = None
    victim_steamid: str
    victim_name: str
    victim_team: int | None = None
    weapon: str = ""
    headshot: bool = False
    noscope: bool = False
    thrusmoke: bool = False
    attackerblind: bool = False
    attackerinair: bool = False
    penetrated: int = 0
    distance: float | None = None
    is_teamkill: bool = False
    is_suicide: bool = False
    is_clutch_kill: bool = False

    def style_tags(self) -> list[str]:
        """Return stylized tags describing notable kill conditions."""
        tags: list[str] = []
        if self.headshot:
            tags.append("HS")
        if self.noscope:
            tags.append("NOSCOPE")
        if self.thrusmoke:
            tags.append("SMOKE")
        if self.attackerblind:
            tags.append("BLIND")
        if self.penetrated > 0:
            tags.append("WALLBANG")
        if self.attackerinair:
            tags.append("AIR")
        return tags


class RoundInfo(BaseModel):
    """Normalized round timing and outcome metadata."""

    round_num: int
    start_tick: int
    freeze_end_tick: int
    end_tick: int
    official_end_tick: int | None = None
    winner_team: int | None = None  # 2 = T, 3 = CT
    bomb_planted_tick: int | None = None
    bomb_defused_tick: int | None = None
    is_warmup: bool = False
    ct_players: list[str] = Field(default_factory=list)
    t_players: list[str] = Field(default_factory=list)


class MatchData(BaseModel):
    """Complete parsed representation of a CS2 demo match."""

    demo_path: str
    map_name: str = "unknown"
    tickrate: float = 64.0
    total_ticks: int = 0
    players: list[PlayerInfo] = Field(default_factory=list)
    rounds: list[RoundInfo] = Field(default_factory=list)
    kills: list[KillEvent] = Field(default_factory=list)


class KillMarker(BaseModel):
    """Exact timing marker for a single kill inside a highlight clip.

    Preserved in timeline.json so v1 users can inspect kill timing and v2
    features (BGM beat-sync, kill pop-up subtitles) have frame-accurate anchors.
    """

    tick: int
    offset_sec: float
    victim_name: str
    weapon: str = ""
    headshot: bool = False
    tags: list[str] = Field(default_factory=list)


class HighlightClip(BaseModel):
    """A single contiguous highlight segment to be recorded and compiled."""

    clip_id: str
    round_num: int
    segment_index: int = 1
    total_segments_in_round: int = 1
    player_steamid: str
    player_name: str
    player_slot: int | None = None
    start_tick: int
    end_tick: int
    duration_sec: float
    round_kill_count: int
    clip_kill_count: int
    headshot_count: int = 0
    clutch_vs: int = 0
    score: float = 0.0
    tags: list[str] = Field(default_factory=list)
    title: str = ""
    kill_markers: list[KillMarker] = Field(default_factory=list)
    source: Literal["auto", "manual"] = "auto"
    selected: bool = True
    favorite: bool = False
    source_match_index: int = 1
    source_map_name: str = ""

    # Populated during Stage 2 (recording) & Stage 3 (rendering)
    recorded_path: str | None = None
    trim_start_sec: float = 0.0
    recorded_tick_range: tuple[int, int] | None = None
    trimmed_path: str | None = None


class TimelinePlan(BaseModel):
    """Serializable editing plan shared across analyze -> record -> render stages."""

    schema_version: str = "1.0"
    game: str = "cs2"
    demo_path: str
    map_name: str = "unknown"
    tickrate: float = 64.0
    target_players: list[str] = Field(default_factory=list)
    source_demos: list[str] = Field(default_factory=list)
    source_maps: list[str] = Field(default_factory=list)
    clips: list[HighlightClip] = Field(default_factory=list)
    final_output_path: str | None = None

    @property
    def selected_clips(self) -> list[HighlightClip]:
        return [c for c in self.clips if c.selected]

    @property
    def total_selected_duration_sec(self) -> float:
        return round(sum(c.duration_sec for c in self.selected_clips), 2)

    def save_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp.write_text(self.model_dump_json(indent=2), encoding="utf-8")
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise
        return target

    @classmethod
    def load_json(cls, path: str | Path) -> TimelinePlan:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))


def compilation_project_name(source_demos: Sequence[str | Path]) -> str:
    """Build a deterministic, collision-free folder name for a set of merged demos."""
    stems = sorted(Path(d).stem.lower() for d in source_demos)
    digest = hashlib.sha1("|".join(stems).encode("utf-8")).hexdigest()[:6]
    return f"compilation_{len(source_demos)}matches_{digest}"


def collect_timeline_paths(inputs: Sequence[str | Path]) -> list[Path]:
    """Resolve one or more timeline.json files from files, match dirs, or globs."""
    if not inputs:
        raise ValueError("请至少提供 1 个 timeline.json 文件或对局目录。")

    collected: list[Path] = []
    seen: set[Path] = set()

    def _add(file_path: Path) -> None:
        resolved = file_path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            collected.append(resolved)

    for raw in inputs:
        raw_str = str(raw).strip()
        if not raw_str:
            continue

        if any(ch in raw_str for ch in ("*", "?", "[")):
            matches = sorted(Path(m) for m in glob.glob(raw_str))
            added_any = False
            for m in matches:
                if m.is_file() and m.suffix.lower() == ".json":
                    _add(m)
                    added_any = True
                elif m.is_dir() and (m / "timeline.json").is_file():
                    _add(m / "timeline.json")
                    added_any = True
            if not added_any:
                raise FileNotFoundError(f"通配符未匹配到任何 timeline.json: {raw_str}")
            continue

        p = Path(raw_str)
        if not p.exists():
            raise FileNotFoundError(f"未找到时间轴文件或目录: {p}")

        if p.is_dir():
            direct = p / "timeline.json"
            if direct.is_file():
                _add(direct)
            else:
                children = sorted(
                    c
                    for c in p.glob("*/timeline.json")
                    if c.is_file() and not c.parent.name.startswith("compilation_")
                )
                if not children:
                    raise FileNotFoundError(f"目录 `{p}` 下未找到任何 timeline.json。")
                for child in children:
                    _add(child)
        else:
            _add(p)

    if not collected:
        raise ValueError("未收集到任何有效的 timeline.json 文件。")
    return collected


def _resolve_clip_media_path(raw_path: str | None, timeline_dir: Path) -> str | None:
    if not raw_path:
        return raw_path
    p = Path(raw_path)
    if p.exists():
        return str(p.resolve())
    rel = timeline_dir / raw_path
    if rel.exists():
        return str(rel.resolve())
    return raw_path


def merge_timeline_plans(timeline_paths: Sequence[str | Path]) -> tuple[TimelinePlan, list[Path]]:
    """Load 1 timeline or merge 2+ timelines into one multi-match compilation TimelinePlan."""
    resolved = collect_timeline_paths(timeline_paths)
    if len(resolved) == 1:
        return TimelinePlan.load_json(resolved[0]), resolved

    merged_clips: list[HighlightClip] = []
    source_demos: list[str] = []
    source_maps: list[str] = []
    target_players: list[str] = []
    seen_ids: set[str] = set()
    tickrate = 64.0

    for match_idx, tl_path in enumerate(resolved, start=1):
        plan = TimelinePlan.load_json(tl_path)
        if match_idx == 1:
            tickrate = plan.tickrate

        plan_demos = plan.source_demos or [plan.demo_path]
        plan_maps = plan.source_maps or [plan.map_name]
        source_demos.extend(plan_demos)
        source_maps.extend(plan_maps)
        for player in plan.target_players:
            if player not in target_players:
                target_players.append(player)

        for clip in plan.clips:
            clip_map = clip.source_map_name or plan.map_name
            base_id = f"m{match_idx:02d}_{clip.clip_id}"
            unique_id = base_id
            suffix = 2
            while unique_id in seen_ids:
                unique_id = f"{base_id}_{suffix}"
                suffix += 1
            seen_ids.add(unique_id)

            title = clip.title
            if clip_map and clip_map != "unknown" and f"[{clip_map}]" not in title:
                title = f"[{clip_map}] {title}" if title else f"[{clip_map}] R{clip.round_num:02d}"

            merged_clips.append(
                clip.model_copy(
                    update={
                        "clip_id": unique_id,
                        "source_match_index": match_idx,
                        "source_map_name": clip_map,
                        "title": title,
                        "recorded_path": _resolve_clip_media_path(
                            clip.recorded_path, tl_path.parent
                        ),
                        "trimmed_path": _resolve_clip_media_path(
                            clip.trimmed_path, tl_path.parent
                        ),
                    }
                )
            )

    unique_maps = list(dict.fromkeys(m for m in source_maps if m and m != "unknown"))
    if len(unique_maps) == 1:
        merged_map_name = unique_maps[0]
    elif len(unique_maps) == 2:
        merged_map_name = " / ".join(unique_maps)
    elif len(unique_maps) > 2:
        merged_map_name = f"{len(source_demos)} MATCHES"
    else:
        merged_map_name = "compilation"

    merged_plan = TimelinePlan(
        demo_path=compilation_project_name(source_demos),
        map_name=merged_map_name,
        tickrate=tickrate,
        target_players=target_players,
        source_demos=source_demos,
        source_maps=source_maps,
        clips=merged_clips,
    )
    return merged_plan, resolved
