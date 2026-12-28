"""Offline tests for Cutcut v2A AI Director (audio beats, WSL2 bridge, engine, producer, CLI)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from typer.testing import CliRunner

import cutcut.cli as cli_module
from cutcut.config import CutcutConfig, DirectorConfig, RenderConfig
from cutcut.demo.detector import detect_highlights
from cutcut.director.audio import (
    analyze_waveform,
    build_contact_sheets,
    detect_scene_cuts,
    synthesize_click_track_wav,
)
from cutcut.director.bridge import (
    CLIRuntime,
    _default_runner,
    build_bridge_command,
    extract_json_payload,
    resolve_cli_runtime,
    run_cli_director_prompt,
    to_openai_strict_schema,
    win_to_wsl_path,
)
from cutcut.director.engine import (
    _build_director_brief,
    extract_style_blueprint,
    generate_director_plan,
)
from cutcut.director.models import (
    AudioAnalysis,
    DirectedClipSpec,
    DirectorPlan,
    IntroCardSpec,
    OutroCardSpec,
    ShotCutSummary,
    StyleBlueprint,
)
from cutcut.director.producer import (
    DirectorProducer,
    align_plan_to_beats,
    compute_clip_beat_alignments,
    render_title_card_png,
)
from cutcut.director.styles import (
    IMPORTED_STYLE_NAME,
    NATIVE_STYLE_NAME,
    collect_reference_videos,
    create_style_blueprint,
    delete_style_blueprint,
    ensure_style_library,
    list_styles,
    load_style_blueprint,
    normalize_style_name,
    set_default_style_in_config,
)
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
    # Causal pre/post drop window pins onset tightly around t=10.0s (no +1.5s centered-window lag)
    assert 9.5 <= analysis.drop_sec <= 10.6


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
    assert "< " in cmd_agy[-1]
    assert "$(cat " not in cmd_agy[-1]

    # Large prompt on Windows native agy must go over stdin (avoids WinError 206 argv limit)
    huge_prompt = tmp_path / "huge_prompt.txt"
    huge_text = "clip_data\n" * 4500  # >45 KB (>32,767 Windows CreateProcess limit)
    huge_prompt.write_text(huge_text, encoding="utf-8")
    rt_agy_native = CLIRuntime("agy", "native", r"D:\CLI\agy.EXE")
    cmd_agy_nat, stdin_agy_nat = build_bridge_command(
        rt_agy_native, "agy", cfg, cwd=tmp_path, prompt_file=huge_prompt
    )
    assert stdin_agy_nat == huge_text
    assert sum(len(arg) for arg in cmd_agy_nat) < 500
    assert cmd_agy_nat[0] == r"D:\CLI\agy.EXE"
    assert "--output-format" in cmd_agy_nat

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


def test_openai_strict_schema_conversion_and_stderr_tail_logging(tmp_path: Path) -> None:
    def _assert_strict(node: object) -> None:
        if isinstance(node, list):
            for item in node:
                _assert_strict(item)
            return
        if not isinstance(node, dict):
            return
        if "$ref" in node:
            assert set(node.keys()) == {"$ref"}
            return
        for forbidden in ("default", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
            assert forbidden not in node
        if node.get("type") == "object" or "properties" in node:
            assert node.get("additionalProperties") is False
            assert set(node.get("required", [])) == set(node.get("properties", {}).keys())
        for val in node.values():
            _assert_strict(val)

    strict_style = to_openai_strict_schema(StyleBlueprint.model_json_schema())
    strict_plan = to_openai_strict_schema(DirectorPlan.model_json_schema())
    _assert_strict(strict_style)
    _assert_strict(strict_plan)
    hard_cut_desc = strict_style["properties"]["hard_cut_ratio"]["description"]
    assert "(minimum=0.0, maximum=1.0)" in hard_cut_desc

    # Error reporting must surface the TAIL of stderr and persist full log file
    huge_header = "HEADER\n" + ("prompt line\n" * 200)
    real_error = "ERROR: 400 Invalid schema for response_format"

    def failing_runner(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr=f"{huge_header}\n{real_error}\n"
        )

    cfg = DirectorConfig(execution_env="native")
    with pytest.raises(RuntimeError) as exc_info:
        run_cli_director_prompt(
            "codex",
            "hello",
            cfg,
            work_dir=tmp_path / "fail_work",
            output_schema=StyleBlueprint.model_json_schema(),
            which_fn=lambda n: r"D:\CLI\codex\codex.CMD" if n == "codex" else None,
            runner=failing_runner,
        )
    msg = str(exc_info.value)
    assert real_error in msg
    assert (tmp_path / "fail_work" / "_codex_stderr.log").exists()
    # Written schema file on disk must also be OpenAI strict-compliant
    saved_schema = json.loads(
        (tmp_path / "fail_work" / "_codex_schema.json").read_text(encoding="utf-8")
    )
    _assert_strict(saved_schema)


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

    # 1. Offline rule director with `imported` style aligns kills to beats & logs dataset JSONL
    plan_rule, kit = generate_director_plan(
        timeline,
        cfg,
        bgm_path=tmp_path / "bgm.mp3",
        style_ref="imported",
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
        style_ref="imported",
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
        style_ref="imported",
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
        style_ref="imported",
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


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg"
)
def test_retimed_cuts_reach_last_clip(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x90:r=60:d=3",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo:d=3",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
    )
    plan = DirectorPlan(
        demo_path="test.dem",
        clips=[
            DirectedClipSpec(
                clip_id=str(i),
                source_path=str(source),
                order_index=i,
                trim_start_sec=0.75,
                duration_sec=1.2,
                speed=speed,
            )
            for i, speed in enumerate([0.75, 1.2, 1.0])
        ],
    )
    plan.intro.enabled = plan.outro.enabled = False
    plan.clips[1].transition_after = "flash_white"
    plan.clips[1].transition_duration_sec = 0.1
    producer = DirectorProducer(RenderConfig(encoder="libx264"), width=160, height=90)
    output, commands = producer.produce(plan, tmp_path / "merged.mp4")
    assert commands[0].index("-ss") < commands[0].index("-i")
    assert producer._video_duration(Path(commands[0][-1])) == pytest.approx(1.6)
    assert producer._video_duration(Path(commands[1][-1])) == pytest.approx(1.0)
    expected = 1.6 + 1.0 + 1.2 - 0.04 - 0.1
    assert producer._video_duration(output, check_audio=True) == pytest.approx(expected, abs=1 / 60)


def test_producer_rejects_video_ending_before_audio() -> None:
    def probe(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        streams = [
            {"codec_type": "video", "duration": "10.133333"},
            {"codec_type": "audio", "duration": "71.252729"},
        ]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"streams": streams}))

    producer = DirectorProducer(RenderConfig(), runner=probe)
    with pytest.raises(RuntimeError, match="音画时长异常"):
        producer._video_duration(Path("merged.mp4"), check_audio=True)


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


def test_multi_style_library_crud_validation_and_config_switch(tmp_path: Path) -> None:
    styles_dir = tmp_path / "styles"
    ensure_style_library(styles_dir)

    styles = list_styles(styles_dir)
    assert [s.name for s in styles] == [NATIVE_STYLE_NAME, IMPORTED_STYLE_NAME]
    assert styles[0].builtin is True
    assert styles[0].effects_enabled is False
    assert styles[0].ordering_strategy == "chronological"
    assert styles[0].intro_duration_sec == 0.0
    assert styles[0].outro_duration_sec == 0.0
    assert styles[1].builtin is False
    assert styles[1].status == "pending_import"
    assert styles[1].effects_enabled is True

    # Backward compatibility for legacy default name & invalid style names
    legacy = load_style_blueprint("default_fragmovie", styles_dir=styles_dir)
    assert legacy.name == IMPORTED_STYLE_NAME
    assert normalize_style_name("极速踩点_01.json") == "极速踩点_01"
    for bad in ("", "../evil", "_hidden", "has space", "a/b"):
        with pytest.raises(ValueError):
            normalize_style_name(bad)

    # Protected built-in `native` cannot be deleted or overwritten
    with pytest.raises(ValueError):
        delete_style_blueprint("native", styles_dir=styles_dir)
    with pytest.raises(ValueError):
        create_style_blueprint("native", styles_dir=styles_dir)

    # Create a 3rd custom style, switch default in a legacy TOML (without [director]), then delete
    bp3, saved3 = create_style_blueprint(
        "phonk_fast", styles_dir=styles_dir, base_style="imported", description="快节奏踩点"
    )
    assert saved3.exists()
    assert bp3.status == "pending_import"
    assert [s.name for s in list_styles(styles_dir)] == ["native", "imported", "phonk_fast"]

    cfg_path = tmp_path / "cutcut.toml"
    cfg_path.write_text('# keep my comment\nworkspace_dir = "output"\n', encoding="utf-8")
    switched, _ = set_default_style_in_config(
        "phonk_fast", config_path=cfg_path, styles_dir=styles_dir
    )
    assert switched.name == "phonk_fast"
    text = cfg_path.read_text(encoding="utf-8")
    assert "# keep my comment" in text
    assert CutcutConfig.load(cfg_path).director.default_style == "phonk_fast"

    # Update existing [director].default_style back to imported
    set_default_style_in_config("imported", config_path=cfg_path, styles_dir=styles_dir)
    assert CutcutConfig.load(cfg_path).director.default_style == "imported"

    # Deleting `imported` must NOT resurrect it on next list_styles()
    delete_style_blueprint("imported", styles_dir=styles_dir)
    assert [s.name for s in list_styles(styles_dir)] == ["native", "phonk_fast"]


def test_native_style_enforces_chronological_zero_effects_and_lossless_concat(
    tmp_path: Path,
) -> None:
    match = build_sample_match()
    timeline = detect_highlights(match, players_filter=["Fxci"])
    for clip in timeline.clips:
        clip.recorded_path = str(tmp_path / f"{clip.clip_id}.mp4")

    cfg = CutcutConfig(workspace_dir=str(tmp_path / "out"))
    cfg.director.save_dataset = False
    cfg.director.styles_dir = str(tmp_path / "styles")

    # 1. Rule engine with default `native` ignores BGM & keeps chronological zero-effect order
    bgm_called = False

    def fail_if_called(_: object) -> AudioAnalysis:
        nonlocal bgm_called
        bgm_called = True
        return AudioAnalysis(audio_path="x.mp3", duration_sec=60.0)

    plan_native, _ = generate_director_plan(
        timeline,
        cfg,
        bgm_path=tmp_path / "bgm.mp3",
        style_ref="native",
        provider="rule",
        work_dir=tmp_path / "work_native",
        bgm_analyzer=fail_if_called,
    )
    assert bgm_called is False
    assert plan_native.style_name == "native"
    assert plan_native.intro.enabled is False
    assert plan_native.outro.enabled is False
    assert plan_native.bgm_path is None
    assert plan_native.bgm_volume == 0.0
    rounds = [c.round_num for c in plan_native.active_clips]
    assert rounds == sorted(rounds)
    assert all(c.transition_after == "hard_cut" for c in plan_native.active_clips)
    assert all(c.transition_duration_sec == 0.0 for c in plan_native.active_clips)
    assert all(c.speed == 1.0 for c in plan_native.active_clips)

    # 2. Producer with `native` runs ONLY clip preps + lossless concat (no xfade/cards/BGM)
    producer = DirectorProducer(RenderConfig(encoder="h264_nvenc"))
    _, cmds = producer.produce(plan_native, tmp_path / "native_out.mp4", dry_run=True)
    assert len(cmds) == len(plan_native.active_clips) + 1
    joined = "\n".join(" ".join(c) for c in cmds)
    assert "xfade" not in joined
    assert "sidechaincompress" not in joined
    assert "setpts=" not in joined
    assert "-f concat" in joined

    # 3. Even if AI provider hallucinates effects/reordering on `native`, reconciliation strips them
    hallucinated = plan_native.model_dump()
    hallucinated["intro"]["enabled"] = True
    hallucinated["intro"]["duration_sec"] = 3.0
    hallucinated["clips"].reverse()
    for idx, item in enumerate(hallucinated["clips"]):
        item["order_index"] = idx
        item["transition_after"] = "flash_black"
        item["transition_duration_sec"] = 0.4
        item["speed"] = 1.4

    def fake_codex(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "command -v" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/usr/bin/codex\n", stderr="")
        (tmp_path / "work_ai_native" / "_codex_result.json").write_text(
            json.dumps(hallucinated, ensure_ascii=False), encoding="utf-8"
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    reconciled, _ = generate_director_plan(
        timeline,
        cfg,
        style_ref="native",
        provider="codex",
        work_dir=tmp_path / "work_ai_native",
        which_fn=lambda n: r"C:\Windows\System32\wsl.exe" if n.startswith("wsl") else None,
        cli_runner=fake_codex,
    )
    assert reconciled.intro.enabled is False
    assert [c.round_num for c in reconciled.active_clips] == sorted(rounds)
    assert all(c.speed == 1.0 and c.transition_after == "hard_cut" for c in reconciled.active_clips)


def test_collect_reference_videos_and_style_import_cli(tmp_path: Path) -> None:
    refs_dir = tmp_path / "refs"
    refs_dir.mkdir()
    v1 = refs_dir / "01_frag.mp4"
    v2 = refs_dir / "02_frag.mkv"
    ignored = refs_dir / "notes.txt"
    v1.write_bytes(b"mp4")
    v2.write_bytes(b"mkv")
    ignored.write_text("not a video", encoding="utf-8")

    # Directory + PowerShell literal glob + deduplication
    from_dir = collect_reference_videos([refs_dir])
    assert from_dir == [v1.resolve(), v2.resolve()]
    from_glob = collect_reference_videos([str(refs_dir / "*.mp4"), v1])
    assert from_glob == [v1.resolve()]

    # Importing into `native` must be rejected
    cfg = CutcutConfig(workspace_dir=str(tmp_path / "out"))
    cfg.director.styles_dir = str(tmp_path / "styles")
    with pytest.raises(ValueError):
        extract_style_blueprint([v1], "native", cfg, provider="manual")

    # Importing via mocked `codex` upgrades `imported` from pending_import -> ready
    def fake_import_codex(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "command -v" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/usr/bin/codex\n", stderr="")
        out_json = tmp_path / "styles" / "_imported_work" / "_codex_result.json"
        out_json.write_text(
            json.dumps(
                {
                    "name": "imported",
                    "description": "导入的快切踩点风格",
                    "avg_shot_sec": 3.8,
                    "hard_cut_ratio": 0.8,
                    "ordering_strategy": "climax_at_drop",
                    "preferred_transitions": ["hard_cut", "flash_black"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    bp, saved_path, _ = extract_style_blueprint(
        [refs_dir],
        "imported",
        cfg,
        provider="codex",
        which_fn=lambda n: r"C:\Windows\System32\wsl.exe" if n.startswith("wsl") else None,
        cli_runner=fake_import_codex,
        analyze_video_fn=lambda p: ShotCutSummary(
            video_path=str(p), duration_sec=30.0, cuts_sec=[4.0, 8.0], avg_shot_sec=4.0
        ),
    )
    assert saved_path.exists()
    assert bp.status == "ready"
    assert bp.builtin is False
    assert len(bp.source_videos) == 2

    # CLI style subcommands end-to-end
    runner = CliRunner()
    cfg_path = tmp_path / "cutcut.toml"
    cfg_path.write_text(
        f'workspace_dir = "{tmp_path.as_posix()}/work"\n'
        f'[director]\nstyles_dir = "{tmp_path.as_posix()}/styles"\ndefault_style = "native"\n',
        encoding="utf-8",
    )

    res_list = runner.invoke(cli_module.app, ["style", "list", "--config", str(cfg_path)])
    assert res_list.exit_code == 0, res_list.stdout
    assert "native" in res_list.stdout and "imported" in res_list.stdout

    res_show = runner.invoke(cli_module.app, ["style", "show", "native", "--config", str(cfg_path)])
    assert res_show.exit_code == 0, res_show.stdout
    assert "原生无特效" in res_show.stdout

    res_use = runner.invoke(cli_module.app, ["style", "use", "imported", "--config", str(cfg_path)])
    assert res_use.exit_code == 0, res_use.stdout
    assert CutcutConfig.load(cfg_path).director.default_style == "imported"

    res_create = runner.invoke(
        cli_module.app,
        ["style", "create", "cinematic", "--from", "imported", "--config", str(cfg_path)],
    )
    assert res_create.exit_code == 0, res_create.stdout

    res_del_native = runner.invoke(
        cli_module.app, ["style", "delete", "native", "--config", str(cfg_path)]
    )
    assert res_del_native.exit_code == 1

    res_del_custom = runner.invoke(
        cli_module.app, ["style", "delete", "cinematic", "--config", str(cfg_path)]
    )
    assert res_del_custom.exit_code == 0, res_del_custom.stdout


def test_multi_match_merge_direct_and_render_compilation(tmp_path: Path) -> None:
    from cutcut.models import collect_timeline_paths, merge_timeline_plans

    # Build two separate match folders that share identical round numbers & clip_ids
    match1 = build_sample_match()
    match1.map_name = "de_mirage"
    tl1 = detect_highlights(match1, players_filter=["Fxci"])
    tl1.clips = tl1.clips[:2]
    m1_dir = tmp_path / "out" / "match1"
    (m1_dir / "raw_clips").mkdir(parents=True)
    for c in tl1.clips:
        clip_file = m1_dir / "raw_clips" / f"{c.clip_id}.mp4"
        clip_file.write_bytes(b"m1")
        # Relative path to test automatic resolution during merge
        c.recorded_path = f"raw_clips/{c.clip_id}.mp4"
    tl1_path = tl1.save_json(m1_dir / "timeline.json")

    match2 = build_sample_match()
    match2.map_name = "de_ancient"
    tl2 = detect_highlights(match2, players_filter=["Fxci"])
    tl2.clips = tl2.clips[:2]
    m2_dir = tmp_path / "out" / "match2"
    (m2_dir / "raw_clips").mkdir(parents=True)
    for c in tl2.clips:
        clip_file = m2_dir / "raw_clips" / f"{c.clip_id}.mp4"
        clip_file.write_bytes(b"m2")
        c.recorded_path = str(clip_file)
    tl2_path = tl2.save_json(m2_dir / "timeline.json")

    # Parent directory auto-discovery skips compilation_* folders
    comp_old = tmp_path / "out" / "compilation_2matches"
    comp_old.mkdir(parents=True)
    (comp_old / "timeline.json").write_text("{}", encoding="utf-8")
    discovered = collect_timeline_paths([tmp_path / "out"])
    assert discovered == [tl1_path.resolve(), tl2_path.resolve()]

    # Merge deduplicates clip_ids, resolves relative paths, and preserves match order
    merged, resolved = merge_timeline_plans([m1_dir, m2_dir])
    assert len(resolved) == 2
    assert merged.map_name == "de_mirage / de_ancient"
    assert len(merged.clips) == 4
    assert len({c.clip_id for c in merged.clips}) == 4
    assert all(c.recorded_path and Path(c.recorded_path).is_absolute() for c in merged.clips)
    assert [c.source_match_index for c in merged.clips] == [1, 1, 2, 2]
    assert merged.clips[0].title.startswith("[de_mirage]")
    assert merged.clips[2].title.startswith("[de_ancient]")

    # Cross-match boundary triggers transition even when round_num is identical across matches
    tl1_same_r = tl1.model_copy(deep=True)
    tl1_same_r.clips = [tl1.clips[0]]
    tl2_same_r = tl2.model_copy(deep=True)
    tl2_same_r.clips = [tl2.clips[0]]
    p1 = tl1_same_r.save_json(tmp_path / "same_r1" / "timeline.json")
    p2 = tl2_same_r.save_json(tmp_path / "same_r2" / "timeline.json")
    merged_same_r, _ = merge_timeline_plans([p1, p2])
    cfg = CutcutConfig(workspace_dir=str(tmp_path / "work"))
    cfg.director.save_dataset = False
    cfg.director.styles_dir = str(tmp_path / "styles")

    plan_fx, _ = generate_director_plan(
        merged_same_r,
        cfg,
        style_ref="imported",
        provider="rule",
        work_dir=tmp_path / "work_fx",
    )
    assert plan_fx.active_clips[0].transition_after != "hard_cut"

    # Native multi-match keeps strict (match_index, round_num) order with zero transitions
    plan_native, _ = generate_director_plan(
        merged,
        cfg,
        style_ref="native",
        provider="rule",
        work_dir=tmp_path / "work_nat",
    )
    assert [c.source_match_index for c in plan_native.active_clips] == [1, 1, 2, 2]
    assert all(c.transition_after == "hard_cut" for c in plan_native.active_clips)

    # CLI: merge, multi-input direct + produce --dry-run, and multi-input render --dry-run
    runner = CliRunner()
    cfg_path = tmp_path / "cutcut.toml"
    cfg_path.write_text(
        f'workspace_dir = "{tmp_path.as_posix()}/ws"\n'
        '[render]\nencoder = "h264_nvenc"\n'
        f'[director]\nsave_dataset = false\nstyles_dir = "{tmp_path.as_posix()}/styles"\n',
        encoding="utf-8",
    )

    merged_out = tmp_path / "ws" / "weekend" / "timeline.json"
    res_merge = runner.invoke(
        cli_module.app,
        ["merge", str(m1_dir), str(m2_dir), "-o", str(merged_out), "--config", str(cfg_path)],
    )
    assert res_merge.exit_code == 0, res_merge.stdout
    assert merged_out.exists()

    plan_out = tmp_path / "ws" / "comp" / "director_plan.json"
    res_direct = runner.invoke(
        cli_module.app,
        [
            "direct",
            str(m1_dir),
            str(m2_dir),
            "--style",
            "imported",
            "--provider",
            "rule",
            "-o",
            str(plan_out),
            "--config",
            str(cfg_path),
        ],
    )
    assert res_direct.exit_code == 0, res_direct.stdout
    assert plan_out.exists()
    assert (plan_out.parent / "timeline.json").exists()
    comp_plan = DirectorPlan.load_json(plan_out)
    assert len(comp_plan.active_clips) == 4

    res_prod = runner.invoke(
        cli_module.app,
        ["produce", str(plan_out), "--dry-run", "--config", str(cfg_path)],
    )
    assert res_prod.exit_code == 0, res_prod.stdout

    res_render = runner.invoke(
        cli_module.app,
        ["render", str(m1_dir), str(m2_dir), "--dry-run", "--config", str(cfg_path)],
    )
    assert res_render.exit_code == 0, res_render.stdout
    assert "FFmpeg" in res_render.stdout


def test_director_modes_codex_images_beats_pagination_and_timeout(tmp_path: Path) -> None:
    # 1. Defaults: deep mode + 600s timeout
    default_cfg = DirectorConfig()
    assert default_cfg.mode == "deep"
    assert default_cfg.timeout_sec == 600

    # 2. build_bridge_command handles deep vs fast mode & native `-i` image attachments
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("direct me", encoding="utf-8")
    img1 = tmp_path / "sheet_p1.jpg"
    img2 = tmp_path / "sheet_p2.jpg"
    img1.write_bytes(b"jpg1")
    img2.write_bytes(b"jpg2")
    rt_native = CLIRuntime("codex", "native", r"D:\CLI\codex\codex.CMD")

    cmd_deep, stdin_deep = build_bridge_command(
        rt_native,
        "codex",
        DirectorConfig(mode="deep"),
        cwd=tmp_path,
        prompt_file=prompt_file,
        image_files=[img1, img2],
    )
    assert stdin_deep == "direct me"
    assert "--sandbox" not in cmd_deep
    assert "-c" not in cmd_deep
    assert cmd_deep.count("-i") == 2
    assert str(img1.resolve()) in cmd_deep and str(img2.resolve()) in cmd_deep

    cmd_fast, _ = build_bridge_command(
        rt_native,
        "codex",
        DirectorConfig(mode="fast"),
        cwd=tmp_path,
        prompt_file=prompt_file,
        image_files=[img1],
    )
    assert "--sandbox" in cmd_fast and "read-only" in cmd_fast
    assert "-c" in cmd_fast and "model_reasoning_effort=medium" in cmd_fast

    # 3. Full beats_sec preserved beyond 120 beats; >1500 beats windows around drop_sec
    match = build_sample_match()
    timeline = detect_highlights(match, players_filter=["Fxci"])
    style = StyleBlueprint(name="beat_sync", effects_enabled=True)
    long_beats = [round(i * 0.58, 3) for i in range(370)]  # spans 0..214s
    brief = _build_director_brief(
        timeline,
        style,
        AudioAnalysis(
            audio_path="track.mp3",
            duration_sec=216.0,
            bpm=103.4,
            beats_sec=long_beats,
            drop_sec=124.18,
        ),
    )
    assert len(brief["bgm"]["beats_sec"]) == 370
    assert any(abs(b - 124.18) < 1.0 for b in brief["bgm"]["beats_sec"])

    huge_beats = [round(i * 0.5, 3) for i in range(2400)]  # 20-minute mix
    brief_huge = _build_director_brief(
        timeline,
        style,
        AudioAnalysis(
            audio_path="mix.mp3",
            duration_sec=1200.0,
            bpm=120.0,
            beats_sec=huge_beats,
            drop_sec=900.0,
        ),
    )
    assert len(brief_huge["bgm"]["beats_sec"]) == 1500
    assert 900.0 in brief_huge["bgm"]["beats_sec"]

    # 4. Paginated contact sheets cover all clips (> clips_per_sheet -> _p1/_p2/...)
    clips_10 = []
    for i in range(10):
        clip = timeline.clips[0].model_copy(deep=True)
        clip.clip_id = f"clip_{i:02d}"
        mp4 = tmp_path / f"clip_{i:02d}.mp4"
        mp4.write_bytes(b"mp4")
        clip.recorded_path = str(mp4)
        clips_10.append(clip)

    def fake_frame_runner(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
        out_jpg = Path(cmd[-1])
        Image.new("RGB", (64, 36), color=(80, 120, 160)).save(out_jpg, format="JPEG")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    pages = build_contact_sheets(
        clips_10,
        tmp_path / "director_contact_sheet.jpg",
        clips_per_sheet=4,
        runner=fake_frame_runner,
    )
    assert [p.name for p in pages] == [
        "director_contact_sheet_p1.jpg",
        "director_contact_sheet_p2.jpg",
        "director_contact_sheet_p3.jpg",
    ]
    assert all(p.exists() for p in pages)

    # 5. Stale _codex_result.json removed + TimeoutExpired writes log & actionable error
    work_to = tmp_path / "work_timeout"
    work_to.mkdir()
    stale = work_to / "_codex_result.json"
    stale.write_text('{"stale": true}', encoding="utf-8")

    def timing_out_runner(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 45, output=b"out line", stderr=b"working on clips")

    with pytest.raises(RuntimeError) as exc_info:
        run_cli_director_prompt(
            "codex",
            "plan",
            DirectorConfig(execution_env="native", mode="deep", timeout_sec=45),
            work_dir=work_to,
            media_files=[img1, tmp_path / "ref.mp4"],
            output_schema=DirectorPlan.model_json_schema(),
            which_fn=lambda n: r"D:\CLI\codex\codex.CMD" if n == "codex" else None,
            runner=timing_out_runner,
        )
    assert not stale.exists()
    msg = str(exc_info.value)
    assert "45s" in msg and "--mode fast" in msg and "--timeout" in msg
    log_text = (work_to / "_codex_stderr.log").read_text(encoding="utf-8")
    assert "working on clips" in log_text
    prompt_saved = (work_to / "_codex_prompt.txt").read_text(encoding="utf-8")
    assert "Attached images (via --image): sheet_p1.jpg" in prompt_saved
    assert "ref.mp4" in prompt_saved

    # 6. generate_director_plan passes mode/timeout and strips duplicate schema for codex
    cfg = CutcutConfig(workspace_dir=str(tmp_path / "out"))
    cfg.director.save_dataset = False
    cfg.director.styles_dir = str(tmp_path / "styles")
    cfg.director.execution_env = "native"
    for c in timeline.clips:
        p = tmp_path / f"{c.clip_id}.mp4"
        p.write_bytes(b"mp4")
        c.recorded_path = str(p)

    seen_calls: list[tuple[list[str], int | None]] = []
    rule_plan, _ = generate_director_plan(
        timeline, cfg, style_ref="imported", provider="rule", work_dir=tmp_path / "ref_rule"
    )

    def capturing_codex(
        cmd: list[str],
        *,
        timeout: int | None = None,
        **_: object,
    ) -> subprocess.CompletedProcess[str]:
        seen_calls.append((cmd, timeout))
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_text(
            json.dumps(rule_plan.model_dump(), ensure_ascii=False), encoding="utf-8"
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    generate_director_plan(
        timeline,
        cfg,
        style_ref="imported",
        provider="codex",
        mode="fast",
        timeout_sec=120,
        work_dir=tmp_path / "work_fast",
        which_fn=lambda n: r"D:\CLI\codex\codex.CMD" if n == "codex" else None,
        cli_runner=capturing_codex,
    )
    fast_cmd, fast_timeout = seen_calls[-1]
    assert fast_timeout == 120
    assert "--sandbox" in fast_cmd and "read-only" in fast_cmd
    fast_prompt = (tmp_path / "work_fast" / "_codex_prompt.txt").read_text(encoding="utf-8")
    assert "FAST" in fast_prompt
    assert "### 输出 JSON Schema" not in fast_prompt

    # 7. Real subprocess timeout cleanup in _default_runner
    with pytest.raises(subprocess.TimeoutExpired):
        _default_runner([sys.executable, "-c", "import time; time.sleep(5)"], timeout=1)

    # 8. CLI `--mode` validation
    tl_file = timeline.save_json(tmp_path / "cli_tl.json")
    cfg_file = tmp_path / "cli_cutcut.toml"
    cfg_file.write_text(
        f'workspace_dir = "{tmp_path.as_posix()}/cli_out"\n'
        f'[director]\nsave_dataset = false\nstyles_dir = "{tmp_path.as_posix()}/styles"\n',
        encoding="utf-8",
    )
    cli_runner = CliRunner()
    bad_mode = cli_runner.invoke(
        cli_module.app,
        [
            "direct",
            str(tl_file),
            "--provider",
            "rule",
            "--mode",
            "turbo",
            "--config",
            str(cfg_file),
        ],
    )
    assert bad_mode.exit_code == 1
    good_mode = cli_runner.invoke(
        cli_module.app,
        [
            "direct",
            str(tl_file),
            "--provider",
            "rule",
            "--mode",
            "fast",
            "--timeout",
            "90",
            "--config",
            str(cfg_file),
        ],
    )
    assert good_mode.exit_code == 0, good_mode.stdout


def test_producer_retime_frame_alignment_and_ffprobe_checks(tmp_path: Path) -> None:
    prod = DirectorProducer(RenderConfig(encoder="h264_nvenc", fps=60))
    src = tmp_path / "clip.mp4"
    out = tmp_path / "prep.mp4"

    # Input seek `-ss` precedes `-i`; tiny float jitter avoids needless resampling
    cmd_jitter = prod.build_prepare_clip_command(
        src, out, trim_start_sec=3.25, duration_sec=2.0, speed=1.00001, encoder="h264_nvenc"
    )
    assert cmd_jitter.index("-ss") < cmd_jitter.index("-i")
    assert not any("atempo=" in part for part in cmd_jitter)

    # Retimed clip limits output duration in retimed 60fps frames
    cmd_fast = prod.build_prepare_clip_command(
        src, out, trim_start_sec=1.0, duration_sec=4.0, speed=2.0, encoder="h264_nvenc"
    )
    t_idx = cmd_fast.index("-t") + 1
    assert cmd_fast[t_idx] == "2.000000"
    assert any("setpts=(PTS-STARTPTS)/2.0" in part for part in cmd_fast)
    assert any("atempo=2.0" in part for part in cmd_fast)

    # Transition merge trims/pads audio samples to match exact frame-aligned xfade
    merge_cmd = prod.build_transition_merge_command(
        [
            (tmp_path / "a.mp4", 2.0, "hard_cut", 0.04),
            (tmp_path / "b.mp4", 3.0, "hard_cut", 0.0),
        ],
        tmp_path / "merged.mp4",
        "h264_nvenc",
    )
    fc = merge_cmd[merge_cmd.index("-filter_complex") + 1]
    assert "atrim=end_sample=96000,apad=whole_len=96000" in fc
    assert "xfade=transition=fade:" in fc

    # _video_duration keeps first audio track duration and flags big A/V drift
    ok_payload = json.dumps(
        {
            "streams": [
                {"codec_type": "video", "duration": "2.000"},
                {"codec_type": "audio", "duration": "2.010"},
                {"codec_type": "audio", "duration": "9.999"},
            ]
        }
    )
    prod_ok = DirectorProducer(
        RenderConfig(encoder="h264_nvenc", fps=60),
        runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=ok_payload, stderr=""),
    )
    assert prod_ok._video_duration(out, check_audio=True) == 2.0

    bad_payload = json.dumps(
        {
            "streams": [
                {"codec_type": "video", "duration": "2.000"},
                {"codec_type": "audio", "duration": "2.500"},
            ]
        }
    )
    prod_bad = DirectorProducer(
        RenderConfig(encoder="h264_nvenc", fps=60),
        runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=bad_payload, stderr=""),
    )
    with pytest.raises(RuntimeError, match="合成音画时长异常"):
        prod_bad._video_duration(out, check_audio=True)


def test_bass_weighted_dp_beats_precision_and_strong_beats() -> None:
    sr = 22050
    dur = 28.0
    n = int(sr * dur)
    samples = np.zeros(n, dtype=np.float32)

    # Synthesize a 105.0 BPM 4/4 funk/hip-hop groove (old hop=512 quantized this to 103.4 BPM)
    # with strong 4/4 kick accents and distracting high-frequency off-beat hits.
    beat_sec = 60.0 / 105.0
    beat_idx = 0
    t = 0.2
    while t < dur - 0.2:
        idx = int(t * sr)
        is_downbeat = beat_idx % 4 == 0
        amp = 1.0 if is_downbeat else 0.55
        if t >= 14.0:
            amp *= 1.4  # chorus energy lift at 14s
        k_len = min(1200, n - idx)
        env = np.exp(-np.linspace(0, 7, k_len, dtype=np.float32))
        kick = np.sin(2 * np.pi * 75.0 * np.arange(k_len) / sr).astype(np.float32)
        samples[idx : idx + k_len] += amp * env * kick

        # Distracting high-frequency off-beat hi-hat/vocal attack between beats
        off_idx = int((t + beat_sec * 0.5) * sr)
        if off_idx + 400 < n:
            h_env = np.exp(-np.linspace(0, 9, 400, dtype=np.float32))
            hat = np.sin(2 * np.pi * 4200.0 * np.arange(400) / sr).astype(np.float32)
            samples[off_idx : off_idx + 400] += 0.45 * h_env * hat

        t += beat_sec
        beat_idx += 1

    analysis = analyze_waveform(samples, sample_rate=sr, audio_path="105bpm.mp3")
    assert 104.5 <= analysis.bpm <= 105.5
    assert len(analysis.beats_sec) >= 40
    assert len(analysis.strong_beats_sec) >= 10
    intervals = np.diff(analysis.beats_sec)
    assert abs(float(np.median(intervals)) - beat_sec) < 0.015
    assert float(np.percentile(np.abs(intervals - beat_sec), 90)) < 0.03


def test_align_plan_to_beats_click_track_and_produce_debug_cli(tmp_path: Path) -> None:
    beat_period = 60.0 / 105.0
    beats = [round(i * beat_period, 3) for i in range(1, 200)]
    strong_beats = beats[::4]

    # Build a plan with intentional ~70-90ms kill drift (including retimed speed != 1.0)
    plan = DirectorPlan(
        demo_path="test_4matches",
        bgm_path=str(tmp_path / "bgm.mp3"),
        bgm_start_offset_sec=20.0,
        bgm_volume=0.85,
        game_volume=0.35,
        duck_on_kills=False,
        intro=IntroCardSpec(enabled=True, duration_sec=0.5, fade_sec=0.1),
        outro=OutroCardSpec(enabled=True, duration_sec=2.0, fade_sec=0.2),
        clips=[
            DirectedClipSpec(
                clip_id="c1",
                source_path=str(tmp_path / "c1.mp4"),
                order_index=0,
                trim_start_sec=3.0,
                duration_sec=4.0,
                speed=1.02,
                kill_offsets_sec=[1.25],
                transition_after="hard_cut",
                transition_duration_sec=0.04,
            ),
            DirectedClipSpec(
                clip_id="c2",
                source_path=str(tmp_path / "c2.mp4"),
                order_index=1,
                trim_start_sec=4.0,
                duration_sec=3.0,
                speed=1.0,
                kill_offsets_sec=[1.10],
                transition_after="flash_white",
                transition_duration_sec=0.10,
            ),
        ],
    )

    before = compute_clip_beat_alignments(plan, fps=60, beats_sec=beats)
    assert any(abs(r.error_ms or 0.0) > 20.0 for r in before)

    after = align_plan_to_beats(plan, beats, fps=60)
    assert len(after) == 2
    # Both clips lock cleanly onto real beats without altering output durations
    assert all(r.error_ms is not None and abs(r.error_ms) <= 2.0 for r in after)
    assert [c.duration_sec for c in plan.active_clips] == [4.0, 3.0]
    assert [c.speed for c in plan.active_clips] == [1.02, 1.0]

    # Synthesize click-track WAV and verify mix command wires 3 audio inputs
    click_wav = synthesize_click_track_wav(
        tmp_path / "clicks.wav",
        duration_sec=10.0,
        beats_sec=beats,
        strong_beats_sec=strong_beats,
        offset_sec=20.0,
    )
    assert click_wav.exists()
    with wave.open(str(click_wav), "rb") as wf:
        assert wf.getnchannels() == 2
        assert wf.getframerate() == 48000
        assert wf.getnframes() == 480000

    prod = DirectorProducer(RenderConfig(encoder="h264_nvenc", fps=60))
    mix_cmd = prod.build_bgm_mix_command(
        tmp_path / "merged.mp4",
        tmp_path / "bgm.mp3",
        tmp_path / "out.mp4",
        total_duration_sec=10.0,
        bgm_offset_sec=20.0,
        bgm_volume=0.85,
        game_volume=0.35,
        duck_on_kills=False,
        click_track_path=click_wav,
    )
    assert str(click_wav) in mix_cmd
    fc_mix = mix_cmd[mix_cmd.index("-filter_complex") + 1]
    assert "amix=inputs=3:" in fc_mix
    assert "alimiter=limit=0.95" in fc_mix

    # CLI `--beat-debug --bgm-shift` prints diagnostics, targets *_beat_debug.mp4,
    # and does NOT overwrite the original director_plan.json offset on disk.
    plan_file = plan.save_json(tmp_path / "director_plan.json")
    cfg_file = tmp_path / "cutcut.toml"
    cfg_file.write_text(
        f'workspace_dir = "{tmp_path.as_posix()}/work"\n'
        '[render]\nencoder = "h264_nvenc"\n',
        encoding="utf-8",
    )
    runner = CliRunner()
    res = runner.invoke(
        cli_module.app,
        [
            "produce",
            str(plan_file),
            "--beat-debug",
            "--bgm-shift",
            "-0.08",
            "--dry-run",
            "--config",
            str(cfg_file),
        ],
    )
    assert res.exit_code == 0, res.stdout
    assert "逐段卡点对齐诊断" in res.stdout
    assert "test_4matches_beat_debug.mp4" in res.stdout
    assert DirectorPlan.load_json(plan_file).bgm_start_offset_sec == 20.0


def test_speed_cap_keep_ratio_floor_and_outro_slowmo(tmp_path: Path) -> None:
    from cutcut.director.engine import _build_director_brief, _build_director_prompt
    from cutcut.director.producer import _atempo_chain, _clip_output_duration_sec
    from cutcut.models import HighlightClip, KillMarker, TimelinePlan

    # Build 8 candidate clips across rounds
    clips: list[HighlightClip] = []
    for i in range(1, 9):
        clips.append(
            HighlightClip(
                clip_id=f"c{i:02d}",
                round_num=i,
                player_steamid="76561198000000001",
                player_name="Fxci",
                start_tick=i * 1000,
                end_tick=i * 1000 + 384,
                duration_sec=6.0 if i != 5 else 12.0,
                round_kill_count=3,
                clip_kill_count=2,
                headshot_count=1,
                score=25.0 + i * 5.0,
                tags=["3K", "1HS"],
                title=f"R{i:02d} | Fxci | 3K",
                kill_markers=[
                    KillMarker(
                        tick=i * 1000 + 192,
                        offset_sec=3.0,
                        victim_name=f"v{i}",
                        weapon="ak47",
                        headshot=True,
                    )
                ],
                selected=True,
                recorded_path=str(tmp_path / f"c{i:02d}.mp4"),
            )
        )
    tl = TimelinePlan(
        demo_path="demo_multi.dem",
        map_name="de_mirage",
        target_players=["Fxci"],
        clips=clips,
    )

    style = StyleBlueprint(
        name="beat_sync_test",
        effects_enabled=True,
        min_clip_speed=0.95,
        max_clip_speed=1.05,
        min_keep_ratio=0.75,
        outro_slowmo_sec=1.5,
        outro_slowmo_speed=0.5,
        intro_duration_sec=0.5,
        outro_duration_sec=3.0,
    )
    styles_dir = tmp_path / "styles"
    style.save_json(styles_dir / "beat_sync_test.json")

    cfg = CutcutConfig(workspace_dir=str(tmp_path / "work"))
    cfg.director.styles_dir = str(styles_dir)
    cfg.director.save_dataset = False

    # Prompt surfaces explicit speed bounds, keep floor (6/8), burst protection, and ending slow-mo
    brief = _build_director_brief(tl, style, None)
    prompt = _build_director_prompt(brief, mode="deep", include_schema=False)
    assert "至少保留 6 段" in prompt
    assert "完整保留全部击杀" in prompt
    assert "[0.95, 1.05]" in prompt
    assert "tail_slowmo_sec" in prompt

    # Simulate an over-aggressive AI that speeds up to 1.77x and drops 5/8 clips (1 black screen)
    ai_response = {
        "demo_path": "demo_multi.dem",
        "map_name": "de_mirage",
        "player_name": "Fxci",
        "style_name": "beat_sync_test",
        "provider": "codex",
        "bgm_start_offset_sec": 0.0,
        "bgm_volume": 0.85,
        "game_volume": 0.35,
        "duck_on_kills": False,
        "intro": {"enabled": True, "duration_sec": 0.5, "title": "FXCI", "subtitle": ""},
        "outro": {"enabled": True, "duration_sec": 3.0, "title": "GG", "subtitle": ""},
        "clips": [
            {
                "clip_id": "c01",
                "source_path": "x",
                "keep": True,
                "order_index": 0,
                "trim_start_sec": 0.5,
                "duration_sec": 4.5,
                "speed": 1.77,  # Must be clamped to 1.05
                "kill_offsets_sec": [2.5],
                "transition_after": "hard_cut",
                "transition_duration_sec": 0.0,
                "reason": "快进过多",
            },
            {
                "clip_id": "c02",
                "source_path": "x",
                "keep": True,
                "order_index": 1,
                "trim_start_sec": 0.5,
                "duration_sec": 4.5,
                "speed": 0.70,  # Must be clamped to 0.95
                "kill_offsets_sec": [2.5],
                "transition_after": "hard_cut",
                "transition_duration_sec": 0.0,
                "reason": "过慢",
            },
            {
                "clip_id": "c08",
                "source_path": "x",
                "keep": True,
                "order_index": 2,
                "trim_start_sec": 0.5,
                "duration_sec": 4.8,
                "speed": 1.0,
                "kill_offsets_sec": [2.5],
                "transition_after": "hard_cut",
                "transition_duration_sec": 0.0,
                "reason": "压轴收尾",
            },
            {
                "clip_id": "c07",
                "source_path": "x",
                "keep": False,
                "order_index": 3,
                "trim_start_sec": 0.0,
                "duration_sec": 6.0,
                "speed": 1.0,
                "reason": "联系表全黑屏坏片，无法辨识",  # Must NOT be restored
            },
            *[
                {
                    "clip_id": f"c{idx:02d}",
                    "source_path": "x",
                    "keep": False,
                    "order_index": idx + 2,
                    "trim_start_sec": 0.0,
                    "duration_sec": 6.0 if idx != 5 else 12.0,
                    "speed": 1.0,
                    "reason": "为了压缩片长暂不选用",
                }
                for idx in (3, 4, 5, 6)
            ],
        ],
        "reasoning_summary": "初始精简版",
    }

    def fake_runner(cmd, **kwargs):
        if "-o" in cmd:
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(ai_response), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(ai_response), stderr="")

    plan, _ = generate_director_plan(
        tl,
        cfg,
        style_ref="beat_sync_test",
        provider="codex",
        which_fn=lambda n: "codex.cmd" if n == "codex" else None,
        cli_runner=fake_runner,
    )

    active = plan.active_clips
    # 1. Retention floor: ceil(8 * 0.75) = 6 kept, hard-defect c07 stays dropped
    assert len(active) == 6
    assert "c07" not in {c.clip_id for c in active}
    # 2. Original finale c08 remains last and receives ending slow-motion tail
    assert active[-1].clip_id == "c08"
    assert active[-1].tail_slowmo_sec == pytest.approx(1.5, abs=0.05)
    assert active[-1].tail_slowmo_speed == pytest.approx(0.5)
    assert active[-1].transition_after == "flash_black"
    assert all(c.tail_slowmo_sec == 0.0 for c in active[:-1])
    # 3. All clip speeds strictly clamped to [0.95, 1.05]
    assert all(0.95 <= c.speed <= 1.05 for c in active)
    c01 = next(c for c in active if c.clip_id == "c01")
    c02 = next(c for c in active if c.clip_id == "c02")
    assert c01.speed == 1.05
    assert c02.speed == 0.95
    # 4. Restored long clip c05 (12s) was compacted around its kill
    c05 = next(c for c in active if c.clip_id == "c05")
    assert c05.duration_sec <= 5.0

    # 5. Producer renders tail slow-motion cleanly in one FFmpeg filtergraph & exact 60fps duration
    assert _atempo_chain(0.4) == "atempo=0.5,atempo=0.800000"
    assert _clip_output_duration_sec(active[-1], fps=60) == pytest.approx(
        (active[-1].duration_sec - 1.5) + 1.5 / 0.5,
        abs=1 / 60,
    )
    prod = DirectorProducer(RenderConfig(encoder="h264_nvenc", fps=60))
    cmd_slow = prod.build_prepare_clip_command(
        tmp_path / "c08.mp4",
        tmp_path / "c08_prep.mp4",
        trim_start_sec=0.5,
        duration_sec=active[-1].duration_sec,
        speed=1.0,
        encoder="h264_nvenc",
        tail_slowmo_sec=active[-1].tail_slowmo_sec,
        tail_slowmo_speed=active[-1].tail_slowmo_speed,
    )
    assert "-filter_complex" in cmd_slow
    fc = cmd_slow[cmd_slow.index("-filter_complex") + 1]
    assert "concat=n=2:v=1:a=1" in fc
    assert "atempo=0.500000" in fc

    # 6. Updated schemas remain valid under OpenAI strict structured outputs
    strict_plan = to_openai_strict_schema(DirectorPlan.model_json_schema())
    assert "tail_slowmo_sec" in strict_plan["$defs"]["DirectedClipSpec"]["required"]


def test_bridge_soft_timeout_keeps_running_and_manual_cancel_stops_process() -> None:
    import sys
    import threading

    from cutcut.director.bridge import UserCancelledError, _default_runner

    # 1. Soft timeout fires callback with live stderr tail WITHOUT killing process
    live_lines: list[str] = []
    soft_events: list[tuple[float, str]] = []
    script_ok = (
        "import sys, time; "
        "print('progress: scanning clips', file=sys.stderr, flush=True); "
        "time.sleep(0.8); "
        "print('{\"ok\": true}', flush=True)"
    )
    proc = _default_runner(
        [sys.executable, "-c", script_ok],
        timeout=0.3,  # type: ignore[arg-type]
        soft_timeout=True,
        on_output_line=live_lines.append,
        on_soft_timeout=lambda elapsed, tail: soft_events.append((elapsed, tail)),
    )
    assert proc.returncode == 0
    assert '{"ok": true}' in proc.stdout
    assert any("progress: scanning clips" in line for line in live_lines)
    assert len(soft_events) == 1
    assert "progress: scanning clips" in soft_events[0][1]

    # 2. Manual cancel_event terminates a long-running process promptly after soft timeout
    cancel_ev = threading.Event()
    script_hang = (
        "import sys, time; "
        "print('still thinking...', file=sys.stderr, flush=True); "
        "time.sleep(30)"
    )
    with pytest.raises(UserCancelledError, match="手动终止"):
        _default_runner(
            [sys.executable, "-c", script_hang],
            timeout=0.25,  # type: ignore[arg-type]
            soft_timeout=True,
            on_soft_timeout=lambda _e, _t: cancel_ev.set(),
            cancel_event=cancel_ev,
        )


def test_last_kill_beat_anchor_and_subclip_splitting(tmp_path: Path) -> None:
    from cutcut.director.engine import _build_rule_director_plan, _reconcile_ai_plan
    from cutcut.models import HighlightClip, KillMarker, TimelinePlan

    # 1. Multi-kill clip targeting LAST kill aligns cleanly to last kill (not kill_offsets_sec[0])
    beats = [round(i * 0.5, 3) for i in range(1, 40)]
    plan_lk = DirectorPlan(
        demo_path="demo.dem",
        bgm_path=str(tmp_path / "bgm.mp3"),
        bgm_start_offset_sec=0.0,
        bgm_volume=0.72,
        game_volume=0.65,
        duck_on_kills=True,
        intro=IntroCardSpec(enabled=False, duration_sec=0.0, fade_sec=0.0),
        outro=OutroCardSpec(enabled=False, duration_sec=0.0, fade_sec=0.0),
        clips=[
            DirectedClipSpec(
                clip_id="m06_r17",
                source_path=str(tmp_path / "clip01.mp4"),
                order_index=0,
                trim_start_sec=3.0,
                duration_sec=7.5,
                speed=1.0,
                target_beat_sec=6.0,
                kill_offsets_sec=[1.8, 3.7, 6.08],  # last kill is +80ms off target_beat=6.0
                transition_after="hard_cut",
                transition_duration_sec=0.0,
            )
        ],
    )
    aligned = align_plan_to_beats(plan_lk, beats, fps=60)
    assert len(aligned) == 1
    assert aligned[0].error_ms is not None and abs(aligned[0].error_ms) <= 2.0
    assert plan_lk.clips[0].trim_start_sec == pytest.approx(3.08, abs=0.01)

    # 2. _reconcile_ai_plan supports sub-clip splitting (`__s1`, `__s2`) & unique IDs
    tl = TimelinePlan(
        demo_path="demo.dem",
        map_name="de_ancient",
        target_players=["Fxci"],
        clips=[
            HighlightClip(
                clip_id="m01_r16",
                round_num=16,
                player_steamid="76561198000000001",
                player_name="Fxci",
                start_tick=100,
                end_tick=1380,
                duration_sec=20.0,
                round_kill_count=3,
                clip_kill_count=3,
                score=36.5,
                recorded_path=str(tmp_path / "clip01.mp4"),
                kill_markers=[
                    KillMarker(tick=240, offset_sec=2.2, victim_name="A", weapon="ak47"),
                    KillMarker(tick=720, offset_sec=9.8, victim_name="B", weapon="ak47"),
                    KillMarker(tick=1310, offset_sec=18.9, victim_name="C", weapon="ak47"),
                ],
            ),
            HighlightClip(
                clip_id="m01_r17",
                round_num=17,
                player_steamid="76561198000000001",
                player_name="Fxci",
                start_tick=2000,
                end_tick=2320,
                duration_sec=5.0,
                round_kill_count=2,
                clip_kill_count=2,
                score=30.0,
                recorded_path=str(tmp_path / "clip02.mp4"),
                kill_markers=[
                    KillMarker(tick=2160, offset_sec=2.5, victim_name="D", weapon="ak47")
                ],
            ),
        ],
    )
    style = StyleBlueprint(name="beat_sync_sub", min_keep_ratio=0.75, outro_slowmo_sec=0.8)
    baseline = _build_rule_director_plan(tl, style)
    raw = {
        "demo_path": "demo.dem",
        "map_name": "de_ancient",
        "player_name": "Fxci",
        "style_name": "beat_sync_sub",
        "provider": "codex",
        "bgm_volume": 0.72,
        "game_volume": 0.65,
        "duck_on_kills": True,
        "clips": [
            {
                "clip_id": "m01_r16__s1",
                "source_path": "hallucinated.mp4",
                "keep": True,
                "order_index": 0,
                "trim_start_sec": 1.0,
                "duration_sec": 2.4,
                "kill_offsets_sec": [1.2],
            },
            {
                "clip_id": "m01_r16__s2",
                "source_path": "hallucinated.mp4",
                "keep": True,
                "order_index": 1,
                "trim_start_sec": 8.6,
                "duration_sec": 2.4,
                "kill_offsets_sec": [1.2],
            },
            {
                "clip_id": "m01_r17",
                "source_path": "hallucinated.mp4",
                "keep": False,
                "order_index": 2,
                "trim_start_sec": 0.0,
                "duration_sec": 5.0,
                # Must be restored because distinct base kept is 1/2 < 75%
                "reason": "为了压时长跳过",
            },
        ],
    }
    reconciled = _reconcile_ai_plan(raw, tl, baseline, style, provider="codex")
    kept = reconciled.active_clips
    assert [c.clip_id for c in kept] == ["m01_r16__s1", "m01_r17", "m01_r16__s2"]
    assert all(c.source_path == str(tmp_path / "clip01.mp4") for c in kept if "r16" in c.clip_id)
    assert next(c for c in kept if c.clip_id == "m01_r17").source_path == str(
        tmp_path / "clip02.mp4"
    )


def test_target_duration_culling_allows_ai_elimination_and_caps_rule_plan(tmp_path: Path) -> None:
    from cutcut.director.engine import (
        _build_director_brief,
        _build_director_prompt,
        _build_rule_director_plan,
        _reconcile_ai_plan,
    )
    from cutcut.models import HighlightClip, KillMarker, TimelinePlan

    # Build 20 candidate clips (~140s total) to test 60~90s curation & culling
    clips = [
        HighlightClip(
            clip_id=f"c{i:02d}",
            round_num=i,
            player_steamid="76561198000000001",
            player_name="Fxci",
            start_tick=i * 1000,
            end_tick=i * 1000 + 448,
            duration_sec=7.0,
            round_kill_count=3 if i <= 15 else 5,
            clip_kill_count=3 if i <= 15 else 5,
            score=20.0 + i * 3.0,
            recorded_path=str(tmp_path / f"clip{i:02d}.mp4"),
            kill_markers=[KillMarker(tick=i * 1000 + 192, offset_sec=3.0, victim_name="V")],
        )
        for i in range(1, 21)
    ]
    tl = TimelinePlan(
        demo_path="big.dem", map_name="de_mirage", target_players=["Fxci"], clips=clips
    )
    style = StyleBlueprint(
        name="beat_sync_60_90",
        min_keep_ratio=0.0,
        target_min_duration_sec=60.0,
        target_max_duration_sec=90.0,
        intro_duration_sec=0.5,
        outro_duration_sec=4.0,
        outro_slowmo_sec=0.8,
        outro_slowmo_speed=0.5,
    )

    # 1. Prompt communicates 60~90s target duration + active culling + BGM offset guidance
    brief = _build_director_brief(tl, style, None)
    prompt = _build_director_prompt(brief, mode="deep", include_schema=False)
    assert "60~90 秒" in prompt
    assert "淘汰" in prompt
    assert "bgm_start_offset_sec" in prompt
    assert "至少保留" not in prompt

    # 2. Rule baseline culls lower-scoring clips to stay within <=90s budget
    rule_plan = _build_rule_director_plan(tl, style)
    kept_rule = rule_plan.active_clips
    assert len(kept_rule) < len(clips)
    est_rule_total = (
        rule_plan.intro.duration_sec
        + rule_plan.outro.duration_sec
        + sum(c.duration_sec for c in kept_rule)
        + 0.8
    )
    assert est_rule_total <= 90.5
    # Highest-scoring ACE clips must survive culling
    assert "c20" in {c.clip_id for c in kept_rule}

    # 3. AI Director culling (e.g. keeping 10/20 clips = ~70s) is respected, NOT forcibly restored
    raw_ai = {
        "demo_path": "big.dem",
        "map_name": "de_mirage",
        "player_name": "Fxci",
        "style_name": "beat_sync_60_90",
        "provider": "codex",
        "clips": [
            {
                "clip_id": f"c{i:02d}",
                "source_path": "x",
                "keep": i > 10,
                "order_index": i,
                "trim_start_sec": 1.0,
                "duration_sec": 6.5,
                "kill_offsets_sec": [2.0],
                "reason": "精选高燃片段" if i > 10 else "控制总时长淘汰普通击杀",
            }
            for i in range(1, 21)
        ],
    }
    reconciled = _reconcile_ai_plan(raw_ai, tl, rule_plan, style, provider="codex")
    assert len(reconciled.active_clips) == 10
    assert len([c for c in reconciled.clips if not c.keep]) == 10


def test_toml_injection_rejected_and_atomic_save_json(tmp_path: Path) -> None:
    styles_dir = tmp_path / "styles"
    ensure_style_library(styles_dir)

    evil_style = tmp_path / "evil_style.json"
    evil_bp = StyleBlueprint(name='evil"\n[render]\nencoder = "pwned')
    evil_bp.save_json(evil_style)
    # Atomic save leaves no sibling temp files behind
    assert not list(tmp_path.glob("*.tmp"))

    cfg_path = tmp_path / "cutcut.toml"
    original_toml = 'workspace_dir = "work"\n[director]\ndefault_style = "native"\n'
    cfg_path.write_text(original_toml, encoding="utf-8")

    with pytest.raises(ValueError):
        set_default_style_in_config(str(evil_style), config_path=cfg_path, styles_dir=styles_dir)
    assert cfg_path.read_text(encoding="utf-8") == original_toml

    plan = DirectorPlan(demo_path="demo.dem")
    plan_path = plan.save_json(tmp_path / "director_plan.json")
    assert plan_path.exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_extract_json_payload_scans_prose_braces_and_reexports() -> None:
    from cutcut.director import bridge

    assert extract_json_payload('Note {style}:\n{"a": 1}') == {"a": 1}
    assert extract_json_payload('Prefix {x} and {y}:\n{"a": 1}\nFooter {z}') == {"a": 1}
    assert callable(bridge._terminate_process_tree)
    assert callable(bridge.extract_json_payload)
    assert callable(bridge.to_openai_strict_schema)
    assert callable(bridge._default_runner)
    assert issubclass(bridge.UserCancelledError, RuntimeError)


def test_reconcile_ai_plan_null_fields_clamping_and_seek_lead_in(tmp_path: Path) -> None:
    from cutcut.director.engine import _build_rule_director_plan, _reconcile_ai_plan
    from cutcut.models import HighlightClip, KillMarker, TimelinePlan

    tl = TimelinePlan(
        demo_path="demo.dem",
        map_name="de_mirage",
        target_players=["Fxci"],
        clips=[
            HighlightClip(
                clip_id="c01",
                round_num=1,
                player_steamid="76561198000000001",
                player_name="Fxci",
                start_tick=100,
                end_tick=484,
                duration_sec=6.0,
                trim_start_sec=1.5,
                round_kill_count=3,
                clip_kill_count=3,
                score=40.0,
                recorded_path=str(tmp_path / "c01.mp4"),
                kill_markers=[KillMarker(tick=228, offset_sec=2.0, victim_name="A")],
            ),
            HighlightClip(
                clip_id="c02",
                round_num=2,
                player_steamid="76561198000000001",
                player_name="Fxci",
                start_tick=1000,
                end_tick=1768,
                duration_sec=12.0,
                trim_start_sec=2.5,
                round_kill_count=2,
                clip_kill_count=2,
                score=35.0,
                recorded_path=str(tmp_path / "c02.mp4"),
                kill_markers=[KillMarker(tick=1192, offset_sec=3.0, victim_name="B")],
            ),
        ],
    )
    style = StyleBlueprint(
        name="reconcile_edge",
        effects_enabled=True,
        min_clip_speed=0.95,
        max_clip_speed=1.05,
        min_keep_ratio=0.75,
        outro_slowmo_sec=1.0,
        outro_slowmo_speed=0.5,
    )
    baseline = _build_rule_director_plan(tl, style)

    # 1. `clips: None` raises ValueError cleanly instead of TypeError
    with pytest.raises(ValueError, match="candidate clip_id"):
        _reconcile_ai_plan({"clips": None}, tl, baseline, style, provider="local")

    # 2. Null/out-of-range numeric fields are safely coerced/clamped and >8s restored clip
    # preserves orig.trim_start_sec (2.5s seek lead-in).
    raw_messy = {
        "bgm_volume": 9.5,
        "game_volume": -1.0,
        "bgm_start_offset_sec": None,
        "intro": {"enabled": True, "duration_sec": 99.0, "fade_sec": 5.0},
        "outro": {"enabled": True, "duration_sec": -2.0, "fade_sec": -1.0},
        "clips": [
            {
                "clip_id": "c01",
                "keep": True,
                "order_index": None,
                "trim_start_sec": None,
                "duration_sec": 5.0,
                "speed": None,
                "target_beat_sec": None,
                "tail_slowmo_sec": 9.0,
                "tail_slowmo_speed": 0.05,
                "kill_offsets_sec": [2.0],
            },
            {
                "clip_id": "c02",
                "keep": False,
                "order_index": None,
                "trim_start_sec": 0.0,
                "duration_sec": 12.0,
                "speed": None,
                "reason": "为了控时跳过",
            },
        ],
    }
    plan = _reconcile_ai_plan(raw_messy, tl, baseline, style, provider="local")
    assert plan.bgm_volume == 1.5
    assert plan.game_volume == 0.0
    assert plan.intro.duration_sec == 10.0
    assert plan.outro.duration_sec == 0.0

    c01 = next(c for c in plan.active_clips if c.clip_id == "c01")
    c02 = next(c for c in plan.active_clips if c.clip_id == "c02")
    assert 0.95 <= c01.speed <= 1.05
    assert 0.0 <= c01.tail_slowmo_sec <= 6.0
    assert 0.25 <= c01.tail_slowmo_speed <= 1.0
    # Restored >8s clip c02 preserves orig.trim_start_sec (2.5s) + burst offset (3.0 - 2.0 = 1.0s)
    assert c02.trim_start_sec >= 2.5
    assert c02.trim_start_sec == pytest.approx(3.5)
    assert c02.duration_sec == pytest.approx(4.2)


def test_default_runner_cancel_reaps_subprocess_and_parallel_probe(monkeypatch) -> None:
    import threading

    from cutcut.director import bridge

    spawned: list[subprocess.Popen[str]] = []
    real_popen = subprocess.Popen

    def _tracking_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        if args and isinstance(args[0], list) and args[0] and args[0][0] == sys.executable:
            spawned.append(proc)
        return proc

    monkeypatch.setattr(bridge.subprocess, "Popen", _tracking_popen)
    cancel_ev = threading.Event()
    timer = threading.Timer(0.15, cancel_ev.set)
    timer.start()
    try:
        with pytest.raises(bridge.UserCancelledError):
            _default_runner(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                input_text="payload",
                timeout=10,
                cancel_event=cancel_ev,
            )
    finally:
        timer.cancel()

    assert len(spawned) == 1
    assert spawned[0].poll() is not None

    # Already-exited process must no-op without invoking taskkill
    from cutcut.director import llm_utils

    taskkill_called = False

    def _fail_if_taskkill(*_a, **_kw):
        nonlocal taskkill_called
        taskkill_called = True
        raise AssertionError("taskkill should not run on an already-exited process")

    monkeypatch.setattr(llm_utils.subprocess, "run", _fail_if_taskkill)
    llm_utils.terminate_process_tree(spawned[0])
    assert taskkill_called is False

    runtimes = bridge.probe_director_runtimes(
        DirectorConfig(execution_env="native"),
        which_fn=lambda n: f"C:\\bin\\{n}.exe" if n == "codex" else None,
    )
    assert set(runtimes.keys()) == {"agy", "codex"}
    assert runtimes["agy"] is None
    assert runtimes["codex"] is not None and runtimes["codex"].executable == r"C:\bin\codex.exe"


def test_analyze_audio_pcm_guard_cache_and_chunked_stft_parity(
    tmp_path: Path, monkeypatch
) -> None:
    from cutcut.director import audio as audio_mod

    # 1. Non-multiple-of-4 PCM bytes never raise ValueError in np.frombuffer
    dummy_audio = tmp_path / "song.mp3"
    dummy_audio.write_bytes(b"fake-mp3-bytes")
    raw_pcm = np.zeros(22050, dtype=np.float32).tobytes() + b"\x01\x02\x03"
    assert len(raw_pcm) % 4 == 3
    res_odd = audio_mod.analyze_audio(
        dummy_audio,
        runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=raw_pcm, stderr=b""),
    )
    assert res_odd.duration_sec == 1.0

    # 2. LRU cache hit avoids re-invoking default runner and returns isolated deep copy
    with audio_mod._AUDIO_CACHE_LOCK:
        audio_mod._AUDIO_CACHE.clear()
    calls = 0

    def _counting_run_bytes(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(cmd, 0, stdout=raw_pcm, stderr=b"")

    monkeypatch.setattr(audio_mod, "_run_bytes", _counting_run_bytes)
    first = audio_mod.analyze_audio(dummy_audio)
    first.beats_sec.append(999.0)
    second = audio_mod.analyze_audio(dummy_audio)
    assert calls == 1
    assert 999.0 not in second.beats_sec

    # 3. Chunked STFT across >2048 frames matches single-shot STFT numerically
    sr = 22050
    dur = 35.0  # ~3010 frames -> crosses the 2048-frame chunk boundary
    n = int(sr * dur)
    samples = np.zeros(n, dtype=np.float32)
    step = 60.0 / 120.0
    t = 0.25
    while t < dur - 0.1:
        idx = int(t * sr)
        amp = 1.0 if t >= 18.0 else 0.3
        click_len = min(800, n - idx)
        env = np.exp(-np.linspace(0, 7, click_len, dtype=np.float32))
        tone = np.sin(2 * np.pi * 100.0 * np.arange(click_len) / sr).astype(np.float32)
        samples[idx : idx + click_len] += amp * env * tone
        t += step

    chunked_res = analyze_waveform(samples, sample_rate=sr, audio_path="parity.mp3")
    monkeypatch.setattr(audio_mod, "_STFT_CHUNK_FRAMES", 100000)
    unchunked_res = analyze_waveform(samples, sample_rate=sr, audio_path="parity.mp3")
    assert chunked_res.bpm == unchunked_res.bpm
    assert chunked_res.drop_sec == unchunked_res.drop_sec
    assert chunked_res.beats_sec == unchunked_res.beats_sec
    assert chunked_res.strong_beats_sec == unchunked_res.strong_beats_sec


def test_producer_silent_clip_injection_all_branches_and_produce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cutcut.composer import ffmpeg as ffmpeg_mod

    src = tmp_path / "silent.mp4"
    src.write_bytes(b"video-only")
    out = tmp_path / "prep.mp4"

    # 1. Normal 16:9 (speed == 1.0 and speed != 1.0)
    prod_16 = DirectorProducer(RenderConfig(encoder="h264_nvenc", fps=60))
    for speed in (1.0, 1.25):
        cmd = prod_16.build_prepare_clip_command(
            src,
            out,
            trim_start_sec=0.5,
            duration_sec=4.0,
            speed=speed,
            encoder="h264_nvenc",
            has_audio=False,
        )
        joined = " ".join(cmd)
        assert "anullsrc=channel_layout=stereo:sample_rate=48000" in joined
        assert "-map" in cmd and "1:a" in cmd
        assert "0:a" not in joined

    # 2. 9:16 blur_pad (speed == 1.0 and speed != 1.0)
    prod_blur = DirectorProducer(
        RenderConfig(encoder="h264_nvenc", fps=60),
        aspect_ratio="9:16",
        vertical_layout="blur_pad",
    )
    cmd_blur_1x = prod_blur.build_prepare_clip_command(
        src,
        out,
        trim_start_sec=0.5,
        duration_sec=4.0,
        speed=1.0,
        encoder="h264_nvenc",
        has_audio=False,
    )
    assert "anullsrc=channel_layout=stereo:sample_rate=48000" in " ".join(cmd_blur_1x)
    assert "1:a" in cmd_blur_1x
    assert "0:a" not in " ".join(cmd_blur_1x)

    cmd_blur_fast = prod_blur.build_prepare_clip_command(
        src,
        out,
        trim_start_sec=0.5,
        duration_sec=4.0,
        speed=1.2,
        encoder="h264_nvenc",
        has_audio=False,
    )
    fc_blur_fast = cmd_blur_fast[cmd_blur_fast.index("-filter_complex") + 1]
    assert "anullsrc=channel_layout=stereo:sample_rate=48000" in " ".join(cmd_blur_fast)
    assert "[1:a]atempo=1.200000[aout]" in fc_blur_fast
    assert "0:a" not in " ".join(cmd_blur_fast)

    # 3. tail_slowmo in both linear 16:9 and complex 9:16 blur_pad
    for prod in (prod_16, prod_blur):
        cmd_slow = prod.build_prepare_clip_command(
            src,
            out,
            trim_start_sec=0.5,
            duration_sec=5.0,
            speed=1.02,
            encoder="h264_nvenc",
            tail_slowmo_sec=0.8,
            tail_slowmo_speed=0.5,
            has_audio=False,
        )
        fc_slow = cmd_slow[cmd_slow.index("-filter_complex") + 1]
        assert "anullsrc=channel_layout=stereo:sample_rate=48000" in " ".join(cmd_slow)
        assert "[1:a]asplit=2[as1][as2]" in fc_slow
        assert "0:a" not in " ".join(cmd_slow)

    # 4. Non-dry-run produce() auto-detects silent MP4 via mocked ffprobe
    monkeypatch.setattr(
        ffmpeg_mod,
        "default_ffmpeg_runner",
        lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )

    def _fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if "-show_entries" in cmd:
            payload = json.dumps(
                {
                    "streams": [
                        {"codec_type": "video", "duration": "3.0"},
                        {"codec_type": "audio", "duration": "3.0"},
                    ]
                }
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")
        dest = Path(cmd[-1])
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"mp4")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    plan = DirectorPlan(
        demo_path="silent.dem",
        intro=IntroCardSpec(enabled=False, duration_sec=0.0, fade_sec=0.0),
        outro=OutroCardSpec(enabled=False, duration_sec=0.0, fade_sec=0.0),
        clips=[
            DirectedClipSpec(
                clip_id="c1",
                source_path=str(src),
                order_index=0,
                duration_sec=3.0,
                transition_after="flash_black",
                transition_duration_sec=0.2,
            ),
            DirectedClipSpec(
                clip_id="c2",
                source_path=str(src),
                order_index=1,
                duration_sec=3.0,
                transition_after="hard_cut",
                transition_duration_sec=0.0,
            ),
        ],
    )
    prod_run = DirectorProducer(RenderConfig(encoder="libx264", fps=60), runner=_fake_runner)
    _, cmds = prod_run.produce(plan, tmp_path / "out.mp4", work_dir=tmp_path / "stage")
    for prep_cmd in cmds[:2]:
        joined = " ".join(prep_cmd)
        assert "anullsrc=channel_layout=stereo:sample_rate=48000" in joined
        assert "1:a" in prep_cmd
        assert "0:a" not in joined


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="requires FFmpeg"
)
def test_producer_renders_real_video_only_mp4_with_blur_pad_and_slowmo(tmp_path: Path) -> None:
    silent_src = tmp_path / "video_only.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x90:r=60:d=3",
            "-an",
            "-c:v",
            "libx264",
            str(silent_src),
        ],
        check=True,
    )
    plan = DirectorPlan(
        demo_path="silent_real.dem",
        intro=IntroCardSpec(enabled=False, duration_sec=0.0, fade_sec=0.0),
        outro=OutroCardSpec(enabled=False, duration_sec=0.0, fade_sec=0.0),
        clips=[
            DirectedClipSpec(
                clip_id="s1",
                source_path=str(silent_src),
                order_index=0,
                trim_start_sec=0.2,
                duration_sec=1.2,
                speed=1.2,
                transition_after="flash_black",
                transition_duration_sec=0.15,
            ),
            DirectedClipSpec(
                clip_id="s2",
                source_path=str(silent_src),
                order_index=1,
                trim_start_sec=0.2,
                duration_sec=1.5,
                speed=1.0,
                tail_slowmo_sec=0.5,
                tail_slowmo_speed=0.5,
                transition_after="hard_cut",
                transition_duration_sec=0.0,
            ),
        ],
    )
    prod = DirectorProducer(
        RenderConfig(encoder="libx264", fps=60),
        width=90,
        height=160,
        aspect_ratio="9:16",
        vertical_layout="blur_pad",
    )
    out_mp4, _ = prod.produce(plan, tmp_path / "silent_merged.mp4", work_dir=tmp_path / "stage")
    assert out_mp4.exists()
    assert prod._video_duration(out_mp4, check_audio=True) > 2.5


def test_producer_sanitizes_traversal_clip_ids_inside_staging(tmp_path: Path) -> None:
    plan = DirectorPlan(
        demo_path="evil.dem",
        intro=IntroCardSpec(enabled=False, duration_sec=0.0, fade_sec=0.0),
        outro=OutroCardSpec(enabled=False, duration_sec=0.0, fade_sec=0.0),
        clips=[
            DirectedClipSpec(
                clip_id="../../escape",
                source_path=str(tmp_path / "raw1.mp4"),
                order_index=0,
                duration_sec=3.0,
            ),
            DirectedClipSpec(
                clip_id="../../..",
                source_path=str(tmp_path / "raw2.mp4"),
                order_index=1,
                duration_sec=3.0,
            ),
        ],
    )
    staging = tmp_path / "director_stage"
    prod = DirectorProducer(RenderConfig(encoder="libx264", fps=60))
    _, cmds = prod.produce(plan, tmp_path / "out.mp4", work_dir=staging, dry_run=True)

    staging_root = staging.resolve()
    prep_outputs = [Path(cmd[-1]) for cmd in cmds[:2]]
    assert len({p.name for p in prep_outputs}) == 2
    for p in prep_outputs:
        assert p.resolve().is_relative_to(staging_root)
        assert ".." not in p.name


def test_xfade_boundary_parity_and_beat_alignment_strong_beats_with_tail_slowmo(
    tmp_path: Path,
) -> None:
    import re

    from cutcut.director.producer import _clip_output_duration_sec

    plan = DirectorPlan(
        demo_path="parity.dem",
        intro=IntroCardSpec(enabled=True, duration_sec=1.15, fade_sec=0.2),
        outro=OutroCardSpec(enabled=True, duration_sec=1.8, fade_sec=0.2),
        clips=[
            DirectedClipSpec(
                clip_id="c1",
                source_path=str(tmp_path / "c1.mp4"),
                order_index=0,
                duration_sec=3.33,
                speed=1.03,
                transition_after="hard_cut",
                transition_duration_sec=0.0,
            ),
            DirectedClipSpec(
                clip_id="c2",
                source_path=str(tmp_path / "c2.mp4"),
                order_index=1,
                duration_sec=4.17,
                speed=0.97,
                transition_after="whip_left",
                transition_duration_sec=0.22,
            ),
            DirectedClipSpec(
                clip_id="c3",
                source_path=str(tmp_path / "c3.mp4"),
                order_index=2,
                duration_sec=4.8,
                speed=1.0,
                tail_slowmo_sec=0.9,
                tail_slowmo_speed=0.5,
                transition_after="crossfade",
                transition_duration_sec=0.3,
            ),
        ],
    )

    alignments = compute_clip_beat_alignments(plan, fps=60)
    assert len(alignments) == 3

    prod = DirectorProducer(RenderConfig(encoder="libx264", fps=60))
    segments = [
        (tmp_path / "00_intro.mp4", plan.intro.duration_sec, "flash_black", 0.25),
        *[
            (
                tmp_path / f"{c.clip_id}.mp4",
                _clip_output_duration_sec(c, fps=60),
                c.transition_after,
                c.transition_duration_sec,
            )
            for c in plan.active_clips
        ],
        (tmp_path / "99_outro.mp4", plan.outro.duration_sec, "hard_cut", 0.0),
    ]
    merge_cmd = prod.build_transition_merge_command(segments, tmp_path / "merged.mp4", "libx264")
    fc = merge_cmd[merge_cmd.index("-filter_complex") + 1]
    xfade_offsets = [float(m) for m in re.findall(r"offset=([0-9]+\.[0-9]+)", fc)]
    # 5 segments (intro + 3 clips + outro) => 4 boundaries; first 3 are the 3 clip start times
    assert len(xfade_offsets) == 4
    for row, offset in zip(alignments, xfade_offsets[:3], strict=True):
        assert row.start_sec == pytest.approx(round(offset, 4), abs=1e-6)

    # align_plan_to_beats: prefers strong_beats_sec within max_shift_sec AND respects tail_slowmo
    beats = [1.0, 1.5, 2.0, 2.18, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0]
    strong_beats = [2.0, 4.0]
    plan_align = DirectorPlan(
        demo_path="beats.dem",
        bgm_path=str(tmp_path / "bgm.mp3"),
        bgm_start_offset_sec=0.0,
        bgm_volume=0.8,
        intro=IntroCardSpec(enabled=False, duration_sec=0.0, fade_sec=0.0),
        outro=OutroCardSpec(enabled=False, duration_sec=0.0, fade_sec=0.0),
        clips=[
            DirectedClipSpec(
                clip_id="prefer_strong",
                source_path=str(tmp_path / "p1.mp4"),
                order_index=0,
                trim_start_sec=2.0,
                duration_sec=4.0,
                speed=1.0,
                # kill at 2.15s is closer to weak beat 2.18 (+0.03s) than strong beat 2.0 (-0.15s),
                # but strong beat 2.0 is within max_shift_sec=0.25 so it must lock to 2.0.
                kill_offsets_sec=[2.15],
                transition_after="hard_cut",
                transition_duration_sec=0.0,
            ),
            DirectedClipSpec(
                clip_id="slowmo_guard",
                source_path=str(tmp_path / "p2.mp4"),
                order_index=1,
                trim_start_sec=2.0,
                duration_sec=5.0,
                speed=1.0,
                tail_slowmo_sec=1.5,
                tail_slowmo_speed=0.5,
                # normal_limit = 3.5s, kill at 3.30s -> cannot shift negative beyond -0.05s
                # because kill_offset - shift must stay <= normal_limit - 0.15 = 3.35s!
                kill_offsets_sec=[3.30],
                transition_after="hard_cut",
                transition_duration_sec=0.0,
            ),
        ],
    )
    # Clip 2 starts at 4.0s, kill_bgm=7.30s; strong beat at 7.50s (+0.20s -> shift -0.20s)
    beats_ext = [*beats, 7.50]
    strong_ext = [*strong_beats, 7.50]
    aligned = align_plan_to_beats(
        plan_align, beats_ext, strong_beats_sec=strong_ext, fps=60, max_shift_sec=0.25
    )
    assert aligned[0].target_beat_sec == 2.0
    assert aligned[0].error_ms is not None and abs(aligned[0].error_ms) <= 2.0
    # Second clip's negative shift is clamped by tail_slowmo normal_limit guard
    c2 = plan_align.active_clips[1]
    assert c2.kill_offsets_sec[-1] <= (c2.duration_sec - c2.tail_slowmo_sec - 0.15) + 1e-6
    assert aligned[1].applied_shift_sec == pytest.approx(-0.05, abs=0.005)


def test_favorite_clips_protected_from_rule_culling_and_ai_elimination(tmp_path: Path) -> None:
    from cutcut.director.engine import (
        _build_director_brief,
        _build_director_prompt,
        _build_rule_director_plan,
        _reconcile_ai_plan,
    )

    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])
    assert len(plan.clips) >= 3
    plan.clips = plan.clips[:3]
    for idx, c in enumerate(plan.clips):
        c.recorded_path = str(tmp_path / f"clip{idx + 1:02d}.mp4")
        c.duration_sec = 8.0
        c.selected = True
    # Mark lowest-scoring clip as favorite so budget culling would otherwise drop it
    plan.clips[0].score = 100.0
    plan.clips[1].score = 90.0
    plan.clips[2].score = 5.0
    plan.clips[2].favorite = True

    style = StyleBlueprint(
        name="tight_budget",
        effects_enabled=True,
        intro_duration_sec=0.0,
        outro_duration_sec=0.0,
        min_keep_ratio=0.0,
        target_min_duration_sec=10.0,
        target_max_duration_sec=16.0,
    )

    # 1. Rule director locks favorite clip even when score is lowest and duration budget is tight
    rule_plan = _build_rule_director_plan(plan, style)
    kept_rule_ids = {c.clip_id for c in rule_plan.active_clips}
    assert plan.clips[2].clip_id in kept_rule_ids
    assert plan.clips[0].clip_id in kept_rule_ids
    assert plan.clips[1].clip_id not in kept_rule_ids

    # 2. Brief & prompt expose favorite flag and inject hard constraint only when favorites exist
    brief = _build_director_brief(plan, style, None)
    assert brief["candidate_clips"][2]["favorite"] is True
    assert brief["candidate_clips"][0]["favorite"] is False
    prompt = _build_director_prompt(brief, include_schema=False)
    assert "喜爱片段严禁淘汰" in prompt
    assert plan.clips[2].clip_id in prompt

    no_fav_plan = plan.model_copy(deep=True)
    for c in no_fav_plan.clips:
        c.favorite = False
    prompt_no_fav = _build_director_prompt(
        _build_director_brief(no_fav_plan, style, None), include_schema=False
    )
    assert "喜爱片段严禁淘汰" not in prompt_no_fav

    # 3. _reconcile_ai_plan force-keeps favorite clips when AI drops (even with defect reason)
    #    OR completely omits them, while respecting sub-clip splits where one sub-clip is kept.
    plan.clips[1].favorite = True
    plan.clips[0].favorite = True
    baseline = _build_rule_director_plan(plan, style)
    raw_ai_plan = {
        "reasoning_summary": "AI 精简淘汰",
        "clips": [
            # Favorite clip 0 split into s1 (kept) & s2 (dropped) -> s1 satisfies protection
            {
                "clip_id": f"{plan.clips[0].clip_id}__s1",
                "keep": True,
                "order_index": 0,
                "duration_sec": 3.0,
                "reason": "保留精彩段",
            },
            {
                "clip_id": f"{plan.clips[0].clip_id}__s2",
                "keep": False,
                "order_index": 1,
                "duration_sec": 2.0,
                "reason": "跳过空窗",
            },
            # Favorite clip 1 explicitly dropped by AI with defect reason -> must still be kept!
            {
                "clip_id": plan.clips[1].clip_id,
                "keep": False,
                "order_index": 2,
                "duration_sec": 4.0,
                "reason": "黑屏测试",
            },
            # Favorite clip 2 completely omitted by AI -> must be auto-added as keep=True!
        ],
    }
    reconciled = _reconcile_ai_plan(raw_ai_plan, plan, baseline, style, provider="local")
    kept_by_id = {c.clip_id: c for c in reconciled.active_clips}
    assert f"{plan.clips[0].clip_id}__s1" in kept_by_id
    assert f"{plan.clips[0].clip_id}__s2" not in kept_by_id
    assert plan.clips[1].clip_id in kept_by_id
    assert plan.clips[2].clip_id in kept_by_id
    assert kept_by_id[plan.clips[2].clip_id].source_path == plan.clips[2].recorded_path
    assert "强制保留 2 段用户喜爱片段" in reconciled.reasoning_summary
