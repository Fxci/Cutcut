"""Background recording & FFmpeg rendering job manager with live log streaming."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from pathlib import Path

from cutcut.composer.ffmpeg import FFmpegComposer
from cutcut.config import CutcutConfig
from cutcut.models import HighlightClip
from cutcut.recorder.base import RecorderBackend
from cutcut.recorder.cs2_obs import CS2OBSRecorder
from cutcut.web.schemas import JobStatusResponse
from cutcut.web.service import MatchTimelineService

RecorderFactory = Callable[
    [CutcutConfig, Callable[[int, int, HighlightClip, str], None]],
    RecorderBackend,
]
ComposerFactory = Callable[[CutcutConfig], FFmpegComposer]


def _default_recorder_factory(
    cfg: CutcutConfig,
    on_progress: Callable[[int, int, HighlightClip, str], None],
) -> RecorderBackend:
    return CS2OBSRecorder(cfg.cs2, cfg.obs, on_clip_progress=on_progress)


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

    def get_job(self, job_id: str) -> JobStatusResponse | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.model_copy(deep=True) if job is not None else None

    def _update(
        self,
        job_id: str,
        *,
        status: str | None = None,
        stage: str | None = None,
        progress: float | None = None,
        log: str | None = None,
        timeline_path: str | None = None,
        final_output_path: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            job = self._jobs[job_id]
            if status is not None:
                job.status = status  # type: ignore[assignment]
            if stage is not None:
                job.stage = stage
            if progress is not None:
                job.progress = round(min(1.0, max(0.0, progress)), 3)
            if log is not None:
                job.logs.append(log)
            if timeline_path is not None:
                job.timeline_path = timeline_path
            if final_output_path is not None:
                job.final_output_path = final_output_path
            if error is not None:
                job.error = error

    def start_job(
        self,
        *,
        demo_path: str,
        player_steamid: str,
        clips: list[HighlightClip],
        dry_run: bool = False,
        output_mp4: str | None = None,
    ) -> JobStatusResponse:
        job_id = uuid.uuid4().hex[:10]
        initial = JobStatusResponse(
            job_id=job_id,
            status="queued",
            stage="准备任务",
            progress=0.0,
            logs=[f"已创建{'离线演练' if dry_run else '录制与导出'}任务 ({job_id})"],
        )
        with self._lock:
            self._jobs[job_id] = initial

        worker = threading.Thread(
            target=self._run_worker,
            args=(job_id, demo_path, player_steamid, clips, dry_run, output_mp4),
            daemon=True,
        )
        worker.start()
        return initial.model_copy(deep=True)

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
            raw_dir = work_dir / "raw_clips"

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

            stage_label = "生成离线演练录制脚本" if dry_run else "启动 CS2 与 OBS 录制"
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
                else work_dir / f"{Path(plan.demo_path).stem}_highlights.mp4"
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
