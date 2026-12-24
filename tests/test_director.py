"""Offline tests for Cutcut v2A AI Director (audio beats, WSL2 bridge, engine, producer, CLI)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np
from typer.testing import CliRunner

import cutcut.cli as cli_module
from cutcut.config import CutcutConfig, DirectorConfig, RenderConfig
from cutcut.demo.detector import detect_highlights
from cutcut.director.audio import analyze_waveform, detect_scene_cuts
from cutcut.director.bridge import (
    CLIRuntime,
    build_bridge_command,
    extract_json_payload,
    resolve_cli_runtime,
    win_to_wsl_path,
)
from cutcut.director.engine import extract_style_blueprint, generate_director_plan
from cutcut.director.models import AudioAnalysis, DirectorPlan, ShotCutSummary
from cutcut.director.producer import DirectorProducer, render_title_card_png
from tests.fixtures import build_sample_match


def test_analyze_waveform_detects_bpm_beats_and_energy_drop() -> None:
    sr = 22050
    dur = 20.0
    n = int(sr * dur)
    samples = np.zeros(n, dtype=np.float32)

    # Synthesize a crisp 128 BPM kick track with an energy Drop at t=10s
    beat_interval = 60.0 / 128.0
    t = 0.0
    while t < dur - 0.1:
        idx = int(t * sr)
        amp = 0.9 if t >= 10.0 else 0.22
        click_len = min(800, n - idx)
        env = np.exp(-np.linspace(0, 8, click_len, dtype=np.float32))
        tone = np.sin(2 * np.pi * 110.0 * np.arange(click_len) / sr).astype(np.float32)
        samples[idx : idx + click_len] += amp * env * tone
        t += beat_interval

    analysis = analyze_waveform(samples, sample_rate=sr, audio_path="test_128bpm.mp3")
    assert analysis.duration_sec == 20.0
    assert 122.0 <= analysis.bpm <= 134.0
    assert len(analysis.beats_sec) >= 35
    assert analysis.drop_sec is not None
    assert 8.5 <= analysis.drop_sec <= 12.5


def test_detect_scene_cuts_parses_ffmpeg_stderr(tmp_path: Path) -> None:
    ref_mp4 = tmp_path / "ref.mp4"
    ref_mp4.write_bytes(b"fake")

    fake_stderr = (
        "  Duration: 00:00:30.00, start: 0.000000\n"
        "[Parsed_showinfo_1] n:0 pts:100 pts_time:4.200 ...\n"
        "[Parsed_showinfo_1] n:1 pts:105 pts_time:4.300 ...\n"  # duplicate within 0.25s -> merged
        "[Parsed_showinfo_1] n:2 pts:200 pts_time:12.500 ...\n"
        "[Parsed_showinfo_1] n:3 pts:300 pts_time:21.750 ...\n"
    )

    def fake_text_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=fake_stderr)

    def fake_bytes_runner(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"no audio")

    summary = detect_scene_cuts(
        ref_mp4,
        text_runner=fake_text_runner,
        bytes_runner=fake_bytes_runner,
    )
    assert summary.duration_sec == 30.0
    assert summary.cuts_sec == [4.2, 12.5, 21.75]
    assert summary.avg_shot_sec == 7.5


def test_win_to_wsl_path_and_runtime_resolution() -> None:
    expected_wsl = "/mnt/d/Play/Cutcut/output/plan.json"
    assert win_to_wsl_path(r"D:\Play\Cutcut\output\plan.json") == expected_wsl
    assert win_to_wsl_path("/mnt/c/already/posix") == "/mnt/c/already/posix"

    # Auto mode: Windows native wins when present (desktop gaming PC scenario)
    cfg_auto = DirectorConfig(execution_env="auto", wsl_distro="Ubuntu-22.04")
    rt_native = resolve_cli_runtime(
        "agy",
        cfg_auto,
        which_fn=lambda name: r"C:\Tools\agy.exe" if name == "agy" else None,
    )
    assert rt_native is not None
    assert rt_native.mode == "native"

    # Auto mode: falls back to WSL2 Ubuntu-22.04 when missing on Windows (dev laptop scenario)
    wsl_calls: list[list[str]] = []

    def fake_wsl_runner(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        wsl_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="/home/fxci/.local/bin/agy\n", stderr="")

    rt_wsl = resolve_cli_runtime(
        "agy",
        cfg_auto,
        which_fn=lambda name: r"C:\Windows\System32\wsl.exe" if name.startswith("wsl") else None,
        runner=fake_wsl_runner,
    )
    assert rt_wsl is not None
    assert rt_wsl.mode == "wsl"
    assert rt_wsl.wsl_distro == "Ubuntu-22.04"
    assert rt_wsl.executable == "/home/fxci/.local/bin/agy"
    assert "-d" in wsl_calls[0] and "Ubuntu-22.04" in wsl_calls[0]


def test_bridge_command_building_and_json_extraction(tmp_path: Path) -> None:
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("hello", encoding="utf-8")
    schema_file = tmp_path / "schema.json"
    schema_file.write_text("{}", encoding="utf-8")
    out_file = tmp_path / "out.json"

    cfg = DirectorConfig(agy_model="gemini-4-neon", agy_effort="high", wsl_distro="Ubuntu-22.04")

    rt_agy_wsl = CLIRuntime("agy", "wsl", "/usr/local/bin/agy", "Ubuntu-22.04")
    cmd_agy, stdin_agy = build_bridge_command(
        rt_agy_wsl, "agy", cfg, cwd=tmp_path, prompt_file=prompt_file
    )
    assert stdin_agy is None
    assert "Ubuntu-22.04" in cmd_agy
    assert "--model gemini-4-neon" in cmd_agy[-1]

    rt_codex_wsl = CLIRuntime("codex", "wsl", "/usr/local/bin/codex", "Ubuntu-22.04")
    cmd_codex, stdin_codex = build_bridge_command(
        rt_codex_wsl,
        "codex",
        cfg,
        cwd=tmp_path,
        prompt_file=prompt_file,
        output_schema_file=schema_file,
        output_result_file=out_file,
    )
    assert stdin_codex is None
    assert "--output-schema" in cmd_codex[-1]
    assert "-o" in cmd_codex[-1]

    # Extraction handles direct JSON, markdown code fences, and agy wrapper envelopes
    assert extract_json_payload('{"a": 1}') == {"a": 1}
    assert extract_json_payload('Here:\n```json\n{"b": 2}\n```') == {"b": 2}
    assert extract_json_payload('{"response": "```json\\n{\\"c\\": 3}\\n```"}') == {"c": 3}


def test_rule_and_ai_director_plans_and_dataset_logging(tmp_path: Path) -> None:
    match = build_sample_match()
    timeline = detect_highlights(match, players_filter=["Fxci"])
    for clip in timeline.clips:
        clip.recorded_path = str(tmp_path / f"{clip.clip_id}.mp4")

    cfg = CutcutConfig(workspace_dir=str(tmp_path / "out"))
    cfg.director.dataset_dir = str(tmp_path / "dataset")
    cfg.director.styles_dir = str(tmp_path / "styles")

    fake_bgm = AudioAnalysis(
        audio_path=str(tmp_path / "bgm.mp3"),
        duration_sec=90.0,
        bpm=128.0,
        beats_sec=[round(i * 0.46875, 3) for i in range(1, 180)],
        drop_sec=25.0,
    )

    # 1. Offline rule director aligns kills to beats & logs dataset JSONL
    plan_rule, kit = generate_director_plan(
        timeline,
        cfg,
        bgm_path=tmp_path / "bgm.mp3",
        provider="rule",
        work_dir=tmp_path / "work",
        bgm_analyzer=lambda _: fake_bgm,
    )
    assert kit is None
    assert len(plan_rule.active_clips) == 4
    assert plan_rule.intro.enabled is True
    assert plan_rule.outro.enabled is True
    assert any(c.target_beat_sec is not None for c in plan_rule.active_clips)
    assert (tmp_path / "dataset" / "director_runs.jsonl").exists()

    # 2. Manual provider generates prompt kit
    plan_manual, manual_kit = generate_director_plan(
        timeline,
        cfg,
        provider="manual",
        work_dir=tmp_path / "work_manual",
    )
    assert manual_kit is not None
    assert (manual_kit / "director_prompt.md").exists()
    assert (manual_kit / "director_brief.json").exists()
    assert plan_manual.provider == "manual"

    # 3. Mocked WSL2 `codex` CLI provider reconciles paths safely (ignores hallucinated path)
    ai_response = plan_rule.model_dump()
    ai_response["reasoning_summary"] = "Picked best 2 rounds with flash_black transition."
    ai_response["clips"][0]["source_path"] = "/evil/hallucinated/path.mp4"
    ai_response["clips"][1]["keep"] = False

    def fake_codex_runner(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "command -v" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/usr/bin/codex\n", stderr="")
        # Write structured JSON to the `-o` result file created in work_ai
        out_json = tmp_path / "work_ai" / "_codex_result.json"
        out_json.write_text(json.dumps(ai_response, ensure_ascii=False), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    plan_ai, _ = generate_director_plan(
        timeline,
        cfg,
        provider="codex",
        work_dir=tmp_path / "work_ai",
        which_fn=lambda n: r"C:\Windows\System32\wsl.exe" if n.startswith("wsl") else None,
        cli_runner=fake_codex_runner,
    )
    assert plan_ai.provider == "codex"
    assert len(plan_ai.active_clips) == 3
    # Source path MUST be reconciled back to trusted local recorded path!
    assert plan_ai.clips[0].source_path != "/evil/hallucinated/path.mp4"
    assert plan_ai.clips[0].source_path.endswith(".mp4")


def test_style_extract_manual_and_producer_dry_run_with_pillow_cards(tmp_path: Path) -> None:
    ref = tmp_path / "virre_ref.mp4"
    ref.write_bytes(b"fake")
    cfg = CutcutConfig(workspace_dir=str(tmp_path / "out"))
    cfg.director.styles_dir = str(tmp_path / "styles")

    bp, saved_bp, kit_dir = extract_style_blueprint(
        [ref],
        "virre_test",
        cfg,
        provider="manual",
        analyze_video_fn=lambda p: ShotCutSummary(
            video_path=str(p), duration_sec=40.0, cuts_sec=[5.0, 12.0, 20.0], avg_shot_sec=10.0
        ),
    )
    assert saved_bp.exists()
    assert kit_dir is not None and (kit_dir / "style_extract_prompt.md").exists()
    assert bp.avg_shot_sec == 10.0

    # Verify Pillow title card actually renders a valid PNG
    card_png = render_title_card_png("DE_ANCIENT // FXCI", "4K · 1v2 CLUTCH", tmp_path / "card.png")
    assert card_png.exists() and card_png.stat().st_size > 1000

    # Verify DirectorProducer builds intro + clips + transitions + outro + BGM ducking commands
    match = build_sample_match()
    timeline = detect_highlights(match, players_filter=["Fxci"])
    timeline.clips = timeline.clips[:2]
    for clip in timeline.clips:
        clip.recorded_path = str(tmp_path / f"{clip.clip_id}.mp4")

    plan, _ = generate_director_plan(
        timeline,
        cfg,
        bgm_path=tmp_path / "music.mp3",
        provider="rule",
        work_dir=tmp_path / "prod",
        bgm_analyzer=lambda p: AudioAnalysis(audio_path=str(p), duration_sec=60.0, bpm=128.0),
    )
    producer = DirectorProducer(RenderConfig(encoder="h264_nvenc"))
    out_mp4, cmds = producer.produce(plan, tmp_path / "fragmovie.mp4", dry_run=True)
    assert out_mp4 == tmp_path / "fragmovie.mp4"
    # intro + 2 clips + outro + xfade merge + bgm mix = 6 commands
    assert len(cmds) == 6
    joined = "\n".join(" ".join(c) for c in cmds)
    assert "xfade=transition=fadeblack" in joined
    assert "sidechaincompress" in joined
    assert "h264_nvenc" in joined


def test_cli_direct_and_produce_dry_run(tmp_path: Path) -> None:
    runner = CliRunner()
    match = build_sample_match()
    timeline = detect_highlights(match, players_filter=["Fxci"])
    timeline.clips = timeline.clips[:2]
    for clip in timeline.clips:
        clip.recorded_path = str(tmp_path / f"{clip.clip_id}.mp4")

    tl_path = tmp_path / "timeline.json"
    timeline.save_json(tl_path)

    cfg_path = tmp_path / "cutcut.toml"
    cfg_path.write_text(
        f'workspace_dir = "{tmp_path.as_posix()}/work"\n'
        '[render]\nencoder = "h264_nvenc"\n'
        f'[director]\nsave_dataset = false\nstyles_dir = "{tmp_path.as_posix()}/styles"\n',
        encoding="utf-8",
    )

    plan_path = tmp_path / "director_plan.json"
    res_dir = runner.invoke(
        cli_module.app,
        [
            "direct",
            str(tl_path),
            "--provider",
            "rule",
            "--out",
            str(plan_path),
            "--config",
            str(cfg_path),
        ],
    )
    assert res_dir.exit_code == 0, res_dir.stdout
    assert plan_path.exists()
    reloaded = DirectorPlan.load_json(plan_path)
    assert len(reloaded.active_clips) == 2

    res_prod = runner.invoke(
        cli_module.app,
        [
            "produce",
            str(plan_path),
            "--dry-run",
            "--config",
            str(cfg_path),
        ],
    )
    assert res_prod.exit_code == 0, res_prod.stdout
    assert "FFmpeg" in res_prod.stdout
