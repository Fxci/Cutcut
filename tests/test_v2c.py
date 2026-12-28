"""Unit tests for v2C: 16:9 / 9:16 dual-aspect export and local small-model AI Director."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from typer.testing import CliRunner

import cutcut.cli as cli_module
from cutcut.composer.ffmpeg import (
    FFmpegComposer,
    aspect_output_path,
    build_framing_filter,
    resolve_aspect_dimensions,
    resolve_aspect_targets,
)
from cutcut.config import CutcutConfig, DirectorConfig, RenderConfig
from cutcut.demo.detector import detect_highlights
from cutcut.director.bridge import UserCancelledError, extract_json_payload
from cutcut.director.engine import extract_style_blueprint, generate_director_plan
from cutcut.director.local_llm import probe_local_llm, run_local_llm_prompt, unload_local_llm
from cutcut.director.models import AudioAnalysis, ShotCutSummary
from cutcut.director.producer import DirectorProducer, render_title_card_png
from cutcut.director.styles import build_imported_style
from cutcut.web.app import create_app
from tests.fixtures import build_sample_match


def test_aspect_helpers_and_framing_filters() -> None:
    assert resolve_aspect_targets("16:9") == ["16:9"]
    assert resolve_aspect_targets("9:16") == ["9:16"]
    assert resolve_aspect_targets("both") == ["16:9", "9:16"]
    with pytest.raises(ValueError):
        resolve_aspect_targets("4:3")

    assert resolve_aspect_dimensions("16:9", base_width=1920, base_height=1080) == (1920, 1080)
    assert resolve_aspect_dimensions("9:16", base_width=1920, base_height=1080) == (1080, 1920)
    assert resolve_aspect_dimensions("9:16", base_width=1280, base_height=720) == (720, 1280)

    p = Path("output/movie01/mirage_fragmovie.mp4")
    assert aspect_output_path(p, "16:9") == p
    assert aspect_output_path(p, "9:16") == Path("output/movie01/mirage_fragmovie_9x16.mp4")
    assert aspect_output_path(Path("x_9x16.mp4"), "9:16") == Path("x_9x16.mp4")

    expr_16, complex_16 = build_framing_filter(width=1920, height=1080, aspect_ratio="16:9")
    assert not complex_16
    assert "pad=1920:1080" in expr_16

    expr_crop, complex_crop = build_framing_filter(
        width=1080, height=1920, aspect_ratio="9:16", vertical_layout="crop"
    )
    assert not complex_crop
    assert "crop=1080:1920" in expr_crop

    expr_blur, complex_blur = build_framing_filter(
        width=1080, height=1920, aspect_ratio="9:16", vertical_layout="blur_pad"
    )
    assert complex_blur
    assert "scale=270:480:force_original_aspect_ratio=increase" in expr_blur
    assert "gblur=sigma=6" in expr_blur
    assert "scale=1080:1920:flags=fast_bilinear" in expr_blur
    assert "overlay=(W-w)/2:(H-h)/2" in expr_blur


def test_vertical_title_card_and_producer_9x16_commands(tmp_path: Path) -> None:
    png = render_title_card_png(
        "DE_MIRAGE // VERY LONG PLAYER TITLE TEST",
        "4 HIGHLIGHTS · 14 KILLS · 10 HS",
        tmp_path / "portrait_intro.png",
        width=1080,
        height=1920,
    )
    with Image.open(png) as img:
        assert img.size == (1080, 1920)

    # Default blur_pad 9:16 auto-swaps dimensions and uses complex blur+overlay graph
    prod_blur = DirectorProducer(
        RenderConfig(encoder="h264_nvenc", fps=60),
        aspect_ratio="9:16",
        vertical_layout="blur_pad",
    )
    assert (prod_blur.width, prod_blur.height) == (1080, 1920)

    cmd_normal = prod_blur.build_prepare_clip_command(
        tmp_path / "in.mp4",
        tmp_path / "out.mp4",
        trim_start_sec=0.5,
        duration_sec=4.0,
        speed=1.0,
        encoder="h264_nvenc",
    )
    assert "-filter_complex" in cmd_normal
    fc = cmd_normal[cmd_normal.index("-filter_complex") + 1]
    assert "gblur=sigma=6" in fc
    assert "scale=270:480:force_original_aspect_ratio=increase" in fc
    assert "scale=1080:1920:flags=fast_bilinear" in fc

    cmd_fast_blur = prod_blur.build_prepare_clip_command(
        tmp_path / "in.mp4",
        tmp_path / "out_fast_blur.mp4",
        trim_start_sec=0.5,
        duration_sec=4.0,
        speed=1.2,
        encoder="h264_nvenc",
    )
    fc_fast_blur = cmd_fast_blur[cmd_fast_blur.index("-filter_complex") + 1]
    assert "[0:v]settb=AVTB,setpts=(PTS-STARTPTS)/1.2[vpre]" in fc_fast_blur
    assert "[vpre]split=2[_bg][_fg]" in fc_fast_blur
    assert "scale=270:480:force_original_aspect_ratio=increase" in fc_fast_blur
    assert "gblur=sigma=6" in fc_fast_blur
    assert "scale=1080:1920:flags=fast_bilinear" in fc_fast_blur
    assert "[0:a]atempo=1.200000[aout]" in fc_fast_blur
    assert "-map" in cmd_fast_blur and "[aout]" in cmd_fast_blur

    cmd_slow = prod_blur.build_prepare_clip_command(
        tmp_path / "in.mp4",
        tmp_path / "out_slow.mp4",
        trim_start_sec=0.5,
        duration_sec=5.0,
        speed=1.02,
        encoder="h264_nvenc",
        tail_slowmo_sec=0.8,
        tail_slowmo_speed=0.5,
    )
    fc_slow = cmd_slow[cmd_slow.index("-filter_complex") + 1]
    assert "concat=n=2:v=1:a=1[vpre][acat]" in fc_slow
    assert "gblur=sigma=6" in fc_slow
    assert "flags=fast_bilinear" in fc_slow

    # Crop 9:16 uses linear -vf crop
    prod_crop = DirectorProducer(
        RenderConfig(encoder="libx264", fps=60),
        width=1280,
        height=720,
        aspect_ratio="9:16",
        vertical_layout="crop",
    )
    assert (prod_crop.width, prod_crop.height) == (720, 1280)
    cmd_crop = prod_crop.build_prepare_clip_command(
        tmp_path / "in.mp4",
        tmp_path / "out_crop.mp4",
        trim_start_sec=0.0,
        duration_sec=3.0,
        speed=1.0,
        encoder="libx264",
    )
    assert "-vf" in cmd_crop
    assert "crop=720:1280" in cmd_crop[cmd_crop.index("-vf") + 1]

    # Native FFmpegComposer also reframes 9:16 and avoids stream-copying 16:9 into 9:16
    plan = detect_highlights(build_sample_match(), players_filter=["Fxci"])
    plan.clips = plan.clips[:1]
    plan.clips[0].recorded_path = str(tmp_path / "clip01.mp4")
    composer = FFmpegComposer(RenderConfig(encoder="libx264"))
    _, cmds = composer.compose(
        plan,
        tmp_path / "out_9x16.mp4",
        work_dir=tmp_path / "trimmed_9x16",
        dry_run=True,
        aspect_ratio="9:16",
        vertical_layout="blur_pad",
    )
    assert any(
        "-filter_complex" in c
        and "gblur=sigma=6" in " ".join(c)
        and "flags=fast_bilinear" in " ".join(c)
        for c in cmds
    )


def test_cli_produce_and_render_dual_aspect_dry_run(tmp_path: Path) -> None:
    plan = detect_highlights(build_sample_match(), players_filter=["Fxci"])
    plan.clips = plan.clips[:2]
    for i, c in enumerate(plan.clips, start=1):
        c.recorded_path = str(tmp_path / f"clip{i:02d}.mp4")

    tl_path = plan.save_json(tmp_path / "work" / "mirage" / "timeline.json")
    cfg_path = tmp_path / "cutcut.toml"
    cfg_path.write_text(
        f'workspace_dir = "{(tmp_path / "work").as_posix()}"\n'
        f'output_dir = "{(tmp_path / "output").as_posix()}"\n'
        '[render]\nencoder = "libx264"\n',
        encoding="utf-8",
    )

    runner = CliRunner()
    res_render = runner.invoke(
        cli_module.app,
        [
            "render",
            str(tl_path),
            "--aspect",
            "both",
            "--vertical-layout",
            "crop",
            "--dry-run",
            "--config",
            str(cfg_path),
        ],
    )
    assert res_render.exit_code == 0, res_render.stdout
    assert "crop=1080:1920" in res_render.stdout
    assert "_highlights_9x16.mp4" in res_render.stdout

    # Build a rule director plan and verify `produce --aspect both --dry-run`
    cfg = CutcutConfig.load(cfg_path)
    cfg.director.styles_dir = str(tmp_path / "styles")
    cfg.director.save_dataset = False
    dplan, _ = generate_director_plan(
        plan, cfg, timeline_path=tl_path, style_ref="imported", provider="rule"
    )
    dplan_path = dplan.save_json(tmp_path / "output" / "mirage_director_plan.json")
    res_prod = runner.invoke(
        cli_module.app,
        [
            "produce",
            str(dplan_path),
            "--aspect",
            "both",
            "--vertical-layout",
            "blur_pad",
            "--dry-run",
            "--config",
            str(cfg_path),
        ],
    )
    assert res_prod.exit_code == 0, res_prod.stdout
    assert "gblur=sigma=6" in res_prod.stdout
    assert "flags=fast_bilinear" in res_prod.stdout
    assert "_fragmovie_9x16.mp4" in res_prod.stdout


def test_extract_json_strips_qwen3_think_blocks() -> None:
    raw = (
        "<think>\nLet me pick the best clips and align to strong beats.\n</think>\n"
        '{"ok": true, "n": 3}'
    )
    assert extract_json_payload(raw) == {"ok": True, "n": 3}


def test_probe_local_llm_states() -> None:
    cfg = DirectorConfig(
        provider="local", local_base_url="http://127.0.0.1:11434", local_model="qwen3:8b"
    )
    # 1. Online with model present
    st_ok = probe_local_llm(
        cfg,
        http_requester=lambda m, u, p, h, t: (
            200,
            json.dumps({"data": [{"id": "qwen3:8b"}, {"id": "gemma3:12b"}]}),
        ),
    )
    assert st_ok.online is True
    assert st_ok.model_found is True
    assert st_ok.base_url == "http://127.0.0.1:11434/v1"

    # 2. Online but configured model missing
    st_missing = probe_local_llm(
        cfg,
        http_requester=lambda m, u, p, h, t: (
            200,
            json.dumps({"data": [{"id": "llama3.1:8b"}]}),
        ),
    )
    assert st_missing.online is True
    assert st_missing.model_found is False
    assert "llama3.1:8b" in st_missing.detail

    # 3. Offline server
    def _refused(*_: object) -> tuple[int, str]:
        raise OSError("connection refused")

    st_off = probe_local_llm(cfg, http_requester=_refused)
    assert st_off.online is False
    assert st_off.model_found is False


def test_local_llm_director_schema_fallback_self_repair_and_vision(tmp_path: Path) -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips = plan.clips[:2]
    for i, c in enumerate(plan.clips, start=1):
        c.recorded_path = str(tmp_path / f"clip{i:02d}.mp4")

    cfg = CutcutConfig(
        workspace_dir=str(tmp_path / "work"),
        output_dir=str(tmp_path / "output"),
    )
    cfg.director.provider = "local"
    cfg.director.local_model = "qwen3:8b"
    cfg.director.styles_dir = str(tmp_path / "styles")
    cfg.director.save_dataset = False

    # Prepare a custom style with non-default mix volumes to verify backfill
    bp = build_imported_style().model_copy(
        update={
            "name": "local_test_style",
            "status": "ready",
            "bgm_volume": 0.72,
            "game_volume": 0.65,
        }
    )
    bp.save_json(tmp_path / "styles" / "local_test_style.json")

    bgm_file = tmp_path / "bgm.mp3"
    bgm_file.write_bytes(b"fake")
    dense_beats = [round(i * 0.4, 3) for i in range(600)]
    bgm_info = AudioAnalysis(
        audio_path=str(bgm_file),
        duration_sec=240.0,
        bpm=150.0,
        beats_sec=dense_beats,
        strong_beats_sec=dense_beats[::4],
        drop_sec=40.0,
        high_energy_windows=[(40.0, 90.0)],
    )

    calls: list[dict[str, Any]] = []
    unload_calls: list[dict[str, Any]] = []

    def fake_http(
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, str]:
        assert method == "POST"
        assert payload is not None
        if url.endswith("/api/generate"):
            unload_calls.append(payload)
            return 200, '{"done": true}'
        assert url.endswith("/v1/chat/completions")
        calls.append(payload)

        # Call 1: Simulate server rejecting strict json_schema (HTTP 400) -> fallback to json_object
        if len(calls) == 1:
            assert payload["response_format"]["type"] == "json_schema"
            return 400, '{"error": "json_schema unsupported"}'

        # Call 2: Simulate small model emitting invalid empty clips -> triggers 1-shot self-repair
        if len(calls) == 2:
            assert payload["response_format"]["type"] == "json_object"
            return 200, json.dumps(
                {"choices": [{"message": {"content": "<think>oops</think>{\"clips\": []}"}}]}
            )

        # Call 3 (repair json_schema rejected) -> Call 4 (repair json_object succeeds!)
        if len(calls) == 3:
            return 400, '{"error": "json_schema unsupported"}'

        good_reply = {
            "bgm_start_offset_sec": 12.0,
            "reasoning_summary": "本地小模型 Qwen3 完成编排",
            "intro": {
                "enabled": True,
                "duration_sec": 2.0,
                "title": "LOCAL CUT",
                "subtitle": "FXCI",
            },
            "outro": {
                "enabled": True,
                "duration_sec": 2.0,
                "title": "GG",
                "subtitle": "LOCAL",
            },
            "clips": [
                {
                    "clip_id": plan.clips[0].clip_id,
                    "keep": True,
                    "order_index": 0,
                    "trim_start_sec": 0.5,
                    "duration_sec": 4.2,
                    "speed": 1.0,
                    "target_beat_sec": 16.0,
                    "transition_after": "fade",  # non-canonical enum -> coerced to flash_black
                    "transition_duration_sec": 0.2,
                    "kill_offsets_sec": [1.5, 3.0],
                    "reason": "高燃 4K 开场",
                },
                {
                    "clip_id": plan.clips[1].clip_id,
                    "keep": True,
                    "order_index": 1,
                    "trim_start_sec": 0.2,
                    "duration_sec": 3.8,
                    "speed": 1.0,
                    "target_beat_sec": 20.0,
                    "transition_after": "hard_cut",
                    "transition_duration_sec": 0.0,
                    "kill_offsets_sec": [1.2],
                    "reason": "收尾连杀",
                },
            ],
        }
        return 200, json.dumps(
            {
                "choices": [
                    {"message": {"content": f"<think>fixed</think>\n{json.dumps(good_reply)}"}}
                ]
            }
        )

    director_plan, kit = generate_director_plan(
        plan,
        cfg,
        bgm_path=bgm_file,
        style_ref="local_test_style",
        provider="local",
        work_dir=tmp_path / "work" / "local_run",
        local_http_requester=fake_http,
        bgm_analyzer=lambda _: bgm_info,
    )
    assert kit is None
    assert director_plan.provider == "local"
    assert director_plan.bgm_volume == 0.72
    assert director_plan.game_volume == 0.65
    assert director_plan.clips[0].transition_after == "flash_black"
    assert len(calls) == 4
    # Verify compact beat cap (<=200 beats around drop_sec=40s) omits far-tail beats (e.g. 239.6s)
    user_msg = calls[0]["messages"][1]["content"]
    assert "239.6" not in user_msg
    assert len(user_msg) < 25000
    # Verify Ollama keep_alive=0 unload was sent right after inference finished
    assert unload_calls == [{"model": "qwen3:8b", "keep_alive": 0}]


def test_local_llm_unloads_ollama_even_on_error_and_can_be_disabled(tmp_path: Path) -> None:
    cfg = DirectorConfig(
        provider="local",
        local_base_url="http://127.0.0.1:11434/v1",
        local_model="qwen3:14b",
        local_unload_after=True,
    )
    unloads: list[tuple[str, dict[str, Any] | None]] = []

    def failing_http(
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, str]:
        if url.endswith("/api/generate"):
            unloads.append((url, payload))
            return 200, '{"done": true}'
        return 500, "boom"

    with pytest.raises(RuntimeError):
        run_local_llm_prompt(
            "test",
            cfg,
            work_dir=tmp_path / "err_run",
            http_requester=failing_http,
        )
    assert unloads == [
        ("http://127.0.0.1:11434/api/generate", {"model": "qwen3:14b", "keep_alive": 0})
    ]

    # Direct unload helper returns False gracefully on non-Ollama 404
    assert (
        unload_local_llm(cfg, http_requester=lambda *_: (404, "not found"))
        is False
    )


def test_local_llm_vision_style_extract_and_cancel(tmp_path: Path) -> None:
    cfg = CutcutConfig(workspace_dir=str(tmp_path / "work"))
    cfg.director.provider = "local"
    cfg.director.local_vision = True
    cfg.director.styles_dir = str(tmp_path / "styles")

    # Vision payload attaches base64 JPEG
    sheet = tmp_path / "sheet.jpg"
    Image.new("RGB", (64, 36), color=(10, 20, 30)).save(sheet, format="JPEG")
    seen_payloads: list[dict[str, Any]] = []

    def ok_vision_http(
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, str]:
        assert payload is not None
        seen_payloads.append(payload)
        return 200, json.dumps({"choices": [{"message": {"content": '{"hello": "world"}'}}]})

    parsed, _ = run_local_llm_prompt(
        "return json",
        cfg.director,
        work_dir=tmp_path / "w",
        image_files=[sheet],
        http_requester=ok_vision_http,
    )
    assert parsed == {"hello": "world"}
    user_parts = seen_payloads[0]["messages"][1]["content"]
    assert isinstance(user_parts, list)
    assert any(p.get("type") == "image_url" for p in user_parts)

    # Cancel event interrupts waiting request promptly
    cancel_ev = threading.Event()
    cancel_ev.set()
    with pytest.raises(UserCancelledError):
        run_local_llm_prompt(
            "slow",
            cfg.director,
            work_dir=tmp_path / "w2",
            http_requester=lambda *_: (200, "{}"),
            cancel_event=cancel_ev,
        )

    # Style extraction via local LLM
    ref_mp4 = tmp_path / "ref.mp4"
    ref_mp4.write_bytes(b"fake")
    bp, saved_path, kit = extract_style_blueprint(
        [ref_mp4],
        "local_montage",
        cfg,
        provider="local",
        analyze_video_fn=lambda p: ShotCutSummary(
            video_path=str(p), duration_sec=60.0, cuts_sec=[2.0, 5.0], avg_shot_sec=3.0, bpm=135.0
        ),
        local_http_requester=lambda *_: (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "description": "本地提炼快节奏风格",
                                        "avg_shot_sec": 3.0,
                                        "hard_cut_ratio": 0.8,
                                        "ordering_strategy": "climax_at_drop",
                                        "preferred_transitions": ["hard_cut", "flash_white"],
                                    }
                                )
                            }
                        }
                    ]
                }
            ),
        ),
    )
    assert kit is None
    assert saved_path.exists()
    assert bp.name == "local_montage"
    assert bp.status == "ready"


def test_web_produce_both_aspects_dry_run_and_local_doctor(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = CutcutConfig(
        workspace_dir=str(tmp_path / "work"),
        video_dir=str(tmp_path / "video"),
        output_dir=str(tmp_path / "output"),
    )
    cfg.director.styles_dir = str(tmp_path / "styles")
    cfg.director.local_base_url = "http://127.0.0.1:1"  # unreachable port for fast offline test

    plan = detect_highlights(build_sample_match(), players_filter=["Fxci"])
    plan.clips = plan.clips[:1]
    plan.clips[0].recorded_path = str(tmp_path / "video" / "clip01.mp4")
    tl_path = plan.save_json(tmp_path / "work" / "mirage" / "timeline.json")

    app = create_app(cfg)
    client = TestClient(app)

    doc = client.get("/api/doctor").json()
    dir_item = next(it for it in doc["items"] if it["key"] == "director")
    assert "本地小模型" in dir_item["label"]

    resp = client.post(
        "/api/jobs/produce",
        json={
            "timeline_paths": [str(tl_path)],
            "quality_preset": "share",
            "encoder": "libx264",
            "aspect_ratio": "both",
            "vertical_layout": "blur_pad",
            "dry_run": True,
        },
    )
    assert resp.status_code == 200, resp.text
    job_id = resp.json()["job_id"]

    # Poll until completed (dry-run finishes almost immediately)
    import time

    for _ in range(50):
        st = client.get(f"/api/jobs/{job_id}").json()
        if st["status"] in ("completed", "failed"):
            break
        time.sleep(0.05)

    assert st["status"] == "completed", st
    out_paths = st["result_data"]["output_paths"]
    assert len(out_paths) == 2
    assert any(p.endswith("_highlights.mp4") for p in out_paths)
    assert any(p.endswith("_highlights_9x16.mp4") for p in out_paths)


def test_local_llm_midflight_cancel_closes_socket_and_managed_server_teardown(
    tmp_path: Path, monkeypatch
) -> None:
    import socket
    import subprocess
    import sys
    import time

    from cutcut.director import local_llm
    from cutcut.director.engine import _build_director_brief, _build_director_prompt

    # 1. URL scheme and port validation reject non-http/https schemes and bad ports
    for bad_url in (
        "file:///etc/passwd",
        "ftp://127.0.0.1:11434/v1",
        "http:///nohost",
        "http://127.0.0.1:abc/v1",
        "http://127.0.0.1:99999/v1",
    ):
        with pytest.raises(ValueError):
            local_llm.normalize_openai_base_url(bad_url)

    # 1b. Remote endpoint preserves configured proxy by falling back to _default_http_requester
    proxied_calls: list[str] = []

    def _fake_default_http(
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        headers: dict[str, str],
        timeout_sec: float,
    ) -> tuple[int, str]:
        proxied_calls.append(url)
        return 200, '{"choices": [{"message": {"content": "{\\"ok\\": true}"}}]}'

    with monkeypatch.context() as mp:
        mp.setattr(
            local_llm.urllib.request,
            "getproxies",
            lambda: {"http": "http://proxy.local:8080"},
        )
        mp.setattr(local_llm, "_default_http_requester", _fake_default_http)
        code, _ = local_llm._request_with_hooks(
            None,
            "http://remote-llm.example.com:8080/v1/chat/completions",
            {"model": "qwen3:8b"},
            {"Content-Type": "application/json"},
            timeout_sec=5,
        )
    assert code == 200
    assert proxied_calls == ["http://remote-llm.example.com:8080/v1/chat/completions"]

    # 2. Local prompt omits tail_slowmo_sec rule to stay consistent with lean strict schema
    plan = detect_highlights(build_sample_match(), players_filter=["Fxci"])
    style = build_imported_style().model_copy(update={"outro_slowmo_sec": 1.2})
    brief = _build_director_brief(plan, style, None, compact_beats=True)
    local_prompt = _build_director_prompt(
        brief, mode="fast", include_schema=False, include_tail_slowmo_rule=False
    )
    assert "tail_slowmo_sec" not in local_prompt

    # 3. Mid-flight cancel against a real stalling local TCP stub closes socket promptly
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    req_received = threading.Event()
    client_closed = threading.Event()
    closed_ts: list[float] = []

    def _stall_server() -> None:
        srv.settimeout(5.0)
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(5.0)
            try:
                data = conn.recv(4096)
                if data:
                    req_received.set()
                while True:
                    chunk = conn.recv(1024)
                    if not chunk:
                        break
            except OSError:
                pass
            finally:
                closed_ts.append(time.monotonic())
                client_closed.set()

    srv_thread = threading.Thread(target=_stall_server, daemon=True)
    srv_thread.start()

    cancel_ev = threading.Event()
    cancel_ts: list[float] = []

    def _trigger_cancel() -> None:
        if req_received.wait(timeout=3.0):
            cancel_ts.append(time.monotonic())
            cancel_ev.set()

    cancel_thread = threading.Thread(target=_trigger_cancel, daemon=True)
    cancel_thread.start()

    cfg = DirectorConfig(
        provider="local",
        local_base_url=f"http://127.0.0.1:{port}/v1",
        local_model="qwen3:8b",
        local_unload_after=False,
        timeout_sec=30,
    )
    try:
        with pytest.raises(UserCancelledError):
            run_local_llm_prompt(
                "stalling request",
                cfg,
                work_dir=tmp_path / "stall_cancel",
                cancel_event=cancel_ev,
            )
    finally:
        srv.close()
        cancel_thread.join(timeout=2.0)
        srv_thread.join(timeout=3.0)

    assert req_received.is_set()
    assert client_closed.is_set()
    assert cancel_ts and closed_ts
    assert closed_ts[0] - cancel_ts[0] < 2.0

    # 4. _managed_local_server terminates and reaps its spawned server process on exit
    spawned: list[subprocess.Popen[Any]] = []
    real_popen = subprocess.Popen

    def _track_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = real_popen(*args, **kwargs)
        if args and isinstance(args[0], list) and args[0] and args[0][0] == sys.executable:
            spawned.append(proc)
        return proc

    monkeypatch.setattr(local_llm.subprocess, "Popen", _track_popen)

    probe_calls = 0

    def _probe_http(*_: Any) -> tuple[int, str]:
        nonlocal probe_calls
        probe_calls += 1
        if probe_calls == 1:
            raise OSError("offline initially")
        return 200, json.dumps({"data": [{"id": "qwen3:8b"}]})

    managed_cfg = DirectorConfig(
        provider="local",
        local_base_url="http://127.0.0.1:11434/v1",
        local_model="qwen3:8b",
        local_server_cmd=[sys.executable, "-c", "import time; time.sleep(30)"],
    )
    with local_llm._managed_local_server(managed_cfg, http_requester=_probe_http):
        assert len(spawned) == 1
        assert spawned[0].poll() is None

    assert spawned[0].poll() is not None
