"""Unit tests for FFmpegComposer (NVENC resolution, trim, concat, crossfade)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Self

import pytest

from cutcut.composer import ffmpeg as ffmpeg_mod
from cutcut.composer.ffmpeg import (
    FFmpegComposer,
    FFmpegDiagnostics,
    probe_has_audio,
    safe_staging_path,
    sanitize_filename_token,
)
from cutcut.config import RenderConfig
from cutcut.demo.detector import detect_highlights
from cutcut.models import TimelinePlan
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


def test_probe_has_audio_and_silent_clip_crossfade_compose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing = tmp_path / "silent.mp4"
    existing.write_bytes(b"mp4")

    # Non-existent path, missing ffprobe, and non-zero rc all default safely to True
    assert probe_has_audio(tmp_path / "missing.mp4") is True

    def _raise_missing(_cmd: list[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("ffprobe not found")

    assert probe_has_audio(existing, runner=_raise_missing) is True
    assert (
        probe_has_audio(
            existing,
            runner=lambda cmd: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="bad"),
        )
        is True
    )
    assert (
        probe_has_audio(
            existing,
            runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr=""),
        )
        is True
    )
    assert (
        probe_has_audio(
            existing,
            runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="\n", stderr=""),
        )
        is False
    )

    # Mock default_ffmpeg_runner for ffprobe returning empty audio streams in compose(crossfade)
    monkeypatch.setattr(
        ffmpeg_mod,
        "default_ffmpeg_runner",
        lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )

    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips = plan.clips[:2]
    for clip in plan.clips:
        raw = tmp_path / "raw" / f"{clip.clip_id}.mp4"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_bytes(b"video-only")
        clip.recorded_path = str(raw)

    runner, executed = _make_fake_runner(" V....D libx264")
    composer = FFmpegComposer(
        RenderConfig(encoder="copy", crossfade_sec=0.25, normalize_audio=False),
        runner=runner,
    )
    _, cmds = composer.compose(plan, tmp_path / "out.mp4", work_dir=tmp_path / "trimmed")
    assert len(cmds) == 3
    assert len(executed) == 3
    for trim_cmd in cmds[:2]:
        joined = " ".join(trim_cmd)
        assert "anullsrc=channel_layout=stereo:sample_rate=48000" in joined
        assert "1:a" in trim_cmd
        assert "0:a" not in joined
        assert "-c:a" in trim_cmd and trim_cmd[trim_cmd.index("-c:a") + 1] == "aac"

    # Direct build_trim_command for 9:16 blur_pad with has_audio=False avoids 0:a?
    blur_cmd = composer.build_trim_command(
        plan.clips[0],
        Path(plan.clips[0].recorded_path or ""),
        tmp_path / "blur.mp4",
        "libx264",
        aspect_ratio="9:16",
        vertical_layout="blur_pad",
        has_audio=False,
    )
    blur_joined = " ".join(blur_cmd)
    assert "anullsrc=channel_layout=stereo:sample_rate=48000" in blur_joined
    assert "1:a" in blur_cmd
    assert "0:a" not in blur_joined


def test_compose_sanitizes_traversal_clip_ids_inside_staging(tmp_path: Path) -> None:
    assert sanitize_filename_token("../../evil") == "evil"
    assert sanitize_filename_token("../../..") == "clip"
    with pytest.raises(ValueError, match="escapes staging directory"):
        safe_staging_path(tmp_path / "stage", "../../evil.mp4")

    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips = plan.clips[:3]
    bad_ids = ["../../escape", "../escape", "../../.."]
    for clip, bad_id in zip(plan.clips, bad_ids, strict=True):
        clip.clip_id = bad_id
        clip.recorded_path = str(tmp_path / f"raw_{clip.round_num}.mp4")

    staging = tmp_path / "staging"
    composer = FFmpegComposer(RenderConfig(encoder="libx264", crossfade_sec=0.0))
    _, cmds = composer.compose(plan, tmp_path / "out.mp4", work_dir=staging, dry_run=True)

    staging_root = staging.resolve()
    trimmed_paths = [Path(c.trimmed_path or "") for c in plan.clips]
    assert len({p.name for p in trimmed_paths}) == 3
    for p, trim_cmd in zip(trimmed_paths, cmds[:3], strict=True):
        assert p.resolve().is_relative_to(staging_root)
        assert Path(trim_cmd[-1]).resolve().is_relative_to(staging_root)


def test_compose_9x16_copy_inspects_ffmpeg_once_and_fast_seeks_before_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips = plan.clips[:3]
    for i, clip in enumerate(plan.clips, start=1):
        clip.recorded_path = str(tmp_path / f"raw_{i}.mp4")
        clip.trim_start_sec = 1.5 * i

    inspect_calls = 0

    def _counting_inspect(ffmpeg_path: str = "ffmpeg", *, runner=None) -> FFmpegDiagnostics:
        nonlocal inspect_calls
        inspect_calls += 1
        return FFmpegDiagnostics(available=True, ffmpeg_path=ffmpeg_path, encoders=["h264_nvenc"])

    monkeypatch.setattr(ffmpeg_mod, "inspect_ffmpeg", _counting_inspect)

    composer = FFmpegComposer(RenderConfig(encoder="copy", crossfade_sec=0.0))
    _, cmds = composer.compose(
        plan,
        tmp_path / "out_9x16.mp4",
        work_dir=tmp_path / "stage_9x16",
        dry_run=True,
        aspect_ratio="9:16",
        vertical_layout="blur_pad",
    )

    assert inspect_calls == 1
    assert len(cmds) == 4  # 3 trims + 1 concat
    for trim_cmd in cmds[:3]:
        assert trim_cmd.index("-ss") < trim_cmd.index("-i")
        assert "h264_nvenc" in trim_cmd


def test_timeline_plan_save_json_atomic_and_preserves_existing_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])
    target = tmp_path / "timeline.json"
    saved = plan.save_json(target)
    assert saved == target
    original = target.read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.tmp"))

    def _fail_replace(_src: object, _dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", _fail_replace)
    modified = plan.model_copy(update={"map_name": "de_corrupted"})
    with pytest.raises(OSError, match="disk full"):
        modified.save_json(target)

    assert target.read_text(encoding="utf-8") == original
    assert not list(tmp_path.glob("*.tmp"))
    assert TimelinePlan.load_json(target).map_name == plan.map_name


def _make_fake_ffmpeg_zip_bytes(
    *,
    include_ffprobe: bool = True,
    ffmpeg_payload: bytes = b"MZ" + b"\x00" * 2048,
    ffprobe_payload: bytes = b"MZ" + b"\x00" * 2048,
) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ffmpeg-7.1-essentials_build/README.txt", "readme")
        zf.writestr("ffmpeg-7.1-essentials_build/bin/ffmpeg.exe", ffmpeg_payload)
        if include_ffprobe:
            zf.writestr("ffmpeg-7.1-essentials_build/bin/ffprobe.exe", ffprobe_payload)
        zf.writestr("ffmpeg-7.1-essentials_build/bin/ffplay.exe", b"MZ" + b"\x00" * 2048)
    return buf.getvalue()


class _FakeHTTPResponse:
    def __init__(self, payload: bytes, *, chunk_hook=None) -> None:
        self._data = payload
        self._pos = 0
        self._chunk_hook = chunk_hook
        self.headers = {"Content-Length": str(len(payload))}

    def read(self, size: int = -1) -> bytes:
        if self._chunk_hook is not None:
            self._chunk_hook()
        if self._pos >= len(self._data):
            return b""
        end = len(self._data) if size < 0 else min(len(self._data), self._pos + size)
        chunk = self._data[self._pos : end]
        self._pos = end
        return chunk

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_ffmpeg_bootstrap_download_extract_fallback_and_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import urllib.error

    from cutcut.composer.ffmpeg_bootstrap import (
        FFmpegDownloadCancelledError,
        activate_local_ffmpeg,
        download_and_install_ffmpeg,
        ensure_desktop_ffmpeg,
        select_local_ffmpeg_dir,
    )
    from cutcut.config import CutcutConfig

    zip_bytes = _make_fake_ffmpeg_zip_bytes()
    attempts: list[str] = []

    def flaky_opener(req, timeout=30.0):
        url = req.full_url
        attempts.append(url)
        if "primary" in url:
            raise urllib.error.URLError("primary down")
        return _FakeHTTPResponse(zip_bytes)

    verified_cmds: list[list[str]] = []

    def ok_verifier(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        verified_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 7.1", stderr="")

    progress_events: list[tuple[str, float | None]] = []
    target_dir = tmp_path / "app" / "bin"
    ff_exe, probe_exe = download_and_install_ffmpeg(
        target_dir,
        urls=(("主源", "https://primary.test/ff.zip"), ("备源", "https://backup.test/ff.zip")),
        on_progress=lambda msg, frac: progress_events.append((msg, frac)),
        opener=flaky_opener,
        verify_runner=ok_verifier,
        min_binary_bytes=64,
    )
    assert len(attempts) == 2
    assert ff_exe == target_dir.resolve() / "ffmpeg.exe"
    assert probe_exe == target_dir.resolve() / "ffprobe.exe"
    assert ff_exe.is_file() and probe_exe.is_file()
    assert not (target_dir / "ffplay.exe").exists()
    assert not list(target_dir.glob("*.part"))
    assert not list(target_dir.glob("._*"))
    assert len(verified_cmds) == 2
    assert any(frac == 1.0 for _, frac in progress_events)

    # Cancel mid-download leaves zero partial files
    cancel_ev = threading.Event()
    cancel_dir = tmp_path / "cancel_bin"

    def cancel_opener(_req, timeout=30.0):
        def _abort() -> None:
            cancel_ev.set()

        return _FakeHTTPResponse(zip_bytes, chunk_hook=_abort)

    with pytest.raises(FFmpegDownloadCancelledError):
        download_and_install_ffmpeg(
            cancel_dir,
            urls=(("主源", "https://backup.test/ff.zip"),),
            cancel_event=cancel_ev,
            opener=cancel_opener,
            verify_runner=ok_verifier,
            min_binary_bytes=64,
        )
    assert not (cancel_dir / "ffmpeg.exe").exists()
    assert not list(cancel_dir.glob("*.part"))

    # Missing ffprobe.exe in zip fails cleanly with zero temp residue
    bad_dir = tmp_path / "bad_bin"
    bad_zip = _make_fake_ffmpeg_zip_bytes(include_ffprobe=False)
    with pytest.raises(RuntimeError, match=r"ffprobe\.exe"):
        download_and_install_ffmpeg(
            bad_dir,
            urls=(("主源", "https://bad.test/ff.zip"),),
            opener=lambda _req, timeout=30.0: _FakeHTTPResponse(bad_zip),
            verify_runner=ok_verifier,
            min_binary_bytes=64,
        )
    assert not list(bad_dir.glob("*.part"))
    assert not list(bad_dir.glob("._*"))

    # ensure_desktop_ffmpeg: cancel prompt -> False without installing; confirm -> installs + PATH
    isolated_work = tmp_path / "fresh_workdir"
    isolated_work.mkdir()
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))

    assert select_local_ffmpeg_dir(isolated_work) == (isolated_work / "bin").resolve()
    assert not (isolated_work / "bin").exists()  # writability probe does not create bin/ early

    cfg = CutcutConfig(workspace_dir=str(isolated_work / "work"))
    install_calls = 0

    def stub_install(dest: Path, **_kw):
        nonlocal install_calls
        install_calls += 1
        dest.mkdir(parents=True, exist_ok=True)
        f1 = dest / "ffmpeg.exe"
        f2 = dest / "ffprobe.exe"
        f1.write_bytes(b"MZ")
        f2.write_bytes(b"MZ")
        return f1, f2

    # User declines prompt -> False, installer never called
    assert (
        ensure_desktop_ffmpeg(
            cfg,
            workdir=isolated_work,
            prompt_confirm=lambda _d: False,
            installer=stub_install,
            use_gui=False,
        )
        is False
    )
    assert install_calls == 0

    # User confirms -> installer runs once, PATH gets activated
    assert (
        ensure_desktop_ffmpeg(
            cfg,
            workdir=isolated_work,
            prompt_confirm=lambda _d: True,
            installer=stub_install,
            use_gui=False,
        )
        is True
    )
    assert install_calls == 1
    found_ff, found_probe = activate_local_ffmpeg(cfg.render, workdir=isolated_work)
    assert found_ff == (isolated_work / "bin" / "ffmpeg.exe").resolve()
    assert found_probe == (isolated_work / "bin" / "ffprobe.exe").resolve()

    # Second launch discovers installed local bin immediately without prompting
    prompt_again = False

    def fail_if_prompted(_d: Path) -> bool:
        nonlocal prompt_again
        prompt_again = True
        return False

    assert (
        ensure_desktop_ffmpeg(
            cfg,
            workdir=isolated_work,
            prompt_confirm=fail_if_prompted,
            installer=stub_install,
            use_gui=False,
        )
        is True
    )
    assert prompt_again is False
    assert install_calls == 1

    # Retry flow: first install fails, user clicks retry, second install succeeds
    retry_work = tmp_path / "retry_workdir"
    retry_work.mkdir()
    monkeypatch.setenv("PATH", "")
    attempts_retry = 0

    def fail_once_install(dest: Path, **_kw):
        nonlocal attempts_retry
        attempts_retry += 1
        if attempts_retry == 1:
            raise RuntimeError("network reset")
        return stub_install(dest)

    retry_prompts: list[str] = []
    assert (
        ensure_desktop_ffmpeg(
            CutcutConfig(workspace_dir=str(retry_work / "work")),
            workdir=retry_work,
            prompt_confirm=lambda _d: True,
            prompt_retry=lambda err: (retry_prompts.append(err) or True),
            installer=fail_once_install,
            use_gui=False,
        )
        is True
    )
    assert attempts_retry == 2
    assert len(retry_prompts) == 1 and "network reset" in retry_prompts[0]


def test_win32_progress_dialog_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes.wintypes as wintypes
    import sys
    import time

    if sys.platform != "win32":
        pytest.skip("Win32 progress dialog only runs on Windows")

    # Simulate Python <= 3.13 where ctypes.wintypes lacks HCURSOR
    monkeypatch.delattr(wintypes, "HCURSOR", raising=False)

    from cutcut.composer.ffmpeg_bootstrap import _run_with_win32_progress_dialog
    from cutcut.web.desktop import resolve_icon_path

    ff_out = tmp_path / "ffmpeg.exe"
    probe_out = tmp_path / "ffprobe.exe"

    def fast_work(on_progress, cancel_event):
        on_progress("正在连接下载源...", None)
        time.sleep(0.03)
        on_progress("正在下载 FFmpeg：50.0 / 100.0 MB (50%)", 0.5)
        time.sleep(0.03)
        on_progress("正在解压 ffmpeg.exe...", None)
        time.sleep(0.02)
        on_progress("完成", 1.0)
        assert not cancel_event.is_set()
        return ff_out, probe_out

    res = _run_with_win32_progress_dialog(
        tmp_path,
        fast_work,
        icon_path=resolve_icon_path(),
    )
    assert res == (ff_out, probe_out)
