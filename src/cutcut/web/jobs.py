"""Background recording & FFmpeg rendering job manager with live log streaming."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cutcut.composer.ffmpeg import (
    FFmpegComposer,
    aspect_output_path,
    resolve_aspect_dimensions,
    resolve_aspect_targets,
)
from cutcut.config import CutcutConfig, HighlightRulesConfig, normalize_output_subdir
from cutcut.demo.detector import detect_highlights
from cutcut.director.audio import analyze_audio, synthesize_click_track_wav
from cutcut.director.engine import extract_style_blueprint, generate_director_plan
from cutcut.director.models import DirectorPlan
from cutcut.director.producer import (
    DirectorProducer,
    align_plan_to_beats,
    compute_clip_beat_alignments,
)
from cutcut.director.styles import set_default_style_in_config
from cutcut.models import HighlightClip, TimelinePlan, merge_timeline_plans
from cutcut.recorder import create_recorder
from cutcut.recorder.base import RecorderBackend
from cutcut.web.schemas import JobStatusResponse
from cutcut.web.service import MatchTimelineService, require_within_roots

_MAX_STORED_JOBS = 50


class JobConflictError(RuntimeError):
    """Raised when a hardware-exclusive recording job is already active."""

_QUALITY_PRESETS: dict[str, tuple[int, int, int, int, str]] = {
    # preset: (width, height, nvenc_cq, x264_crf, audio_bitrate)
    "light": (1280, 720, 26, 24, "128k"),
    "share": (1920, 1080, 25, 23, "160k"),
    "archive": (1920, 1080, 19, 18, "256k"),
}

RecorderFactory = Callable[
    [CutcutConfig, Callable[[int, int, HighlightClip, str], None]],
    RecorderBackend,
]
ComposerFactory = Callable[[CutcutConfig], FFmpegComposer]


def _default_recorder_factory(
    cfg: CutcutConfig,
    on_progress: Callable[[int, int, HighlightClip, str], None],
) -> RecorderBackend:
    return create_recorder(cfg, on_clip_progress=on_progress)


def _default_composer_factory(cfg: CutcutConfig) -> FFmpegComposer:
    return FFmpegComposer(cfg.render)


class PipelineJobManager:
    """Runs `save -> record -> render` asynchronously for the Web UI."""

    def __init__(
        self,
        config: CutcutConfig,
        service: MatchTimelineService,
        *,
        recorder_factory: RecorderFactory = _default_recorder_factory,
        composer_factory: ComposerFactory = _default_composer_factory,
    ) -> None:
        self.config = config
        self.service = service
        self._recorder_factory = recorder_factory
        self._composer_factory = composer_factory
        self._lock = threading.Lock()
        self._jobs: dict[str, JobStatusResponse] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._versions: dict[str, int] = {}
        self._recording_jobs: set[str] = set()

    def get_job(self, job_id: str) -> JobStatusResponse | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.model_copy(deep=True) if job is not None else None

    def get_job_if_changed(
        self,
        job_id: str,
        last_version: int,
    ) -> tuple[JobStatusResponse | None, int, bool]:
        """Return `(status_or_none, version, exists)` without copying when unchanged."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None, last_version, False
            version = self._versions.get(job_id, 0)
            if version == last_version:
                return None, version, True
            return job.model_copy(deep=True), version, True

    def cancel_job(self, job_id: str) -> JobStatusResponse | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            ev = self._cancel_events.get(job_id)
            if ev is not None and job.status in ("queued", "running"):
                ev.set()
                job.stage = "正在手动终止进程..."
                job.logs.append("用户已触发手动终止进程，正在结束子进程树...")
                self._versions[job_id] = self._versions.get(job_id, 0) + 1
            return job.model_copy(deep=True)

    def _prune_finished_jobs_locked(self) -> None:
        if len(self._jobs) <= _MAX_STORED_JOBS:
            return
        for jid in list(self._jobs.keys()):
            if len(self._jobs) <= _MAX_STORED_JOBS:
                break
            if self._jobs[jid].status in ("completed", "failed"):
                self._jobs.pop(jid, None)
                self._cancel_events.pop(jid, None)
                self._versions.pop(jid, None)
                self._recording_jobs.discard(jid)

    def _update(
        self,
        job_id: str,
        *,
        status: str | None = None,
        stage: str | None = None,
        progress: float | None = None,
        log: str | None = None,
        timeline_path: str | None = None,
        director_plan_path: str | None = None,
        final_output_path: str | None = None,
        result_data: dict[str, Any] | None = None,
        soft_timed_out: bool | None = None,
        can_cancel: bool | None = None,
        latest_output: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            job = self._jobs[job_id]
            if status is not None:
                job.status = status  # type: ignore[assignment]
                if status in ("completed", "failed"):
                    self._recording_jobs.discard(job_id)
            if stage is not None:
                job.stage = stage
            if progress is not None:
                job.progress = round(min(1.0, max(0.0, progress)), 3)
            if log is not None:
                job.logs.append(log)
                if len(job.logs) > 200:
                    job.logs = job.logs[-200:]
            if timeline_path is not None:
                job.timeline_path = timeline_path
            if director_plan_path is not None:
                job.director_plan_path = director_plan_path
            if final_output_path is not None:
                job.final_output_path = final_output_path
            if result_data is not None:
                job.result_data = result_data
            if soft_timed_out is not None:
                job.soft_timed_out = soft_timed_out
            if can_cancel is not None:
                job.can_cancel = can_cancel
            if latest_output is not None:
                job.latest_output = latest_output
            if error is not None:
                job.error = error
            self._versions[job_id] = self._versions.get(job_id, 0) + 1

    def _spawn(
        self,
        label: str,
        target: Callable[..., None],
        *args: Any,
        exclusive_recording: bool = False,
    ) -> JobStatusResponse:
        job_id = uuid.uuid4().hex[:10]
        initial = JobStatusResponse(
            job_id=job_id,
            status="queued",
            stage="准备任务",
            progress=0.0,
            logs=[f"已创建{label}任务 ({job_id})"],
        )
        with self._lock:
            if exclusive_recording:
                active_rec = next(
                    (
                        jid
                        for jid in self._recording_jobs
                        if (j := self._jobs.get(jid)) is not None
                        and j.status in ("queued", "running")
                    ),
                    None,
                )
                if active_rec is not None:
                    raise JobConflictError(
                        f"已有录制任务 ({active_rec}) 正在占用 CS2/录屏设备，"
                        "请等待完成或手动终止后再启动新录制。"
                    )
                self._recording_jobs.add(job_id)
            self._jobs[job_id] = initial
            self._cancel_events[job_id] = threading.Event()
            self._versions[job_id] = 1
            self._prune_finished_jobs_locked()
        worker = threading.Thread(target=target, args=(job_id, *args), daemon=True)
        worker.start()
        return initial.model_copy(deep=True)

    def start_job(
        self,
        *,
        demo_path: str,
        player_steamid: str,
        clips: list[HighlightClip],
        dry_run: bool = False,
        output_mp4: str | None = None,
    ) -> JobStatusResponse:
        validated_output = (
            str(
                require_within_roots(
                    Path(output_mp4),
                    (Path(self.config.output_dir), Path(self.config.workspace_dir)),
                    label="output_mp4",
                )
            )
            if output_mp4
            else None
        )
        return self._spawn(
            "离线演练" if dry_run else "录制与导出",
            self._run_worker,
            demo_path,
            player_steamid,
            clips,
            dry_run,
            validated_output,
            exclusive_recording=not dry_run,
        )

    def _run_worker(
        self,
        job_id: str,
        demo_path: str,
        player_steamid: str,
        clips: list[HighlightClip],
        dry_run: bool,
        output_mp4: str | None,
    ) -> None:
        try:
            self._update(job_id, status="running", stage="保存时间轴", progress=0.05)
            match = self.service.get_match(demo_path)
            saved_path, plan = self.service.save_timeline(match, player_steamid, clips)

            selected = plan.selected_clips
            if not selected:
                raise ValueError("当前没有已启用的剪辑片段，请至少勾选 1 段后再导出。")

            self._update(
                job_id,
                timeline_path=str(saved_path.resolve()),
                progress=0.1,
                log=(
                    f"已保存时间轴 ({len(selected)} 段，"
                    f"共 {plan.total_selected_duration_sec:.1f}s): {saved_path}"
                ),
            )

            work_dir = saved_path.parent
            raw_dir = self.config.clip_video_dir(match.demo_path)

            def _on_clip_progress(
                idx: int,
                total: int,
                clip: HighlightClip,
                stage_name: str,
            ) -> None:
                step_offset = 1.0 if stage_name in ("done", "dry-run") else 0.4
                ratio = 0.1 + 0.65 * ((idx - 1 + step_offset) / max(total, 1))
                self._update(
                    job_id,
                    stage=f"录制中 [{idx}/{total}] {clip.title}",
                    progress=ratio,
                    log=f"[{idx}/{total}] {clip.title} -> {stage_name}",
                )

            record_label = (
                "启动 CS2 + OBS 录制"
                if self.config.recorder.backend == "obs"
                else "启动 CS2 原生录制"
            )
            stage_label = "生成离线演练录制脚本" if dry_run else record_label
            stage_log = (
                "阶段 2/3：生成离线演练脚本..."
                if dry_run
                else "阶段 2/3：开始录制选中片段..."
            )
            self._update(job_id, stage=stage_label, log=stage_log)
            recorder = self._recorder_factory(self.config, _on_clip_progress)
            plan = recorder.record_plan(plan, raw_dir, dry_run=dry_run)
            plan.save_json(saved_path)

            final_path = (
                Path(output_mp4)
                if output_mp4
                else self.config.final_video_path(Path(plan.demo_path).stem, "_highlights.mp4")
            )
            self._update(
                job_id,
                stage="FFmpeg NVENC 合成导出" if not dry_run else "生成 FFmpeg 演练命令",
                progress=0.82,
                log="阶段 3/3：开始 FFmpeg 精确裁剪与拼接...",
            )
            composer = self._composer_factory(self.config)
            out_file, commands = composer.compose(
                plan,
                final_path,
                work_dir=work_dir / "trimmed",
                dry_run=dry_run,
            )
            plan.save_json(saved_path)

            if dry_run:
                script_file = raw_dir / "recording_dry_run.txt"
                self._update(
                    job_id,
                    status="completed",
                    stage="离线演练完成",
                    progress=1.0,
                    final_output_path=str(out_file.resolve()),
                    log=(
                        f"演练完成！共规划 {len(commands)} 条 FFmpeg 命令，"
                        f"录制脚本已写入 {script_file}"
                    ),
                )
            else:
                self._update(
                    job_id,
                    status="completed",
                    stage="导出完成",
                    progress=1.0,
                    final_output_path=str(out_file.resolve()),
                    log=f"高光集锦导出成功: {out_file.resolve()}",
                )
        except Exception as exc:
            self._update(
                job_id,
                status="failed",
                stage="执行失败",
                error=str(exc),
                log=f"[ERROR] {exc}",
            )

    def start_analyze_batch_job(
        self,
        *,
        demo_paths: list[str],
        player: str,
        rules: HighlightRulesConfig | None = None,
    ) -> JobStatusResponse:
        return self._spawn(
            "多局解析",
            self._run_analyze_batch_worker,
            demo_paths,
            player,
            rules,
        )

    def _run_analyze_batch_worker(
        self,
        job_id: str,
        demo_paths: list[str],
        player: str,
        rules: HighlightRulesConfig | None,
    ) -> None:
        try:
            if not demo_paths:
                raise ValueError("请至少选择 1 个 .dem 文件。")
            active_rules = rules or self.config.highlight
            saved_timelines: list[str] = []
            total = len(demo_paths)
            for idx, dp in enumerate(demo_paths, start=1):
                self._update(
                    job_id,
                    status="running",
                    stage=f"解析对局 [{idx}/{total}] {Path(dp).name}",
                    progress=(idx - 0.5) / total,
                    log=f"[{idx}/{total}] 正在解析 {dp} (玩家: {player})...",
                )
                match = self.service.get_match(dp)
                plan = detect_highlights(
                    match,
                    rules=active_rules,
                    players_filter=[player] if player.strip() else None,
                )
                tl_path = plan.save_json(self.service.default_timeline_path(match.demo_path))
                saved_timelines.append(str(tl_path.resolve()))
                self._update(
                    job_id,
                    progress=idx / total,
                    log=f"已保存 {tl_path.name}（{len(plan.selected_clips)} 段高光）",
                )

            # Keep per-match timelines under work/<demo>/ without spawning work/compilation_*
            # directories until the user explicitly starts a multi-match direct or render job.
            primary_tl = saved_timelines[0]
            self._update(
                job_id,
                status="completed",
                stage="解析完成",
                progress=1.0,
                timeline_path=primary_tl,
                result_data={"timeline_paths": saved_timelines},
                log=f"全部 {total} 局解析完成。",
            )
        except Exception as exc:
            self._update(
                job_id,
                status="failed",
                stage="解析失败",
                error=str(exc),
                log=f"[ERROR] {exc}",
            )

    def start_record_job(
        self,
        *,
        timeline_paths: list[str],
        quit_after_record: bool | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> JobStatusResponse:
        work_and_out = (Path(self.config.workspace_dir), Path(self.config.output_dir))
        validated_timelines = [
            str(require_within_roots(Path(tl), work_and_out, label="timeline_paths"))
            for tl in timeline_paths
        ]
        rec_title = (
            "CS2+OBS 自动录制"
            if self.config.recorder.backend == "obs"
            else "CS2 原生自动录制"
        )
        return self._spawn(
            "离线演练录制" if dry_run else rec_title,
            self._run_record_worker,
            validated_timelines,
            quit_after_record,
            force,
            dry_run,
            exclusive_recording=not dry_run,
        )

    def _run_record_worker(
        self,
        job_id: str,
        timeline_paths: list[str],
        quit_after_record: bool | None,
        force: bool,
        dry_run: bool,
    ) -> None:
        try:
            if not timeline_paths:
                raise ValueError("未指定需要录制的 timeline.json。")
            cfg = self.config.model_copy(deep=True)
            if quit_after_record is not None:
                cfg.cs2.quit_after_record = quit_after_record

            # Expand any merged compilation timeline into per-demo recording batches
            batches: list[tuple[TimelinePlan, Path, Path, Path | None]] = []
            for raw_tl in timeline_paths:
                tl_path = Path(raw_tl).resolve()
                plan = TimelinePlan.load_json(tl_path)
                if len(plan.source_demos) > 1:
                    for m_idx, src_demo in enumerate(plan.source_demos, start=1):
                        # Keep unselected clips in sub_plan so clipNN.mp4 slot indices stay stable.
                        sub_clips = [
                            c.model_copy(deep=True)
                            for c in plan.clips
                            if c.source_match_index == m_idx
                        ]
                        if not any(c.selected for c in sub_clips):
                            continue
                        sub_map = (
                            plan.source_maps[m_idx - 1]
                            if m_idx - 1 < len(plan.source_maps)
                            else sub_clips[0].source_map_name or plan.map_name
                        )
                        sub_plan = TimelinePlan(
                            game=plan.game,
                            demo_path=src_demo,
                            map_name=sub_map,
                            tickrate=plan.tickrate,
                            target_players=plan.target_players,
                            clips=sub_clips,
                        )
                        sub_work_dir = self.config.project_work_dir(Path(src_demo).stem)
                        batches.append(
                            (sub_plan, self.config.clip_video_dir(src_demo), tl_path, sub_work_dir)
                        )
                else:
                    batches.append(
                        (plan, self.config.clip_video_dir(plan.demo_path), tl_path, None)
                    )

            if not batches:
                raise ValueError("当前没有已选中的高光片段可供录制。")

            total_batches = len(batches)
            last_tl = str(Path(timeline_paths[0]).resolve())
            recorded_by_tl: dict[
                Path, dict[str, tuple[str, float, tuple[int, int] | None]]
            ] = {}

            for b_idx, (sub_plan, raw_dir, parent_tl, _sub_dir) in enumerate(batches, start=1):

                def _on_progress(
                    idx: int,
                    total: int,
                    clip: HighlightClip,
                    stage_name: str,
                    *,
                    _b_idx: int = b_idx,
                ) -> None:
                    base = (_b_idx - 1) / total_batches
                    span = 1.0 / total_batches
                    is_fin = stage_name in ("done", "dry-run", "skipped")
                    frac = (idx if is_fin else idx - 0.5) / max(total, 1)
                    self._update(
                        job_id,
                        status="running",
                        stage=f"录制 [{_b_idx}/{total_batches}] {idx}/{total} {clip.title}",
                        progress=base + span * frac,
                        log=f"[对局 {_b_idx}/{total_batches}] {clip.clip_id} -> {stage_name}",
                    )

                def _persist_clip(
                    updated_plan: TimelinePlan,
                    clip: HighlightClip,
                    *,
                    _parent_tl: Path = parent_tl,
                    _indiv_dir: Path | None = _sub_dir,
                ) -> None:
                    # Flush progress immediately after each clip so interruptions never lose work.
                    if len(updated_plan.source_demos) <= 1 and _indiv_dir is None:
                        updated_plan.save_json(_parent_tl)
                        return
                    if not clip.recorded_path:
                        return
                    if _parent_tl.exists():
                        p_plan = TimelinePlan.load_json(_parent_tl)
                        for pc in p_plan.clips:
                            if pc.clip_id == clip.clip_id:
                                pc.recorded_path = clip.recorded_path
                                pc.trim_start_sec = clip.trim_start_sec
                                pc.recorded_tick_range = clip.recorded_tick_range
                        p_plan.save_json(_parent_tl)
                    if _indiv_dir is not None:
                        indiv_tl = _indiv_dir / "timeline.json"
                        if indiv_tl.exists():
                            i_plan = TimelinePlan.load_json(indiv_tl)
                            for ic in i_plan.clips:
                                if (ic.start_tick, ic.end_tick) == (
                                    clip.start_tick,
                                    clip.end_tick,
                                ):
                                    ic.recorded_path = clip.recorded_path
                                    ic.trim_start_sec = clip.trim_start_sec
                                    ic.recorded_tick_range = clip.recorded_tick_range
                            i_plan.save_json(indiv_tl)

                recorder = self._recorder_factory(cfg, _on_progress)
                updated = recorder.record_plan(
                    sub_plan,
                    raw_dir,
                    dry_run=dry_run,
                    force=force,
                    on_clip_saved=None if dry_run else _persist_clip,
                )
                if len(updated.source_demos) <= 1 and _sub_dir is None:
                    updated.save_json(parent_tl)
                else:
                    mapping = recorded_by_tl.setdefault(parent_tl, {})
                    tick_map: dict[
                        tuple[int, int], tuple[str, float, tuple[int, int] | None]
                    ] = {}
                    for c in updated.selected_clips:
                        if c.recorded_path:
                            rec_val = (
                                c.recorded_path,
                                c.trim_start_sec,
                                c.recorded_tick_range,
                            )
                            mapping[c.clip_id] = rec_val
                            tick_map[(c.start_tick, c.end_tick)] = rec_val
                    if _sub_dir is not None and tick_map:
                        indiv_tl = _sub_dir / "timeline.json"
                        if indiv_tl.exists():
                            indiv_plan = TimelinePlan.load_json(indiv_tl)
                            for ic in indiv_plan.clips:
                                rec = tick_map.get((ic.start_tick, ic.end_tick))
                                if rec is not None:
                                    (
                                        ic.recorded_path,
                                        ic.trim_start_sec,
                                        ic.recorded_tick_range,
                                    ) = rec
                            indiv_plan.save_json(indiv_tl)
                last_tl = str(parent_tl)

            for parent_tl, mapping in recorded_by_tl.items():
                parent_plan = TimelinePlan.load_json(parent_tl)
                for c in parent_plan.clips:
                    if c.clip_id in mapping:
                        (
                            c.recorded_path,
                            c.trim_start_sec,
                            c.recorded_tick_range,
                        ) = mapping[c.clip_id]
                parent_plan.save_json(parent_tl)

            self._update(
                job_id,
                status="completed",
                stage="录制完成",
                progress=1.0,
                timeline_path=last_tl,
                log="全部选中高光录制完成。",
            )
        except Exception as exc:
            self._update(
                job_id,
                status="failed",
                stage="录制失败",
                error=str(exc),
                log=f"[ERROR] {exc}",
            )

    def start_direct_job(
        self,
        *,
        timeline_paths: list[str],
        bgm_path: str | None = None,
        style_ref: str | None = None,
        provider: str | None = None,
        mode: str | None = None,
        timeout_sec: int | None = None,
        output_subdir: str | None = None,
    ) -> JobStatusResponse:
        clean_subdir = normalize_output_subdir(output_subdir)
        work_and_out = (Path(self.config.workspace_dir), Path(self.config.output_dir))
        validated_timelines = [
            str(require_within_roots(Path(tl), work_and_out, label="timeline_paths"))
            for tl in timeline_paths
        ]
        eff_style_ref = style_ref or self.config.director.default_style
        eff_provider = provider or self.config.director.provider
        eff_mode = mode or self.config.director.mode
        eff_timeout_sec = (
            timeout_sec if timeout_sec is not None else self.config.director.timeout_sec
        )
        return self._spawn(
            f"AI 导演编排 ({eff_provider}/{eff_mode})",
            self._run_direct_worker,
            validated_timelines,
            bgm_path,
            eff_style_ref,
            eff_provider,
            eff_mode,
            eff_timeout_sec,
            clean_subdir,
        )

    def _run_direct_worker(
        self,
        job_id: str,
        timeline_paths: list[str],
        bgm_path: str | None,
        style_ref: str,
        provider: str,
        mode: str,
        timeout_sec: int,
        output_subdir: str | None,
    ) -> None:
        try:
            self._update(job_id, status="running", stage="合并对局时间轴", progress=0.1)
            timeline, resolved = merge_timeline_plans(timeline_paths)
            is_multi = len(resolved) > 1
            project_name = timeline.demo_path if is_multi else Path(timeline.demo_path).stem
            work_dir = (
                self.config.project_work_dir(project_name).resolve()
                if is_multi
                else resolved[0].parent
            )
            work_dir.mkdir(parents=True, exist_ok=True)
            tl_path = timeline.save_json(work_dir / "timeline.json") if is_multi else resolved[0]

            cancel_ev = self._cancel_events.get(job_id)
            live_tail: list[str] = []

            def _on_live_line(line: str) -> None:
                live_tail.append(line)
                if len(live_tail) > 40:
                    del live_tail[:-40]
                self._update(
                    job_id,
                    log=line,
                    latest_output="\n".join(live_tail[-25:]),
                )

            def _on_soft_timeout(elapsed: float, tail: str) -> None:
                self._update(
                    job_id,
                    stage=f"已超过 {timeout_sec}s（进程仍在运行，可继续等待或手动终止）",
                    soft_timed_out=True,
                    can_cancel=True,
                    latest_output=tail or "\n".join(live_tail[-25:]),
                    log=(
                        f"[提示] {provider} 已运行 {int(elapsed)}s（超过 {timeout_sec}s 提醒线），"
                        "未强行杀死进程；请在弹窗确认后按需继续等待或手动终止。"
                    ),
                )

            self._update(
                job_id,
                stage=f"AI 导演规划中 ({provider} · {mode} · 风格 {style_ref})",
                progress=0.35,
                timeline_path=str(tl_path.resolve()),
                can_cancel=True,
                log=(
                    f"已合并 {len(resolved)} 局（{len(timeline.selected_clips)} 段），"
                    f"开始调用 {provider}..."
                ),
            )
            plan, kit_dir = generate_director_plan(
                timeline,
                self.config,
                timeline_path=tl_path,
                bgm_path=bgm_path or None,
                style_ref=style_ref,
                provider=provider,  # type: ignore[arg-type]
                mode=mode,  # type: ignore[arg-type]
                timeout_sec=timeout_sec,
                work_dir=work_dir,
                soft_timeout=True,
                on_output_line=_on_live_line,
                on_soft_timeout=_on_soft_timeout,
                cancel_event=cancel_ev,
            )
            target_plan_path = self.config.director_plan_path(project_name, subdir=output_subdir)
            saved_plan = plan.save_json(target_plan_path)
            self._update(
                job_id,
                status="completed",
                stage="导演方案生成完成",
                progress=1.0,
                timeline_path=str(tl_path.resolve()),
                director_plan_path=str(saved_plan.resolve()),
                soft_timed_out=False,
                can_cancel=False,
                result_data={"manual_kit_dir": str(kit_dir.resolve()) if kit_dir else None},
                log=f"导演方案已保存：{saved_plan.resolve()}（保留 {len(plan.active_clips)} 段）",
            )
        except Exception as exc:
            self._update(
                job_id,
                status="failed",
                stage="已手动终止" if "手动终止" in str(exc) else "导演编排失败",
                soft_timed_out=False,
                can_cancel=False,
                error=str(exc),
                log=f"[ERROR] {exc}",
            )

    def start_produce_job(
        self,
        *,
        director_plan_path: str | None = None,
        timeline_paths: list[str] | None = None,
        quality_preset: str = "share",
        encoder: str | None = None,
        aspect_ratio: str | None = None,
        vertical_layout: str | None = None,
        snap_beats: bool = True,
        bgm_shift_sec: float = 0.0,
        beat_debug: bool = False,
        dry_run: bool = False,
        output_mp4: str | None = None,
        output_subdir: str | None = None,
    ) -> JobStatusResponse:
        clean_subdir = normalize_output_subdir(output_subdir)
        eff_encoder = encoder or self.config.render.encoder
        eff_aspect_ratio = aspect_ratio or self.config.render.aspect_ratio
        eff_vertical_layout = vertical_layout or self.config.render.vertical_layout
        resolve_aspect_targets(eff_aspect_ratio)
        if eff_vertical_layout not in ("blur_pad", "crop"):
            raise ValueError(f"无效的竖屏构图模式: {eff_vertical_layout}")

        out_and_work = (Path(self.config.output_dir), Path(self.config.workspace_dir))
        work_and_out = (Path(self.config.workspace_dir), Path(self.config.output_dir))
        validated_plan = (
            str(
                require_within_roots(
                    Path(director_plan_path), out_and_work, label="director_plan_path"
                )
            )
            if director_plan_path
            else None
        )
        validated_output = (
            str(require_within_roots(Path(output_mp4), out_and_work, label="output_mp4"))
            if output_mp4
            else None
        )
        validated_timelines = [
            str(require_within_roots(Path(tl), work_and_out, label="timeline_paths"))
            for tl in (timeline_paths or [])
        ]
        return self._spawn(
            "演练导出" if dry_run else ("节拍核验渲染" if beat_debug else "压制导出"),
            self._run_produce_worker,
            validated_plan,
            validated_timelines,
            quality_preset,
            eff_encoder,
            eff_aspect_ratio,
            eff_vertical_layout,
            snap_beats,
            bgm_shift_sec,
            beat_debug,
            dry_run,
            validated_output,
            clean_subdir,
        )

    def _run_produce_worker(
        self,
        job_id: str,
        director_plan_path: str | None,
        timeline_paths: list[str],
        quality_preset: str,
        encoder: str,
        aspect_ratio: str,
        vertical_layout: str,
        snap_beats: bool,
        bgm_shift_sec: float,
        beat_debug: bool,
        dry_run: bool,
        output_mp4: str | None,
        output_subdir: str | None,
    ) -> None:
        try:
            width, height, cq, crf, audio_br = _QUALITY_PRESETS.get(
                quality_preset, _QUALITY_PRESETS["share"]
            )
            aspect_targets = resolve_aspect_targets(aspect_ratio)
            render_cfg = self.config.render.model_copy(
                update={
                    "encoder": encoder,
                    "cq": cq,
                    "crf": crf,
                    "audio_bitrate": audio_br,
                    "aspect_ratio": aspect_ratio,
                    "vertical_layout": vertical_layout,
                }
            )
            aspect_desc = "16:9 + 9:16 双格式" if aspect_ratio == "both" else aspect_ratio
            self._update(
                job_id,
                status="running",
                stage="准备渲染任务",
                progress=0.1,
                log=(
                    f"编码参数: {encoder} · {aspect_desc} "
                    f"(竖屏={vertical_layout}) · cq={cq} · 音频 {audio_br}"
                ),
            )

            # Native timeline direct render when no director_plan_path is given
            if not director_plan_path:
                timeline, resolved = merge_timeline_plans(timeline_paths)
                is_multi = len(resolved) > 1
                project_name = timeline.demo_path if is_multi else Path(timeline.demo_path).stem
                stage_base = (
                    self.config.project_work_dir(project_name).resolve()
                    if is_multi
                    else resolved[0].parent
                )
                base_target = (
                    Path(output_mp4)
                    if output_mp4
                    else self.config.final_video_path(
                        project_name, "_highlights.mp4", subdir=output_subdir
                    )
                )
                composer = FFmpegComposer(render_cfg)
                out_files: list[Path] = []
                all_cmds: list[list[str]] = []
                for idx_a, target_aspect in enumerate(aspect_targets, start=1):
                    out_w, out_h = resolve_aspect_dimensions(
                        target_aspect, base_width=width, base_height=height
                    )
                    target = aspect_output_path(base_target, target_aspect)
                    trim_dir = stage_base / (
                        "trimmed_9x16" if target_aspect == "9:16" else "trimmed"
                    )
                    self._update(
                        job_id,
                        stage=f"原生导出 {target_aspect} ({out_w}x{out_h})",
                        progress=0.2 + 0.7 * ((idx_a - 1) / len(aspect_targets)),
                    )
                    out_file, cmds = composer.compose(
                        timeline,
                        target,
                        work_dir=trim_dir,
                        dry_run=dry_run,
                        aspect_ratio=target_aspect,
                        vertical_layout=vertical_layout,  # type: ignore[arg-type]
                        width=out_w,
                        height=out_h,
                    )
                    out_files.append(out_file)
                    all_cmds.extend(cmds)

                out_strs = [str(p.resolve()) for p in out_files]
                self._update(
                    job_id,
                    status="completed",
                    stage="原生导出完成",
                    progress=1.0,
                    final_output_path=out_strs[0],
                    result_data={"output_paths": out_strs, "aspect_ratio": aspect_ratio},
                    log=(
                        f"{'演练完成' if dry_run else '导出完成'}"
                        f"（{len(all_cmds)} 条命令）: {' | '.join(out_strs)}"
                    ),
                )
                return

            plan_path = Path(director_plan_path).resolve()
            plan = DirectorPlan.load_json(plan_path)
            if bgm_shift_sec != 0.0:
                plan.bgm_start_offset_sec = round(
                    max(0.0, plan.bgm_start_offset_sec + bgm_shift_sec), 3
                )

            fps = render_cfg.fps or 60
            project_name = Path(plan.demo_path).stem
            out_root = Path(self.config.output_dir).resolve()
            inferred_subdir = output_subdir
            if (
                inferred_subdir is None
                and plan_path.parent != out_root
                and plan_path.parent.parent == out_root
            ):
                inferred_subdir = plan_path.parent.name

            tl_parent = (
                Path(plan.timeline_path).resolve().parent
                if plan.timeline_path and Path(plan.timeline_path).exists()
                else None
            )
            stage_name = (
                f"director_stage_{inferred_subdir}" if inferred_subdir else "director_stage"
            )
            if tl_parent is not None and tl_parent != out_root and tl_parent.parent != out_root:
                work_dir = tl_parent / stage_name
            else:
                work_dir = self.config.project_work_dir(project_name) / stage_name
            bgm_analysis = None
            if (snap_beats or beat_debug) and plan.bgm_path and plan.bgm_volume > 0.0:
                bgm_file = Path(plan.bgm_path)
                if bgm_file.exists():
                    self._update(job_id, stage="分析 BGM 节拍与重拍", progress=0.25)
                    try:
                        bgm_analysis = analyze_audio(bgm_file, ffmpeg_path=render_cfg.ffmpeg_path)
                        self._update(
                            job_id,
                            log=(
                                f"BGM 分析完成: BPM={bgm_analysis.bpm} · "
                                f"Drop={bgm_analysis.drop_sec}s"
                            ),
                        )
                    except Exception as exc:
                        if snap_beats and not dry_run:
                            raise
                        self._update(job_id, log=f"[提示] 跳过节拍重分析: {exc}")

            if snap_beats and bgm_analysis is not None and bgm_analysis.beats_sec:
                alignments = align_plan_to_beats(
                    plan,
                    bgm_analysis.beats_sec,
                    fps=fps,
                    strong_beats_sec=bgm_analysis.strong_beats_sec,
                )
            else:
                alignments = compute_clip_beat_alignments(
                    plan,
                    fps=fps,
                    beats_sec=bgm_analysis.beats_sec if bgm_analysis else None,
                )

            click_wav: Path | None = None
            if beat_debug and bgm_analysis is not None and bgm_analysis.beats_sec:
                last_end = (
                    alignments[-1].start_sec + alignments[-1].output_duration_sec
                    if alignments
                    else 0.0
                )
                outro_dur = plan.outro.duration_sec if plan.outro.enabled else 0.0
                est_total = last_end + outro_dur + 2.0
                click_wav = synthesize_click_track_wav(
                    work_dir / "beat_debug_clicks.wav",
                    duration_sec=max(1.0, est_total),
                    beats_sec=bgm_analysis.beats_sec,
                    strong_beats_sec=bgm_analysis.strong_beats_sec,
                    offset_sec=plan.bgm_start_offset_sec,
                )

            suffix = "_beat_debug.mp4" if beat_debug else "_fragmovie.mp4"
            base_mp4 = (
                Path(output_mp4)
                if output_mp4
                else self.config.final_video_path(project_name, suffix, subdir=inferred_subdir)
            )
            out_files: list[Path] = []
            all_cmds: list[list[str]] = []
            for idx_a, target_aspect in enumerate(aspect_targets, start=1):
                out_w, out_h = resolve_aspect_dimensions(
                    target_aspect, base_width=width, base_height=height
                )
                target_mp4 = aspect_output_path(base_mp4, target_aspect)
                stage_dir = (
                    work_dir.with_name(f"{work_dir.name}_9x16")
                    if target_aspect == "9:16"
                    else work_dir
                )
                self._update(
                    job_id,
                    stage=(
                        f"FFmpeg 渲染 {target_aspect} ({out_w}x{out_h})"
                        if not dry_run
                        else f"生成 {target_aspect} 渲染演练命令"
                    ),
                    progress=0.45 + 0.5 * ((idx_a - 1) / len(aspect_targets)),
                    director_plan_path=str(plan_path),
                    log=f"开始渲染 {target_aspect} ({out_w}x{out_h}) -> {target_mp4}",
                )
                producer = DirectorProducer(
                    render_cfg,
                    width=out_w,
                    height=out_h,
                    aspect_ratio=target_aspect,
                    vertical_layout=vertical_layout,  # type: ignore[arg-type]
                )
                out_file, cmds = producer.produce(
                    plan,
                    target_mp4,
                    work_dir=stage_dir,
                    dry_run=dry_run,
                    click_track_path=click_wav,
                )
                out_files.append(out_file)
                all_cmds.extend(cmds)

            if out_files:
                # Preserve the primary 16:9 deliverable path when rendering dual aspect ("both").
                plan.final_output_path = str(out_files[0])
            if not beat_debug and bgm_shift_sec == 0.0:
                plan.save_json(plan_path)
            out_strs = [str(p.resolve()) for p in out_files]
            self._update(
                job_id,
                status="completed",
                stage="导出完成" if not dry_run else "演练完成",
                progress=1.0,
                director_plan_path=str(plan_path),
                final_output_path=out_strs[0],
                result_data={"output_paths": out_strs, "aspect_ratio": aspect_ratio},
                log=(
                    f"{'演练规划' if dry_run else '成品已导出'}"
                    f"（共 {len(all_cmds)} 条 FFmpeg 命令）: {' | '.join(out_strs)}"
                ),
            )
        except Exception as exc:
            self._update(
                job_id,
                status="failed",
                stage="导出失败",
                error=str(exc),
                log=f"[ERROR] {exc}",
            )

    def start_style_import_job(
        self,
        *,
        video_paths: list[str],
        style_name: str,
        provider: str = "local",
        use_after: bool = False,
    ) -> JobStatusResponse:
        return self._spawn(
            f"风格提取 ({style_name})",
            self._run_style_import_worker,
            video_paths,
            style_name,
            provider,
            use_after,
        )

    def _run_style_import_worker(
        self,
        job_id: str,
        video_paths: list[str],
        style_name: str,
        provider: str,
        use_after: bool,
    ) -> None:
        try:
            self._update(
                job_id,
                status="running",
                stage=f"正在分析参考视频并提炼 `{style_name}`",
                progress=0.3,
                log=f"参考源: {', '.join(video_paths)}",
            )
            bp, saved, _ = extract_style_blueprint(
                video_paths,
                style_name,
                self.config,
                provider=provider,  # type: ignore[arg-type]
            )
            if use_after:
                set_default_style_in_config(bp.name, styles_dir=self.config.director.styles_dir)
            self._update(
                job_id,
                status="completed",
                stage="风格提取完成",
                progress=1.0,
                result_data={"style_name": bp.name, "style_path": str(saved.resolve())},
                log=f"风格 `{bp.name}` 已写入 {saved.resolve()}",
            )
        except Exception as exc:
            self._update(
                job_id,
                status="failed",
                stage="风格提取失败",
                error=str(exc),
                log=f"[ERROR] {exc}",
            )
