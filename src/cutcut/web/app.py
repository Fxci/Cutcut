"""FastAPI application serving Cutcut's interactive timeline workbench."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from cutcut.config import CutcutConfig
from cutcut.models import HighlightClip
from cutcut.web.jobs import PipelineJobManager
from cutcut.web.schemas import (
    CreateClipFromEventRequest,
    DemoFileItem,
    JobStatusResponse,
    LoadDemoRequest,
    MergeClipsRequest,
    PlayerTimelineResponse,
    PlayerViewRequest,
    RecalculateClipRequest,
    RunPipelineRequest,
    SaveTimelineRequest,
    SaveTimelineResponse,
    SplitClipRequest,
)
from cutcut.web.service import MatchTimelineService

STATIC_DIR = Path(__file__).parent / "static"


def create_app(
    config: CutcutConfig | None = None,
    *,
    initial_demo: str | None = None,
    initial_player: str | None = None,
    service: MatchTimelineService | None = None,
    job_manager: PipelineJobManager | None = None,
) -> FastAPI:
    """Create and configure the local Cutcut FastAPI web application."""
    cfg = config or CutcutConfig.load()
    svc = service or MatchTimelineService(cfg)
    jobs = job_manager or PipelineJobManager(cfg, svc)

    app = FastAPI(title="Cutcut Timeline Editor", version="0.1.0")
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/bootstrap")
    def bootstrap() -> dict[str, Any]:
        demos = svc.list_local_demos()
        return {
            "initial_demo": initial_demo,
            "initial_player": initial_player,
            "demos": [d.model_dump() for d in demos],
            "default_rules": cfg.highlight.model_dump(),
            "cs2_region": cfg.cs2.region,
        }

    @app.get("/api/demos", response_model=list[DemoFileItem])
    def list_demos() -> list[DemoFileItem]:
        return svc.list_local_demos()

    @app.post("/api/load-demo", response_model=PlayerTimelineResponse)
    def load_demo(req: LoadDemoRequest) -> PlayerTimelineResponse:
        try:
            return svc.build_player_timeline(
                req.demo_path,
                player_query=req.player,
                rules=req.rules,
                use_saved_timeline=req.use_saved_timeline,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Demo 解析失败: {exc}") from exc

    @app.post("/api/player-view", response_model=PlayerTimelineResponse)
    def player_view(req: PlayerViewRequest) -> PlayerTimelineResponse:
        try:
            return svc.build_player_timeline(
                req.demo_path,
                player_query=req.player_steamid,
                rules=req.rules,
                use_saved_timeline=req.use_saved_timeline,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/clips/from-event", response_model=HighlightClip)
    def create_clip_from_event(req: CreateClipFromEventRequest) -> HighlightClip:
        try:
            match = svc.get_match(req.demo_path)
            return svc.create_clip_from_tick(
                match,
                req.player_steamid,
                req.anchor_tick,
                pre_roll_sec=req.pre_roll_sec,
                post_roll_sec=req.post_roll_sec,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/clips/recalculate", response_model=HighlightClip)
    def recalculate_clip(req: RecalculateClipRequest) -> HighlightClip:
        try:
            match = svc.get_match(req.demo_path)
            return svc.recalculate_clip(match, req.clip)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/clips/merge", response_model=HighlightClip)
    def merge_clips(req: MergeClipsRequest) -> HighlightClip:
        try:
            match = svc.get_match(req.demo_path)
            return svc.merge_clips(match, req.clip_a, req.clip_b)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/clips/split", response_model=list[HighlightClip])
    def split_clip(req: SplitClipRequest) -> list[HighlightClip]:
        try:
            match = svc.get_match(req.demo_path)
            left, right = svc.split_clip(match, req.clip, req.split_tick)
            return [left, right]
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/timeline/save", response_model=SaveTimelineResponse)
    def save_timeline(req: SaveTimelineRequest) -> SaveTimelineResponse:
        try:
            match = svc.get_match(req.demo_path)
            saved_path, plan = svc.save_timeline(
                match,
                req.player_steamid,
                req.clips,
                output_path=req.output_path,
            )
            return SaveTimelineResponse(
                timeline_path=str(saved_path.resolve()),
                selected_count=len(plan.selected_clips),
                total_duration_sec=plan.total_selected_duration_sec,
                clips=plan.clips,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/jobs/run", response_model=JobStatusResponse)
    def start_pipeline_job(req: RunPipelineRequest) -> JobStatusResponse:
        return jobs.start_job(
            demo_path=req.demo_path,
            player_steamid=req.player_steamid,
            clips=req.clips,
            dry_run=req.dry_run,
            output_mp4=req.output_mp4,
        )

    @app.get("/api/jobs/{job_id}", response_model=JobStatusResponse)
    def get_job_status(job_id: str) -> JobStatusResponse:
        status = jobs.get_job(job_id)
        if status is None:
            raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
        return status

    @app.get("/api/jobs/{job_id}/events")
    async def stream_job_events(job_id: str) -> StreamingResponse:
        if jobs.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")

        async def event_stream() -> AsyncGenerator[str, None]:
            last_payload = ""
            while True:
                status = jobs.get_job(job_id)
                if status is None:
                    break
                payload = json.dumps(status.model_dump(), ensure_ascii=False)
                if payload != last_payload:
                    last_payload = payload
                    yield f"data: {payload}\n\n"
                if status.status in ("completed", "failed"):
                    break
                await asyncio.sleep(0.25)

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    return app
