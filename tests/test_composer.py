"""Unit tests for FFmpegComposer (NVENC resolution, trim, concat, crossfade)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from cutcut.composer.ffmpeg import FFmpegComposer
from cutcut.config import RenderConfig
from cutcut.demo.detector import detect_highlights
from tests.fixtures import build_sample_match


def _make_fake_runner(encoders_stdout: str):
    executed: list[list[str]] = []

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        executed.append(cmd)
        if "-encoders" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=encoders_stdout, stderr="")
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 7.1", stderr="")
        # Simulate producing output file (last CLI arg)
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"rendered-mp4")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return runner, executed


def test_auto_encoder_prefers_nvenc_and_falls_back_to_libx264() -> None:
    nvenc_runner, _ = _make_fake_runner(" V....D h264_nvenc NVIDIA NVENC H.264\n V....D libx264")
    composer_gpu = FFmpegComposer(
        RenderConfig(encoder="auto", ffmpeg_path="python"),
        runner=nvenc_runner,
    )
    assert composer_gpu.resolve_encoder() == "h264_nvenc"

    cpu_runner, _ = _make_fake_runner(" V....D libx264 H.264")
    composer_cpu = FFmpegComposer(
        RenderConfig(encoder="auto", ffmpeg_path="python"),
        runner=cpu_runner,
    )
    assert composer_cpu.resolve_encoder() == "libx264"


def test_compose_lossless_concat_with_nvenc(tmp_path: Path) -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips = plan.clips[:2]

    for clip in plan.clips:
        raw = tmp_path / "raw" / f"{clip.clip_id}.mp4"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_bytes(b"raw")
        clip.recorded_path = str(raw)
        clip.trim_start_sec = 2.5

    runner, executed = _make_fake_runner(" V....D h264_nvenc")
    composer = FFmpegComposer(
        RenderConfig(encoder="h264_nvenc", crossfade_sec=0.0, normalize_audio=False),
        runner=runner,
    )

    final_mp4 = tmp_path / "final" / "highlights.mp4"
    out_path, cmds = composer.compose(plan, final_mp4, work_dir=tmp_path / "trimmed")

    assert out_path == final_mp4
    assert final_mp4.exists()
    # 2 trim commands + 1 lossless concat command
    assert len(cmds) == 3
    assert "h264_nvenc" in cmds[0]
    assert "-ss" in cmds[0] and "2.500" in cmds[0]
    assert "-af" not in cmds[0]  # Native audio untouched when normalize_audio=False
    assert "-f" in cmds[2] and "concat" in cmds[2]
    assert "-c" in cmds[2] and "copy" in cmds[2]
    assert (tmp_path / "trimmed" / "concat_list.txt").exists()
    assert len(executed) == 3


def test_compose_crossfade_and_audio_normalize(tmp_path: Path) -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips = plan.clips[:2]
    for clip in plan.clips:
        clip.recorded_path = str(tmp_path / f"{clip.clip_id}.mp4")

    composer = FFmpegComposer(
        RenderConfig(encoder="libx264", crossfade_sec=0.35, normalize_audio=True),
    )
    _, cmds = composer.compose(plan, tmp_path / "out.mp4", dry_run=True)

    assert len(cmds) == 3
    assert "-af" in cmds[0]
    merge_cmd = " ".join(cmds[2])
    assert "xfade=transition=fade" in merge_cmd
    assert "acrossfade=" in merge_cmd
