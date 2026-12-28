"""FastAPI application serving Cutcut's interactive timeline workbench."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncGenerator, Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from cutcut import __version__
from cutcut.config import CutcutConfig
from cutcut.director.audio import analyze_audio
from cutcut.director.producer import align_plan_to_beats, compute_clip_beat_alignments
from cutcut.director.styles import list_styles, normalize_style_name, set_default_style_in_config
from cutcut.models import HighlightClip, TimelinePlan
from cutcut.web.jobs import JobConflictError, PipelineJobManager
from cutcut.web.schemas import (
    AnalyzeBatchRequest,
    BeatPreviewRequest,
    CreateClipFromEventRequest,
    DemoFileItem,
    DirectWorkspaceRequest,
    DoctorReportResponse,
    JobStatusResponse,
    LoadDemoRequest,
    LoadWorkspaceRequest,
    MergeClipsRequest,
    PlayerTimelineResponse,
    PlayerViewRequest,
    ProduceWorkspaceRequest,
    RecalculateClipRequest,
    RecordWorkspaceRequest,
    RunPipelineRequest,
    SaveStudioPlanRequest,
    SaveTimelineRequest,
    SaveTimelineResponse,
    SplitClipRequest,
    StudioBeatAlignmentItem,
    StudioWorkspaceResponse,
    StyleImportRequest,
    StyleUseRequest,
)
from cutcut.web.service import MatchTimelineService, require_within_roots


def _resolve_static_dir() -> Path:
    """Resolve `web/static` for both editable installs and PyInstaller bundles."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "cutcut" / "web" / "static"
        if bundled.exists():
            return bundled
    return Path(__file__).parent / "static"


STATIC_DIR = _resolve_static_dir()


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

    app = FastAPI(title="Cutcut Studio", version=__version__)

    @app.middleware("http")
    async def _no_cache_ui_assets(
        request: Request,
        call_next: Callable[[Request], Any],
    ) -> Response:
        response: Response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon_ico() -> FileResponse:
        ico = STATIC_DIR / "icon.ico"
        if not ico.is_file():
            raise HTTPException(status_code=404, detail="Favicon unavailable")
        return FileResponse(ico, media_type="image/x-icon")

    @app.get("/api/bootstrap")
    def bootstrap() -> dict[str, Any]:
        demos = svc.list_local_demos()
        projects = svc.list_workspace_projects()
        saved_plans = svc.list_saved_plans()
        bgms = svc.list_bgm_files()
        styles = list_styles(cfg.director.styles_dir)
        return {
            "initial_demo": initial_demo,
            "initial_player": initial_player,
            "demos": [d.model_dump() for d in demos],
            "workspace_projects": [p.model_dump() for p in projects],
            "saved_plans": [sp.model_dump() for sp in saved_plans],
            "bgm_files": [b.model_dump() for b in bgms],
            "styles": [s.model_dump() for s in styles],
            "default_rules": cfg.highlight.model_dump(),
            "director_defaults": cfg.director.model_dump(),
            "render_defaults": cfg.render.model_dump(),
            "cs2_region": cfg.cs2.region,
            "quit_after_record": cfg.cs2.quit_after_record,
        }

    @app.get("/api/doctor", response_model=DoctorReportResponse)
    def doctor_report() -> DoctorReportResponse:
        return svc.run_doctor_diagnostics()

    @app.post("/api/studio/load-workspace", response_model=StudioWorkspaceResponse)
    def load_studio_workspace(req: LoadWorkspaceRequest) -> StudioWorkspaceResponse:
        try:
            return svc.load_studio_workspace(
                timeline_paths=req.timeline_paths or None,
                director_plan_path=req.director_plan_path,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/studio/thumb", include_in_schema=False)
    def studio_clip_thumb(
        project: str = Query(...),
        clip_id: str = Query(...),
    ) -> FileResponse:
        thumb = svc.resolve_clip_thumbnail(project, clip_id)
        if thumb is None:
            raise HTTPException(status_code=404, detail="Thumbnail unavailable")
        return FileResponse(
            thumb,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.post("/api/studio/plan/save")
    def save_studio_plan(req: SaveStudioPlanRequest) -> dict[str, Any]:
        try:
            work_and_out = (Path(cfg.workspace_dir), Path(cfg.output_dir))
            out_and_work = (Path(cfg.output_dir), Path(cfg.workspace_dir))
            tl_path = require_within_roots(
                Path(req.timeline_path), work_and_out, label="timeline_path"
            )
            validated_sources = [
                require_within_roots(Path(src), work_and_out, label="source_timeline_paths")
                for src in req.source_timeline_paths
            ]
            validated_plan_path = (
                require_within_roots(
                    Path(req.director_plan_path), out_and_work, label="director_plan_path"
                )
                if req.director_plan_path
                else None
            )

            if tl_path.exists() and (req.timeline_selected or req.timeline_favorites):
                tl = TimelinePlan.load_json(tl_path)
                for c in tl.clips:
                    if c.clip_id in req.timeline_selected:
                        c.selected = bool(req.timeline_selected[c.clip_id])
                    if c.clip_id in req.timeline_favorites:
                        fav_val = bool(req.timeline_favorites[c.clip_id])
                        c.favorite = fav_val
                        if fav_val and c.clip_id not in req.timeline_selected:
                            c.selected = True
                tl.save_json(tl_path)

            # Persist per-clip selection & favorite flags back to source match timelines when
            # previewing multiple matches in memory without a materialized compilation folder.
            if (req.timeline_selected or req.timeline_favorites) and len(validated_sources) > 1:
                sel_by_tl: dict[Path, dict[str, bool]] = {}
                fav_by_tl: dict[Path, dict[str, bool]] = {}
                for merged_cid, sel_val in req.timeline_selected.items():
                    match = re.match(r"^m(\d+)_(.+)$", merged_cid)
                    if not match:
                        continue
                    m_idx = int(match.group(1))
                    orig_cid = match.group(2)
                    if 1 <= m_idx <= len(validated_sources):
                        src_tl = validated_sources[m_idx - 1]
                        sel_by_tl.setdefault(src_tl, {})[orig_cid] = bool(sel_val)
                for merged_cid, fav_val in req.timeline_favorites.items():
                    match = re.match(r"^m(\d+)_(.+)$", merged_cid)
                    if not match:
                        continue
                    m_idx = int(match.group(1))
                    orig_cid = match.group(2)
                    if 1 <= m_idx <= len(validated_sources):
                        src_tl = validated_sources[m_idx - 1]
                        fav_by_tl.setdefault(src_tl, {})[orig_cid] = bool(fav_val)
                for src_tl in dict.fromkeys([*sel_by_tl.keys(), *fav_by_tl.keys()]):
                    if src_tl.exists() and src_tl != tl_path:
                        src_plan = TimelinePlan.load_json(src_tl)
                        sel_map = sel_by_tl.get(src_tl, {})
                        fav_map = fav_by_tl.get(src_tl, {})
                        for c in src_plan.clips:
                            if c.clip_id in sel_map:
                                c.selected = sel_map[c.clip_id]
                            if c.clip_id in fav_map:
                                c.favorite = fav_map[c.clip_id]
                                if c.favorite and c.clip_id not in sel_map:
                                    c.selected = True
                        src_plan.save_json(src_tl)
            saved_plan = None
            if req.plan is not None and validated_plan_path is not None:
                saved_plan = str(req.plan.save_json(validated_plan_path).resolve())
            return {"ok": True, "timeline_path": str(tl_path), "director_plan_path": saved_plan}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/studio/beat-preview", response_model=list[StudioBeatAlignmentItem])
    def beat_preview(req: BeatPreviewRequest) -> list[StudioBeatAlignmentItem]:
        plan_copy = req.plan.model_copy(deep=True)
        plan_copy.bgm_start_offset_sec = round(
            max(0.0, plan_copy.bgm_start_offset_sec + req.bgm_shift_sec), 3
        )
        if req.snap_beats:
            beats: list[float] = []
            strong_beats: list[float] | None = None
            if plan_copy.bgm_path:
                bgm_file = Path(plan_copy.bgm_path)
                if bgm_file.exists():
                    try:
                        analysis = analyze_audio(
                            bgm_file,
                            ffmpeg_path=cfg.render.ffmpeg_path,
                        )
                        beats = list(analysis.beats_sec)
                        strong_beats = list(analysis.strong_beats_sec) or None
                    except Exception:
                        beats = []
                        strong_beats = None
            if not beats:
                beats = [
                    c.target_beat_sec
                    for c in plan_copy.active_clips
                    if c.target_beat_sec is not None
                ]
            rows = align_plan_to_beats(
                plan_copy,
                beats,
                fps=req.fps,
                strong_beats_sec=strong_beats,
            )
        else:
            rows = compute_clip_beat_alignments(plan_copy, fps=req.fps)
        return [StudioBeatAlignmentItem(**asdict(r)) for r in rows]

    @app.post("/api/styles/use")
    def use_style(req: StyleUseRequest) -> dict[str, Any]:
        try:
            clean_name = normalize_style_name(req.style_name)
            bp, cfg_file = set_default_style_in_config(
                clean_name, styles_dir=cfg.director.styles_dir
            )
            cfg.director.default_style = bp.name
            return {"style": bp.model_dump(), "config_path": str(cfg_file.resolve())}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/jobs/analyze-batch", response_model=JobStatusResponse)
    def start_analyze_batch(req: AnalyzeBatchRequest) -> JobStatusResponse:
        return jobs.start_analyze_batch_job(
            demo_paths=req.demo_paths, player=req.player, rules=req.rules
        )

    @app.post("/api/jobs/record", response_model=JobStatusResponse)
    def start_record_job(req: RecordWorkspaceRequest) -> JobStatusResponse:
        try:
            return jobs.start_record_job(
                timeline_paths=req.timeline_paths,
                quit_after_record=req.quit_after_record,
                force=req.force,
                dry_run=req.dry_run,
            )
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/jobs/direct", response_model=JobStatusResponse)
    def start_direct_job(req: DirectWorkspaceRequest) -> JobStatusResponse:
        try:
            return jobs.start_direct_job(
                timeline_paths=req.timeline_paths,
                bgm_path=req.bgm_path,
                style_ref=req.style_ref,
                provider=req.provider,
                mode=req.mode,
                timeout_sec=req.timeout_sec,
                output_subdir=req.output_subdir,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/jobs/produce", response_model=JobStatusResponse)
    def start_produce_job(req: ProduceWorkspaceRequest) -> JobStatusResponse:
        try:
            return jobs.start_produce_job(
                director_plan_path=req.director_plan_path,
                timeline_paths=req.timeline_paths,
                quality_preset=req.quality_preset,
                encoder=req.encoder,
                aspect_ratio=req.aspect_ratio,
                vertical_layout=req.vertical_layout,
                snap_beats=req.snap_beats,
                bgm_shift_sec=req.bgm_shift_sec,
                beat_debug=req.beat_debug,
                dry_run=req.dry_run,
                output_mp4=req.output_mp4,
                output_subdir=req.output_subdir,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/jobs/style-import", response_model=JobStatusResponse)
    def start_style_import(req: StyleImportRequest) -> JobStatusResponse:
        return jobs.start_style_import_job(
            video_paths=req.video_paths,
            style_name=req.style_name,
            provider=req.provider,
            use_after=req.use_after,
        )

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
        try:
            return jobs.start_job(
                demo_path=req.demo_path,
                player_steamid=req.player_steamid,
                clips=req.clips,
                dry_run=req.dry_run,
                output_mp4=req.output_mp4,
            )
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/jobs/{job_id}", response_model=JobStatusResponse)
    def get_job_status(job_id: str) -> JobStatusResponse:
        status = jobs.get_job(job_id)
        if status is None:
            raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
        return status

    @app.post("/api/jobs/{job_id}/cancel", response_model=JobStatusResponse)
    def cancel_job(job_id: str) -> JobStatusResponse:
        status = jobs.cancel_job(job_id)
        if status is None:
            raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
        return status

    @app.get("/api/jobs/{job_id}/events")
    async def stream_job_events(job_id: str, request: Request) -> StreamingResponse:
        if jobs.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")

        async def event_stream() -> AsyncGenerator[str, None]:
            last_version = -1
            while True:
                if await request.is_disconnected():
                    break
                status, version, exists = jobs.get_job_if_changed(job_id, last_version)
                if not exists:
                    break
                if status is not None:
                    last_version = version
                    payload = json.dumps(status.model_dump(), ensure_ascii=False)
                    yield f"data: {payload}\n\n"
                    if status.status in ("completed", "failed"):
                        break
                await asyncio.sleep(0.25)

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    return app
