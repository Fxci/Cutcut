"""Core domain models for Cutcut CS2 highlight detection and compilation."""

from __future__ import annotations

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

    # Populated during Stage 2 (recording) & Stage 3 (rendering)
    recorded_path: str | None = None
    trim_start_sec: float = 0.0
    trimmed_path: str | None = None


class TimelinePlan(BaseModel):
    """Serializable editing plan shared across analyze -> record -> render stages."""

    schema_version: str = "1.0"
    game: str = "cs2"
    demo_path: str
    map_name: str = "unknown"
    tickrate: float = 64.0
    target_players: list[str] = Field(default_factory=list)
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
        target.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        return target

    @classmethod
    def load_json(cls, path: str | Path) -> TimelinePlan:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))
