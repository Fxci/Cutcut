"""Pydantic request/response schemas for the Cutcut timeline web API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from cutcut.config import HighlightRulesConfig
from cutcut.models import HighlightClip


class DemoFileItem(BaseModel):
    """Discoverable local `.dem` (or `.dem.bz2`) file."""

    name: str
    path: str
    size_mb: float
    compressed: bool = False


class PlayerSummary(BaseModel):
    """Per-player match statistics shown in the UI player selector."""

    steamid: str
    name: str
    team_number: int | None = None
    kills: int = 0
    deaths: int = 0
    headshots: int = 0
    auto_clip_count: int = 0


class TimelineEvent(BaseModel):
    """A single kill or death marker for the target player on the timeline."""

    event_id: str
    kind: Literal["kill", "death"]
    tick: int
    round_num: int
    match_sec: float
    round_offset_sec: float
    weapon: str = ""
    headshot: bool = False
    tags: list[str] = Field(default_factory=list)
    other_player: str = ""
    is_teamkill: bool = False
    is_suicide: bool = False


class RoundTimeline(BaseModel):
    """Round metadata paired with the target player's kills and deaths in that round."""

    round_num: int
    start_tick: int
    freeze_end_tick: int
    end_tick: int
    official_end_tick: int | None = None
    start_sec: float
    freeze_end_sec: float
    end_sec: float
    duration_sec: float
    winner_team: int | None = None
    bomb_planted_tick: int | None = None
    bomb_defused_tick: int | None = None
    kills: list[TimelineEvent] = Field(default_factory=list)
    deaths: list[TimelineEvent] = Field(default_factory=list)


class PlayerTimelineResponse(BaseModel):
    """Full timeline payload rendered by the interactive editor."""

    demo_path: str
    map_name: str
    tickrate: float
    total_ticks: int
    total_duration_sec: float
    timeline_path: str
    players: list[PlayerSummary]
    selected_player: PlayerSummary | None = None
    rules: HighlightRulesConfig
    rounds: list[RoundTimeline]
    clips: list[HighlightClip]


class LoadDemoRequest(BaseModel):
    demo_path: str
    player: str | None = None
    rules: HighlightRulesConfig | None = None
    use_saved_timeline: bool = True


class PlayerViewRequest(BaseModel):
    demo_path: str
    player_steamid: str
    rules: HighlightRulesConfig | None = None
    use_saved_timeline: bool = False


class CreateClipFromEventRequest(BaseModel):
    demo_path: str
    player_steamid: str
    anchor_tick: int
    pre_roll_sec: float = Field(default=3.5, ge=0.0)
    post_roll_sec: float = Field(default=2.5, ge=0.0)


class RecalculateClipRequest(BaseModel):
    demo_path: str
    clip: HighlightClip


class MergeClipsRequest(BaseModel):
    demo_path: str
    clip_a: HighlightClip
    clip_b: HighlightClip


class SplitClipRequest(BaseModel):
    demo_path: str
    clip: HighlightClip
    split_tick: int


class SaveTimelineRequest(BaseModel):
    demo_path: str
    player_steamid: str
    clips: list[HighlightClip]
    output_path: str | None = None


class SaveTimelineResponse(BaseModel):
    timeline_path: str
    selected_count: int
    total_duration_sec: float
    clips: list[HighlightClip]


class RunPipelineRequest(BaseModel):
    demo_path: str
    player_steamid: str
    clips: list[HighlightClip]
    dry_run: bool = False
    output_mp4: str | None = None


class JobStatusResponse(BaseModel):
    job_id: str
    status: Literal["queued", "running", "completed", "failed"]
    stage: str = ""
    progress: float = 0.0
    logs: list[str] = Field(default_factory=list)
    timeline_path: str | None = None
    final_output_path: str | None = None
    error: str | None = None
