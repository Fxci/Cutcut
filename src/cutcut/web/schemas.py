"""Pydantic request/response schemas for the Cutcut timeline web API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from cutcut.config import HighlightRulesConfig
from cutcut.director.models import DirectorPlan, StyleBlueprint
from cutcut.models import HighlightClip, TimelinePlan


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
    director_plan_path: str | None = None
    final_output_path: str | None = None
    result_data: dict[str, Any] | None = None
    soft_timed_out: bool = False
    can_cancel: bool = False
    latest_output: str = ""
    error: str | None = None


class WorkspaceProjectItem(BaseModel):
    """Discoverable existing `output/<name>` match or compilation workspace."""

    name: str
    kind: Literal["match", "compilation"]
    map_name: str = ""
    player_name: str = ""
    timeline_path: str
    director_plan_path: str | None = None
    clip_count: int = 0
    selected_count: int = 0
    recorded_count: int = 0


class SavedDirectorPlanItem(BaseModel):
    """Discoverable saved `director_plan.json` under `output/` or `output/<subdir>/`."""

    label: str
    output_subdir: str | None = None
    director_plan_path: str
    timeline_path: str = ""
    style_name: str = ""
    bgm_name: str = ""
    kept_count: int = 0


class BgmFileItem(BaseModel):
    """Discoverable audio track inside `bgm/`."""

    name: str
    path: str
    size_mb: float


class DoctorCheckItem(BaseModel):
    key: str
    label: str
    status: Literal["ok", "warn", "offline"]
    detail: str


class DoctorReportResponse(BaseModel):
    ok_count: int
    total_count: int
    items: list[DoctorCheckItem]


class StudioBeatAlignmentItem(BaseModel):
    clip_id: str
    order_index: int
    start_sec: float
    output_duration_sec: float
    kill_video_sec: float | None = None
    kill_bgm_sec: float | None = None
    target_beat_sec: float | None = None
    nearest_beat_sec: float | None = None
    error_ms: float | None = None
    applied_shift_sec: float = 0.0


class StudioWorkspaceResponse(BaseModel):
    """Unified state for the Cutcut Studio 4-step workbench."""

    project_dir: str
    timeline_path: str
    source_timeline_paths: list[str] = Field(default_factory=list)
    director_plan_path: str | None = None
    output_subdir: str | None = None
    timeline: TimelinePlan
    plan: DirectorPlan | None = None
    alignments: list[StudioBeatAlignmentItem] = Field(default_factory=list)
    thumb_urls: dict[str, str] = Field(default_factory=dict)
    styles: list[StyleBlueprint] = Field(default_factory=list)


class LoadWorkspaceRequest(BaseModel):
    timeline_paths: list[str] = Field(default_factory=list)
    director_plan_path: str | None = None


class SaveStudioPlanRequest(BaseModel):
    timeline_path: str
    source_timeline_paths: list[str] = Field(default_factory=list)
    director_plan_path: str | None = None
    timeline_selected: dict[str, bool] = Field(default_factory=dict)
    timeline_favorites: dict[str, bool] = Field(default_factory=dict)
    plan: DirectorPlan | None = None


class BeatPreviewRequest(BaseModel):
    plan: DirectorPlan
    bgm_shift_sec: float = 0.0
    snap_beats: bool = False
    fps: int = Field(default=60, ge=1)


class AnalyzeBatchRequest(BaseModel):
    demo_paths: list[str]
    player: str
    rules: HighlightRulesConfig | None = None


class RecordWorkspaceRequest(BaseModel):
    timeline_paths: list[str]
    quit_after_record: bool | None = None
    force: bool = False
    dry_run: bool = False


class DirectWorkspaceRequest(BaseModel):
    timeline_paths: list[str]
    bgm_path: str | None = None
    style_ref: str | None = None
    provider: Literal["local", "agy", "codex", "manual", "rule"] | None = None
    mode: Literal["deep", "fast"] | None = None
    timeout_sec: int | None = Field(default=None, ge=15)
    output_subdir: str | None = None


class ProduceWorkspaceRequest(BaseModel):
    director_plan_path: str | None = None
    timeline_paths: list[str] = Field(default_factory=list)
    quality_preset: Literal["light", "share", "archive"] = "share"
    encoder: Literal["auto", "h264_nvenc", "hevc_nvenc", "av1_nvenc", "libx264"] | None = None
    aspect_ratio: Literal["16:9", "9:16", "both"] | None = None
    vertical_layout: Literal["blur_pad", "crop"] | None = None
    snap_beats: bool = True
    bgm_shift_sec: float = 0.0
    beat_debug: bool = False
    dry_run: bool = False
    output_mp4: str | None = None
    output_subdir: str | None = None


class StyleUseRequest(BaseModel):
    style_name: str


class StyleImportRequest(BaseModel):
    video_paths: list[str]
    style_name: str
    provider: Literal["local", "agy", "codex", "manual"] = "local"
    use_after: bool = False
