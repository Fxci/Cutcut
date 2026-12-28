"""Offline API and timeline service tests for the Cutcut Web Timeline Studio."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from cutcut.config import CutcutConfig
from cutcut.director.models import (
    DirectedClipSpec,
    DirectorPlan,
    IntroCardSpec,
    OutroCardSpec,
)
from cutcut.models import HighlightClip, KillMarker, TimelinePlan
from cutcut.web.app import create_app
from cutcut.web.service import MatchTimelineService
from tests.fixtures import build_sample_match, sec


def _make_test_client(tmp_path: Path) -> tuple[TestClient, Path, list[int]]:
    demo_file = tmp_path / "mirage_sample.dem"
    demo_file.write_bytes(b"HL2DEMO")

    parse_calls: list[int] = []

    def fake_parser(path: str | Path):
        parse_calls.append(1)
        match = build_sample_match()
        match.demo_path = str(path)
        return match

    cfg = CutcutConfig(workspace_dir=str(tmp_path / "out"))
    cfg.render.encoder = "h264_nvenc"
    svc = MatchTimelineService(cfg, parser_fn=fake_parser)
    app = create_app(cfg, initial_demo=str(demo_file), service=svc)
    return TestClient(app), demo_file, parse_calls


def test_web_serves_static_ui_and_bootstrap(tmp_path: Path) -> None:
    client, demo_file, _ = _make_test_client(tmp_path)

    resp_index = client.get("/")
    assert resp_index.status_code == 200
    assert "Cutcut" in resp_index.text
    assert "no-store" in resp_index.headers.get("cache-control", "")

    resp_css = client.get("/static/style.css")
    assert resp_css.status_code == 200
    assert "no-store" in resp_css.headers.get("cache-control", "")

    resp_js = client.get("/static/app.js")
    assert resp_js.status_code == 200
    assert "no-store" in resp_js.headers.get("cache-control", "")

    boot = client.get("/api/bootstrap").json()
    assert boot["initial_demo"] == str(demo_file)
    assert "default_rules" in boot


def test_load_demo_returns_all_player_kills_deaths_and_caches_match(tmp_path: Path) -> None:
    client, demo_file, parse_calls = _make_test_client(tmp_path)

    resp = client.post(
        "/api/load-demo",
        json={"demo_path": str(demo_file), "player": "Fxci", "use_saved_timeline": False},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["map_name"] == "de_mirage"
    assert data["selected_player"]["name"] == "Fxci"
    assert len(data["rounds"]) == 5  # Warmup Round 0 skipped
    assert len(data["clips"]) == 4  # Default auto highlights preserved

    rounds_by_num = {r["round_num"]: r for r in data["rounds"]}

    # Round 3 was NOT an auto highlight (2K + TK + suicide), but BOTH valid kills AND
    # Fxci's death must still appear on the visual timeline!
    r3 = rounds_by_num[3]
    assert len(r3["kills"]) == 2
    assert len(r3["deaths"]) == 1
    assert r3["deaths"][0]["kind"] == "death"
    assert r3["deaths"][0]["is_suicide"] is True
    assert r3["deaths"][0]["tick"] == sec(225.0)

    # Round 5: Fxci got 0 kills and was killed by donk at 378s -> death marker must show!
    r5 = rounds_by_num[5]
    assert len(r5["kills"]) == 0
    assert len(r5["deaths"]) == 1
    assert r5["deaths"][0]["other_player"] == "donk"
    assert r5["deaths"][0]["headshot"] is True
    assert r5["deaths"][0]["tick"] == sec(378.0)

    # Switching to donk should reuse the cached MatchData without re-parsing
    donk_sid = next(p["steamid"] for p in data["players"] if p["name"] == "donk")
    resp_donk = client.post(
        "/api/player-view",
        json={"demo_path": str(demo_file), "player_steamid": donk_sid},
    )
    assert resp_donk.status_code == 200
    donk_data = resp_donk.json()
    assert donk_data["selected_player"]["name"] == "donk"
    assert len(donk_data["clips"]) == 1
    assert "ACE" in donk_data["clips"][0]["tags"]
    assert len(parse_calls) == 1


def test_manual_clip_create_trim_merge_split_and_save(tmp_path: Path) -> None:
    client, demo_file, _ = _make_test_client(tmp_path)
    loaded = client.post(
        "/api/load-demo",
        json={"demo_path": str(demo_file), "player": "Fxci", "use_saved_timeline": False},
    ).json()
    fxci_sid = loaded["selected_player"]["steamid"]

    # 1. Click Round 3 second kill (221.5s) -> creates manual clip clamped near death (225s)
    r3_kill_tick = sec(221.5)
    created = client.post(
        "/api/clips/from-event",
        json={
            "demo_path": str(demo_file),
            "player_steamid": fxci_sid,
            "anchor_tick": r3_kill_tick,
            "pre_roll_sec": 3.5,
            "post_roll_sec": 10.0,  # Intentionally large; should clamp near death @ 225s + 1.2s
        },
    ).json()
    assert created["source"] == "manual"
    assert created["round_num"] == 3
    assert created["clip_kill_count"] == 2
    assert created["end_tick"] <= sec(226.5)

    # 2. Trim start earlier by 2s and verify kill_markers offset_sec updates accurately
    created["start_tick"] -= sec(2.0)
    recalc = client.post(
        "/api/clips/recalculate",
        json={"demo_path": str(demo_file), "clip": created},
    ).json()
    assert recalc["kill_markers"][0]["offset_sec"] > created["kill_markers"][0]["offset_sec"]

    # 3. Merge Round 2 Part 1 & Part 2 into one continuous 4K clip
    r2_clips = [c for c in loaded["clips"] if c["round_num"] == 2]
    assert len(r2_clips) == 2
    merged = client.post(
        "/api/clips/merge",
        json={"demo_path": str(demo_file), "clip_a": r2_clips[0], "clip_b": r2_clips[1]},
    ).json()
    assert merged["clip_kill_count"] == 4
    assert merged["start_tick"] == r2_clips[0]["start_tick"]
    assert merged["end_tick"] == r2_clips[1]["end_tick"]

    # 4. Split merged clip in half
    mid = (merged["start_tick"] + merged["end_tick"]) // 2
    split_res = client.post(
        "/api/clips/split",
        json={"demo_path": str(demo_file), "clip": merged, "split_tick": mid},
    ).json()
    assert len(split_res) == 2
    assert split_res[0]["end_tick"] == mid
    assert split_res[1]["start_tick"] == mid
    assert split_res[0]["clip_kill_count"] + split_res[1]["clip_kill_count"] == 4

    # 5. Save timeline.json and verify reload with use_saved_timeline=True restores manual edits
    save_res = client.post(
        "/api/timeline/save",
        json={
            "demo_path": str(demo_file),
            "player_steamid": fxci_sid,
            "clips": [recalc, merged],
        },
    ).json()
    assert save_res["selected_count"] == 2
    assert Path(save_res["timeline_path"]).exists()

    reloaded = client.post(
        "/api/load-demo",
        json={"demo_path": str(demo_file), "player": "Fxci", "use_saved_timeline": True},
    ).json()
    assert len(reloaded["clips"]) == 2
    assert all(c["source"] == "manual" for c in reloaded["clips"])


def test_async_dry_run_pipeline_job_and_sse_stream(tmp_path: Path) -> None:
    client, demo_file, _ = _make_test_client(tmp_path)
    loaded = client.post(
        "/api/load-demo",
        json={"demo_path": str(demo_file), "player": "Fxci", "use_saved_timeline": False},
    ).json()
    fxci_sid = loaded["selected_player"]["steamid"]

    job = client.post(
        "/api/jobs/run",
        json={
            "demo_path": str(demo_file),
            "player_steamid": fxci_sid,
            "clips": loaded["clips"][:2],
            "dry_run": True,
        },
    ).json()
    job_id = job["job_id"]

    final_status = None
    for _ in range(40):
        status = client.get(f"/api/jobs/{job_id}").json()
        if status["status"] in ("completed", "failed"):
            final_status = status
            break
        time.sleep(0.05)

    assert final_status is not None
    assert final_status["status"] == "completed", final_status
    assert final_status["progress"] == 1.0
    assert final_status["timeline_path"] is not None
    assert Path(final_status["timeline_path"]).exists()

    # Verify SSE endpoint emits valid JSON event frames and terminates on completed job
    sse = client.get(f"/api/jobs/{job_id}/events")
    assert sse.status_code == 200
    data_lines = [line[6:] for line in sse.text.splitlines() if line.startswith("data: ")]
    assert data_lines
    last_event = json.loads(data_lines[-1])
    assert last_event["status"] == "completed"


def _wait_job(client: TestClient, job_id: str) -> dict:
    for _ in range(80):
        st = client.get(f"/api/jobs/{job_id}").json()
        if st["status"] in ("completed", "failed"):
            return st
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not finish in time")


def _seed_studio_project(ws_root: Path) -> tuple[Path, Path]:
    proj_dir = ws_root / "compilation_2matches"
    proj_dir.mkdir(parents=True, exist_ok=True)
    tl = TimelinePlan(
        game="cs2",
        demo_path="compilation_2matches",
        map_name="2 MATCHES",
        tickrate=64.0,
        target_players=["Fxci"],
        source_demos=["demo01.dem", "demo02.dem"],
        source_maps=["de_ancient", "de_mirage"],
        clips=[
            HighlightClip(
                clip_id="m01_r05_fxci_3k",
                round_num=5,
                player_steamid="76561198000000001",
                player_name="Fxci",
                start_tick=640,
                end_tick=1280,
                duration_sec=10.0,
                round_kill_count=3,
                clip_kill_count=3,
                headshot_count=2,
                score=42.0,
                tags=["3K", "2HS"],
                title="[de_ancient] R05 | Fxci | 3K",
                kill_markers=[
                    KillMarker(
                        tick=960,
                        offset_sec=5.0,
                        victim_name="enemy1",
                        weapon="ak47",
                        headshot=True,
                    )
                ],
                selected=True,
                source_match_index=1,
                source_map_name="de_ancient",
            ),
            HighlightClip(
                clip_id="m02_r10_fxci_ace",
                round_num=10,
                player_steamid="76561198000000001",
                player_name="Fxci",
                start_tick=1280,
                end_tick=1920,
                duration_sec=10.0,
                round_kill_count=5,
                clip_kill_count=5,
                headshot_count=3,
                score=85.0,
                tags=["ACE", "3HS"],
                title="[de_mirage] R10 | Fxci | ACE",
                kill_markers=[
                    KillMarker(
                        tick=1600,
                        offset_sec=5.0,
                        victim_name="enemy2",
                        weapon="ak47",
                        headshot=True,
                    )
                ],
                selected=True,
                source_match_index=2,
                source_map_name="de_mirage",
            ),
        ],
    )
    tl_path = tl.save_json(proj_dir / "timeline.json")

    plan = DirectorPlan(
        timeline_path=str(tl_path),
        demo_path="compilation_2matches",
        map_name="2 MATCHES",
        player_name="Fxci",
        style_name="beat_sync",
        provider="codex",
        bgm_path="bgm/track01.mp3",
        bgm_start_offset_sec=80.0,
        bgm_volume=0.8,
        intro=IntroCardSpec(enabled=False, duration_sec=0.0),
        outro=OutroCardSpec(enabled=False, duration_sec=0.0),
        clips=[
            DirectedClipSpec(
                clip_id="m01_r05_fxci_3k",
                title="[de_ancient] R05 | Fxci | 3K",
                round_num=5,
                source_path="raw1.mp4",
                order_index=1,
                keep=True,
                trim_start_sec=3.0,
                duration_sec=4.0,
                speed=1.0,
                kill_offsets_sec=[2.0],
                target_beat_sec=82.0,
                reason="古堡三杀开场",
            ),
            DirectedClipSpec(
                clip_id="m02_r10_fxci_ace",
                title="[de_mirage] R10 | Fxci | ACE",
                round_num=10,
                source_path="raw2.mp4",
                order_index=2,
                keep=True,
                trim_start_sec=3.0,
                duration_sec=4.0,
                speed=1.0,
                kill_offsets_sec=[2.0],
                target_beat_sec=86.0,
                reason="荒漠迷城五杀副歌压轴",
            ),
        ],
    )
    plan_path = plan.save_json(proj_dir / "director_plan.json")

    # Generate an offline contact sheet matching `build_contact_sheets` layout (3x2 grid)
    sheet = Image.new("RGB", (1000, 500), color=(48, 86, 128))
    sheet.save(proj_dir / "director_contact_sheet_p1.jpg", format="JPEG")
    return tl_path, plan_path


def test_studio_bootstrap_doctor_workspace_and_thumb_security(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    # Seed a legacy project under `output/` while config points to 3-tier `work/` + `output/`
    out_root = tmp_path / "output"
    tl_path, plan_path = _seed_studio_project(out_root)

    cfg = CutcutConfig(
        workspace_dir=str(tmp_path / "work"),
        video_dir=str(tmp_path / "video"),
        output_dir=str(out_root),
    )
    cfg.director.styles_dir = str(tmp_path / "styles")
    app = create_app(cfg)
    client = TestClient(app)

    boot = client.get("/api/bootstrap").json()
    assert len(boot["workspace_projects"]) == 1
    assert boot["workspace_projects"][0]["kind"] == "compilation"
    assert any(s["name"] == "native" for s in boot["styles"])

    doc = client.get("/api/doctor")
    assert doc.status_code == 200
    doc_data = doc.json()
    assert doc_data["total_count"] == 4
    assert {it["key"] for it in doc_data["items"]} == {"ffmpeg", "cs2", "recorder", "director"}

    # Fallback OBS backend restores the OBS WebSocket diagnostic item
    obs_cfg = cfg.model_copy(deep=True)
    obs_cfg.recorder.backend = "obs"
    obs_client = TestClient(create_app(obs_cfg))
    obs_doc = obs_client.get("/api/doctor").json()
    assert {it["key"] for it in obs_doc["items"]} == {"ffmpeg", "cs2", "obs", "director"}

    ws = client.post(
        "/api/studio/load-workspace",
        json={"director_plan_path": str(plan_path)},
    )
    assert ws.status_code == 200, ws.text
    ws_data = ws.json()
    assert ws_data["timeline_path"] == str(tl_path.resolve())
    assert len(ws_data["alignments"]) == 2
    assert "m01_r05_fxci_3k" in ws_data["thumb_urls"]

    # Offline contact-sheet crop thumbnail succeeds
    thumb_resp = client.get(ws_data["thumb_urls"]["m01_r05_fxci_3k"])
    assert thumb_resp.status_code == 200
    assert thumb_resp.headers["content-type"].startswith("image/jpeg")

    # Path traversal outside workspace_dir must be rejected
    bad_thumb = client.get("/api/studio/thumb?project=..&clip_id=m01_r05_fxci_3k")
    assert bad_thumb.status_code == 404


def test_studio_plan_save_beat_preview_and_style_use(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    ws_root = tmp_path / "out"
    tl_path, plan_path = _seed_studio_project(ws_root)

    cfg = CutcutConfig(workspace_dir=str(ws_root))
    cfg.director.styles_dir = str(tmp_path / "styles")
    client = TestClient(create_app(cfg))

    ws_data = client.post(
        "/api/studio/load-workspace",
        json={"director_plan_path": str(plan_path)},
    ).json()

    # Beat preview shifts timing without mutating on-disk plan
    preview = client.post(
        "/api/studio/beat-preview",
        json={"plan": ws_data["plan"], "bgm_shift_sec": 0.05, "snap_beats": False, "fps": 60},
    )
    assert preview.status_code == 200
    rows = preview.json()
    assert len(rows) == 2
    assert rows[0]["error_ms"] == 50.0

    # Toggle clip keep=False and persist via /api/studio/plan/save
    ws_data["plan"]["clips"][0]["keep"] = False
    save_resp = client.post(
        "/api/studio/plan/save",
        json={
            "timeline_path": str(tl_path),
            "director_plan_path": str(plan_path),
            "timeline_selected": {"m01_r05_fxci_3k": False},
            "plan": ws_data["plan"],
        },
    )
    assert save_resp.status_code == 200
    reloaded_plan = DirectorPlan.load_json(plan_path)
    assert reloaded_plan.clips[0].keep is False
    assert TimelinePlan.load_json(tl_path).clips[0].selected is False

    # Switch default style safely inside tmp_path
    use_resp = client.post("/api/styles/use", json={"style_name": "native"})
    assert use_resp.status_code == 200
    assert use_resp.json()["style"]["name"] == "native"
    assert (tmp_path / "cutcut.toml").exists()


def test_studio_async_jobs_analyze_record_direct_and_produce_dry_run(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    demo1 = tmp_path / "match1.dem"
    demo2 = tmp_path / "match2.dem"
    demo1.write_bytes(b"HL2DEMO")
    demo2.write_bytes(b"HL2DEMO")

    def fake_parser(path: str | Path):
        match = build_sample_match()
        match.demo_path = str(path)
        return match

    cfg = CutcutConfig(workspace_dir=str(tmp_path / "work"))
    cfg.director.styles_dir = str(tmp_path / "styles")
    svc = MatchTimelineService(cfg, parser_fn=fake_parser)
    client = TestClient(create_app(cfg, service=svc))

    # 1. Batch analyze 2 demos -> saves per-match work/<demo>/timeline.json WITHOUT creating
    #    a work/compilation_* folder yet (avoids polluting or colliding during pure analyze/record)
    j_analyze = client.post(
        "/api/jobs/analyze-batch",
        json={"demo_paths": [str(demo1), str(demo2)], "player": "Fxci"},
    ).json()
    st_analyze = _wait_job(client, j_analyze["job_id"])
    assert st_analyze["status"] == "completed", st_analyze
    tl_paths = st_analyze["result_data"]["timeline_paths"]
    assert len(tl_paths) == 2
    assert not list((tmp_path / "work").glob("compilation_*"))

    # Loading both matches into Studio workspace previews in memory without creating compilation_*
    ws_preview = client.post(
        "/api/studio/load-workspace",
        json={"timeline_paths": tl_paths},
    )
    assert ws_preview.status_code == 200, ws_preview.text
    ws_p = ws_preview.json()
    assert len(ws_p["source_timeline_paths"]) == 2
    assert not list((tmp_path / "work").glob("compilation_*"))

    # Toggling a clip in an in-memory multi-match workspace persists straight to work/<demo>/
    first_merged_id = ws_p["timeline"]["clips"][0]["clip_id"]
    save_inmem = client.post(
        "/api/studio/plan/save",
        json={
            "timeline_path": ws_p["timeline_path"],
            "source_timeline_paths": ws_p["source_timeline_paths"],
            "timeline_selected": {first_merged_id: False},
        },
    )
    assert save_inmem.status_code == 200
    assert not list((tmp_path / "work").glob("compilation_*"))
    m1_after = TimelinePlan.load_json(tmp_path / "work" / "match1" / "timeline.json")
    assert m1_after.clips[0].selected is False
    # Restore selection before dry-run record check
    client.post(
        "/api/studio/plan/save",
        json={
            "timeline_path": ws_p["timeline_path"],
            "source_timeline_paths": ws_p["source_timeline_paths"],
            "timeline_selected": {first_merged_id: True},
        },
    )

    # 2. Dry-run record writes OBS raw outputs under video/<demo>/ & still creates no compilation_*
    j_rec = client.post(
        "/api/jobs/record",
        json={"timeline_paths": tl_paths, "quit_after_record": True, "dry_run": True},
    ).json()
    st_rec = _wait_job(client, j_rec["job_id"])
    assert st_rec["status"] == "completed", st_rec
    assert not list((tmp_path / "work").glob("compilation_*"))
    assert (tmp_path / "video" / "match1" / "recording_dry_run.txt").exists()
    assert (tmp_path / "video" / "match2" / "recording_dry_run.txt").exists()
    m1_tl = TimelinePlan.load_json(tmp_path / "work" / "match1" / "timeline.json")
    assert all(c.recorded_path for c in m1_tl.selected_clips)
    assert [Path(c.recorded_path or "").name for c in m1_tl.selected_clips] == [
        f"clip{i:02d}.mp4" for i in range(1, len(m1_tl.selected_clips) + 1)
    ]

    # 3. Direct materializes a hash-isolated work/compilation_2matches_<hash>/ and final plan
    from cutcut.models import compilation_project_name

    expected_comp = compilation_project_name([demo1, demo2])
    assert expected_comp.startswith("compilation_2matches_")
    assert expected_comp != compilation_project_name(["other1.dem", "other2.dem"])

    j_dir = client.post(
        "/api/jobs/direct",
        json={
            "timeline_paths": tl_paths,
            "style_ref": "native",
            "provider": "rule",
            "mode": "fast",
        },
    ).json()
    st_dir = _wait_job(client, j_dir["job_id"])
    assert st_dir["status"] == "completed", st_dir
    comp_tl = Path(st_dir["timeline_path"])
    assert comp_tl.parent == (tmp_path / "work" / expected_comp).resolve()
    plan_path = Path(st_dir["director_plan_path"])
    assert plan_path.exists()
    assert plan_path == (tmp_path / "output" / f"{expected_comp}_director_plan.json").resolve()

    # 4. Dry-run produce targets output/<project>_fragmovie.mp4 and keeps staging out of output/
    j_prod = client.post(
        "/api/jobs/produce",
        json={
            "director_plan_path": str(plan_path),
            "quality_preset": "light",
            "encoder": "h264_nvenc",
            "snap_beats": True,
            "bgm_shift_sec": 0.04,
            "dry_run": True,
        },
    ).json()
    st_prod = _wait_job(client, j_prod["job_id"])
    assert st_prod["status"] == "completed", st_prod
    assert st_prod["final_output_path"] == str(
        (tmp_path / "output" / f"{expected_comp}_fragmovie.mp4").resolve()
    )
    assert not (tmp_path / "output" / "director_stage").exists()

    # 5. Dry-run native render targets output/<project>_highlights.mp4
    j_native = client.post(
        "/api/jobs/produce",
        json={
            "timeline_paths": [str(comp_tl)],
            "quality_preset": "share",
            "encoder": "libx264",
            "dry_run": True,
        },
    ).json()
    st_native = _wait_job(client, j_native["job_id"])
    assert st_native["status"] == "completed", st_native
    assert st_native["final_output_path"] == str(
        (tmp_path / "output" / f"{expected_comp}_highlights.mp4").resolve()
    )

    # 6. Output subdirectories isolate multiple BGM director plans & renders without overwriting
    j_m1 = client.post(
        "/api/jobs/direct",
        json={
            "timeline_paths": [str(comp_tl)],
            "style_ref": "native",
            "provider": "rule",
            "mode": "fast",
            "output_subdir": "movie01",
        },
    ).json()
    st_m1 = _wait_job(client, j_m1["job_id"])
    assert st_m1["status"] == "completed", st_m1
    m1_plan = Path(st_m1["director_plan_path"])
    assert m1_plan == (tmp_path / "output" / "movie01" / "director_plan.json").resolve()

    j_m2 = client.post(
        "/api/jobs/direct",
        json={
            "timeline_paths": [str(comp_tl)],
            "style_ref": "native",
            "provider": "rule",
            "mode": "fast",
            "output_subdir": "movie02",
        },
    ).json()
    st_m2 = _wait_job(client, j_m2["job_id"])
    assert st_m2["status"] == "completed", st_m2
    m2_plan = Path(st_m2["director_plan_path"])
    assert m2_plan == (tmp_path / "output" / "movie02" / "director_plan.json").resolve()
    assert m1_plan.exists() and m2_plan.exists()

    # Bootstrap lists both saved plans and load-workspace reports output_subdir
    boot_after = client.get("/api/bootstrap").json()
    subdirs = {sp["output_subdir"] for sp in boot_after["saved_plans"]}
    assert {"movie01", "movie02"}.issubset(subdirs)

    ws_m1 = client.post(
        "/api/studio/load-workspace",
        json={"director_plan_path": str(m1_plan)},
    ).json()
    assert ws_m1["output_subdir"] == "movie01"

    # Producing movie01 automatically places MP4 inside output/movie01/
    j_m1_prod = client.post(
        "/api/jobs/produce",
        json={"director_plan_path": str(m1_plan), "dry_run": True},
    ).json()
    st_m1_prod = _wait_job(client, j_m1_prod["job_id"])
    assert st_m1_prod["status"] == "completed", st_m1_prod
    assert st_m1_prod["final_output_path"] == str(
        (tmp_path / "output" / "movie01" / f"{expected_comp}_fragmovie.mp4").resolve()
    )

    # Path traversal in output_subdir must be rejected with HTTP 400
    bad_dir = client.post(
        "/api/jobs/direct",
        json={
            "timeline_paths": [str(comp_tl)],
            "provider": "rule",
            "output_subdir": "../evil",
        },
    )
    assert bad_dir.status_code == 400


def test_desktop_app_launcher_workdir_port_and_build_script(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import importlib.util
    import socket
    import sys
    from types import SimpleNamespace

    from typer.testing import CliRunner

    import cutcut.cli as cli_module
    from cutcut.web.desktop import launch_desktop_app, pick_free_port, resolve_runtime_workdir

    # 1. Frozen exe inside dist/Cutcut/Cutcut.exe walks up to locate repo's cutcut.toml
    repo = tmp_path / "repo"
    exe_file = repo / "dist" / "Cutcut" / "Cutcut.exe"
    exe_file.parent.mkdir(parents=True)
    exe_file.write_bytes(b"MZ")
    (repo / "cutcut.toml").write_text("", encoding="utf-8")

    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    assert (
        resolve_runtime_workdir(cwd=other_cwd, executable=exe_file, frozen=True) == repo.resolve()
    )
    assert (
        resolve_runtime_workdir(cwd=other_cwd, executable=exe_file, frozen=False)
        == other_cwd.resolve()
    )

    # 2. pick_free_port falls back cleanly when preferred port is already occupied
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        busy_port = occupied.getsockname()[1]
        free_port = pick_free_port("127.0.0.1", preferred=busy_port)
        assert free_port > 0
        assert free_port != busy_port

    # 3. launch_desktop_app boots real uvicorn server, passes ready URL to webview, and shuts down
    captured: dict[str, object] = {}

    def fake_create_window(**kwargs: object) -> None:
        captured["window"] = kwargs

    def fake_start(**kwargs: object) -> None:
        captured["start"] = kwargs

    fake_webview = SimpleNamespace(create_window=fake_create_window, start=fake_start)
    cfg = CutcutConfig(workspace_dir=str(tmp_path / "ws"))
    launch_desktop_app(cfg, port=0, width=1280, height=800, webview_module=fake_webview)

    win_kwargs = captured["window"]
    assert isinstance(win_kwargs, dict)
    assert str(win_kwargs["url"]).startswith("http://127.0.0.1:")
    assert win_kwargs["width"] == 1280
    assert win_kwargs["height"] == 800

    # 4. CLI `cutcut app` forwards cleanly and surfaces friendly error on RuntimeError
    called: dict[str, object] = {}

    def stub_launch(c, **kw):
        called["ok"] = True
        called.update(kw)

    monkeypatch.setattr("cutcut.web.desktop.launch_desktop_app", stub_launch)
    cli_runner = CliRunner()
    res_ok = cli_runner.invoke(cli_module.app, ["app", "--port", "9001", "--width", "1200"])
    assert res_ok.exit_code == 0, res_ok.stdout
    assert called["ok"] is True
    assert called["port"] == 9001
    assert called["width"] == 1200

    # 5. PyInstaller packaging script builds expected onedir / onefile commands
    spec = importlib.util.spec_from_file_location(
        "build_exe_mod", Path(__file__).resolve().parent.parent / "scripts" / "build_exe.py"
    )
    assert spec is not None and spec.loader is not None
    build_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build_mod)

    cmd_dir = build_mod.build_pyinstaller_command(onefile=False, console=False)
    assert "--onedir" in cmd_dir
    assert "--windowed" in cmd_dir
    assert "webview" in cmd_dir
    assert "demoparser2" in cmd_dir
    assert any("cutcut/web/static" in part for part in cmd_dir)

    cmd_one = build_mod.build_pyinstaller_command(onefile=True, console=True)
    assert "--onefile" in cmd_one
    assert "--console" in cmd_one

    fake_cap = tmp_path / "cutcut-capture.exe"
    fake_cap.write_bytes(b"MZ")
    monkeypatch.setattr(build_mod, "find_capture_binary", lambda: fake_cap)
    cmd_with_cap = build_mod.build_pyinstaller_command(onefile=False, console=False)
    assert "--add-binary" in cmd_with_cap
    assert any("cutcut-capture.exe" in part for part in cmd_with_cap)
    if sys.platform == "win32":
        assert "--icon" in cmd_with_cap
        assert cmd_with_cap[cmd_with_cap.index("--icon") + 1].endswith("icon.ico")

    # 6. Icon assets, favicon route, standalone config auto-init, and bundle sidecars
    from cutcut.web.desktop import ensure_runtime_config, resolve_icon_path

    ico = resolve_icon_path()
    assert ico is not None and ico.is_file()
    assert (ico.parent / "icon.svg").is_file()
    assert (ico.parent / "icon.png").is_file()

    client = TestClient(create_app(cfg))
    assert client.get("/favicon.ico").status_code == 200
    assert client.get("/static/icon.svg").status_code == 200
    html = client.get("/").text
    assert "/static/icon.svg" in html
    assert "/static/icon.ico" in html

    standalone_dir = tmp_path / "standalone_exe"
    assert ensure_runtime_config(standalone_dir, frozen=False) is None
    created_cfg = ensure_runtime_config(standalone_dir, frozen=True)
    assert created_cfg == standalone_dir / "cutcut.toml"
    assert created_cfg.is_file()
    assert (standalone_dir / "demo").is_dir()
    created_cfg.write_text("# user custom\n", encoding="utf-8")
    assert ensure_runtime_config(standalone_dir, frozen=True) == created_cfg
    assert created_cfg.read_text(encoding="utf-8") == "# user custom\n"

    copied_styles = build_mod.sync_bundle_sidecars(standalone_dir)
    assert any(p.name == "beat_sync.json" for p in copied_styles)
    assert (standalone_dir / "LICENSE").is_file()
    custom_style = standalone_dir / "styles" / "beat_sync.json"
    custom_style.write_text('{"custom": true}', encoding="utf-8")
    assert build_mod.sync_bundle_sidecars(standalone_dir) == []
    assert custom_style.read_text(encoding="utf-8") == '{"custom": true}'

    # 7. Release zip packages only Cutcut.exe, LICENSE, _internal/, and styles/ under Cutcut/
    import zipfile

    bundle_dir = tmp_path / "dist" / "Cutcut"
    (bundle_dir / "_internal").mkdir(parents=True)
    (bundle_dir / "styles").mkdir(parents=True)
    (bundle_dir / "Cutcut.exe").write_bytes(b"MZ")
    (bundle_dir / "LICENSE").write_text("GPL-3.0", encoding="utf-8")
    (bundle_dir / "_internal" / "python313.dll").write_bytes(b"dll")
    (bundle_dir / "styles" / "beat_sync.json").write_text("{}", encoding="utf-8")
    (bundle_dir / "cutcut.toml").write_text("# stray runtime file", encoding="utf-8")

    zip_file = build_mod.pack_release_zip(bundle_dir, version="2.1.0", name="Cutcut")
    assert zip_file.name == "Cutcut-v2.1.0-win64.zip"
    with zipfile.ZipFile(zip_file, "r") as zf:
        names = set(zf.namelist())
    assert names == {
        "Cutcut/Cutcut.exe",
        "Cutcut/LICENSE",
        "Cutcut/_internal/python313.dll",
        "Cutcut/styles/beat_sync.json",
    }

    # 8. desktop.main exits cleanly (code 0) without launching webview when FFmpeg prompt cancelled
    if sys.platform == "win32":
        import pytest

        import cutcut.web.desktop as desktop_mod

        launched = False

        def fail_launch(*_a, **_kw):
            nonlocal launched
            launched = True

        monkeypatch.setattr(desktop_mod, "resolve_runtime_workdir", lambda: standalone_dir)
        monkeypatch.setattr(desktop_mod, "ensure_desktop_ffmpeg", lambda *a, **kw: False)
        monkeypatch.setattr(desktop_mod, "launch_desktop_app", fail_launch)
        with pytest.raises(SystemExit) as exc_info:
            desktop_mod.main([])
        assert exc_info.value.code == 0
        assert launched is False


def test_web_job_soft_timeout_and_manual_cancel_endpoint(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import cutcut.web.jobs as jobs_mod
    from cutcut.director.bridge import UserCancelledError

    ws_root = tmp_path / "work"
    tl_path, _ = _seed_studio_project(ws_root)

    def slow_direct(
        timeline,
        config,
        *,
        on_output_line=None,
        on_soft_timeout=None,
        cancel_event=None,
        **kwargs,
    ):
        if on_output_line:
            on_output_line("codex: inspecting clip frames...")
        if on_soft_timeout:
            on_soft_timeout(601.0, "codex: inspecting clip frames...")
        assert cancel_event is not None
        assert cancel_event.wait(timeout=5.0), "Expected /cancel endpoint to signal cancel_event"
        raise UserCancelledError("任务已被用户手动终止。")

    monkeypatch.setattr(jobs_mod, "generate_director_plan", slow_direct)

    cfg = CutcutConfig(workspace_dir=str(ws_root))
    cfg.director.styles_dir = str(tmp_path / "styles")
    client = TestClient(create_app(cfg))

    job = client.post(
        "/api/jobs/direct",
        json={"timeline_paths": [str(tl_path)], "provider": "codex", "style_ref": "native"},
    ).json()
    jid = job["job_id"]

    # Wait until soft timeout flag and latest_output propagate
    soft_st = None
    for _ in range(40):
        st = client.get(f"/api/jobs/{jid}").json()
        if st["soft_timed_out"]:
            soft_st = st
            break
        time.sleep(0.05)

    assert soft_st is not None
    assert soft_st["status"] == "running"
    assert soft_st["can_cancel"] is True
    assert "inspecting clip frames" in soft_st["latest_output"]

    # Trigger manual termination endpoint
    cancel_resp = client.post(f"/api/jobs/{jid}/cancel")
    assert cancel_resp.status_code == 200
    final_st = _wait_job(client, jid)
    assert final_st["status"] == "failed"
    assert final_st["stage"] == "已手动终止"
    assert final_st["can_cancel"] is False
    assert final_st["soft_timed_out"] is False

    assert client.post("/api/jobs/nonexistent/cancel").status_code == 404


def test_path_traversal_and_style_injection_blocked(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    ws_root = tmp_path / "work"
    out_root = tmp_path / "output"
    tl_path, plan_path = _seed_studio_project(ws_root)

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_plan = outside_dir / "evil_plan.json"
    outside_tl = outside_dir / "evil_timeline.json"
    outside_mp4 = outside_dir / "evil.mp4"
    outside_style = outside_dir / "evil_style.json"
    outside_style.write_text('{"name": "evil"}', encoding="utf-8")

    demo_file = tmp_path / "sample.dem"
    demo_file.write_bytes(b"HL2DEMO")

    def fake_parser(path: str | Path):
        match = build_sample_match()
        match.demo_path = str(path)
        return match

    cfg = CutcutConfig(workspace_dir=str(ws_root), output_dir=str(out_root))
    cfg.director.styles_dir = str(tmp_path / "styles")
    svc = MatchTimelineService(cfg, parser_fn=fake_parser)
    client = TestClient(create_app(cfg, service=svc))

    loaded = client.post(
        "/api/load-demo",
        json={"demo_path": str(demo_file), "player": "Fxci", "use_saved_timeline": False},
    ).json()
    fxci_sid = loaded["selected_player"]["steamid"]
    plan_payload = DirectorPlan.load_json(plan_path).model_dump()

    # 1. /api/studio/plan/save blocks escaping director_plan_path, timeline_path, & sources
    r1 = client.post(
        "/api/studio/plan/save",
        json={
            "timeline_path": str(tl_path),
            "director_plan_path": str(outside_plan),
            "plan": plan_payload,
        },
    )
    assert r1.status_code == 400
    assert not outside_plan.exists()

    r2 = client.post(
        "/api/studio/plan/save",
        json={"timeline_path": str(outside_tl), "timeline_selected": {"c1": False}},
    )
    assert r2.status_code == 400
    assert not outside_tl.exists()

    r3 = client.post(
        "/api/studio/plan/save",
        json={
            "timeline_path": str(tl_path),
            "source_timeline_paths": [str(tl_path), str(outside_tl)],
            "timeline_selected": {"m2_c1": False},
        },
    )
    assert r3.status_code == 400

    # 2. /api/timeline/save blocks escaping output_path
    r4 = client.post(
        "/api/timeline/save",
        json={
            "demo_path": str(demo_file),
            "player_steamid": fxci_sid,
            "clips": loaded["clips"][:1],
            "output_path": str(outside_tl),
        },
    )
    assert r4.status_code == 400
    assert not outside_tl.exists()

    # 3. /api/jobs/produce blocks escaping output_mp4, director_plan_path, timeline_paths
    r5 = client.post(
        "/api/jobs/produce",
        json={
            "director_plan_path": str(plan_path),
            "output_mp4": str(outside_mp4),
            "dry_run": True,
        },
    )
    assert r5.status_code == 400

    r6 = client.post(
        "/api/jobs/produce",
        json={"director_plan_path": str(outside_plan), "dry_run": True},
    )
    assert r6.status_code == 400

    r7 = client.post(
        "/api/jobs/produce",
        json={"timeline_paths": [str(outside_tl)], "dry_run": True},
    )
    assert r7.status_code == 400

    # 4. /api/jobs/run blocks escaping output_mp4
    r8 = client.post(
        "/api/jobs/run",
        json={
            "demo_path": str(demo_file),
            "player_steamid": fxci_sid,
            "clips": loaded["clips"][:1],
            "dry_run": True,
            "output_mp4": str(outside_mp4),
        },
    )
    assert r8.status_code == 400

    # 5. /api/jobs/record and /api/jobs/direct block escaping timeline_paths without modifying files
    outside_existing_tl = outside_dir / "existing_timeline.json"
    original_tl_text = tl_path.read_text(encoding="utf-8")
    outside_existing_tl.write_text(original_tl_text, encoding="utf-8")

    r_rec = client.post(
        "/api/jobs/record",
        json={"timeline_paths": [str(outside_existing_tl)], "dry_run": True},
    )
    assert r_rec.status_code == 400
    assert outside_existing_tl.read_text(encoding="utf-8") == original_tl_text

    r_dir = client.post(
        "/api/jobs/direct",
        json={"timeline_paths": [str(outside_existing_tl)], "provider": "rule"},
    )
    assert r_dir.status_code == 400
    assert outside_existing_tl.read_text(encoding="utf-8") == original_tl_text

    # 6. /api/styles/use rejects invalid names and arbitrary JSON file paths
    for bad_style in (str(outside_style), "../../evil.json", "_leading_underscore", "bad/name"):
        rs = client.post("/api/styles/use", json={"style_name": bad_style})
        assert rs.status_code == 400, (bad_style, rs.status_code, rs.text)


def test_atomic_bz2_decompression_and_concurrent_cache_and_thumbs(tmp_path: Path) -> None:
    import bz2
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import pytest

    ws_root = tmp_path / "work"
    _seed_studio_project(ws_root)

    # 1. Corrupt/truncated .dem.bz2 raises and leaves zero partial .dem or .tmp on disk
    valid_bz2_bytes = bz2.compress(b"HL2DEMO" * 50)
    corrupt_bz2 = tmp_path / "broken.dem.bz2"
    corrupt_bz2.write_bytes(valid_bz2_bytes[:12])
    empty_bz2 = tmp_path / "empty.dem.bz2"
    empty_bz2.write_bytes(b"")

    cfg = CutcutConfig(workspace_dir=str(ws_root))
    svc_corrupt = MatchTimelineService(cfg, parser_fn=lambda p: build_sample_match())
    with pytest.raises((EOFError, OSError)):
        svc_corrupt.get_match(corrupt_bz2)
    assert not (tmp_path / "broken.dem").exists()
    assert not list(tmp_path.glob("*.tmp"))

    with pytest.raises((EOFError, OSError)):
        svc_corrupt.get_match(empty_bz2)
    assert not (tmp_path / "empty.dem").exists()
    assert not list(tmp_path.glob("*.tmp"))

    # 2. 8-thread concurrent get_match on valid .dem.bz2 parses once and resolves thumbnails safely
    good_bz2 = tmp_path / "concurrent.dem.bz2"
    good_bz2.write_bytes(valid_bz2_bytes)

    parse_count = 0
    parse_lock = threading.Lock()

    def slow_parser(path: str | Path):
        nonlocal parse_count
        time.sleep(0.03)
        with parse_lock:
            parse_count += 1
        m = build_sample_match()
        m.demo_path = str(path)
        return m

    svc = MatchTimelineService(cfg, parser_fn=slow_parser)
    client = TestClient(create_app(cfg, service=svc))

    def _worker(_: int) -> tuple[str, Path | None]:
        m = svc.get_match(good_bz2)
        thumb = svc.resolve_clip_thumbnail("compilation_2matches", "m01_r05_fxci_3k")
        return m.map_name, thumb

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(8)))

    assert all(map_name == "de_mirage" for map_name, _ in results)
    assert all(th is not None and th.exists() and th.stat().st_size > 0 for _, th in results)
    assert parse_count == 1
    assert not list((ws_root / "compilation_2matches" / ".thumb_cache").glob("*.tmp*"))

    # Cache-Control header present on /api/studio/thumb
    thumb_resp = client.get(
        "/api/studio/thumb?project=compilation_2matches&clip_id=m01_r05_fxci_3k"
    )
    assert thumb_resp.status_code == 200
    assert thumb_resp.headers.get("cache-control") == "public, max-age=3600"


def test_contact_sheet_thumb_skips_deselected_clips_and_handles_ffmpeg_timeout(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import subprocess

    from cutcut.director.audio import (
        CONTACT_SHEET_LABEL_HEIGHT,
        CONTACT_SHEET_PAD,
        CONTACT_SHEET_THUMB_HEIGHT,
        CONTACT_SHEET_THUMB_WIDTH,
    )

    ws_root = tmp_path / "work"
    proj_dir = ws_root / "deselected_first"
    proj_dir.mkdir(parents=True)

    rec1 = tmp_path / "clip1.mp4"
    rec2 = tmp_path / "clip2.mp4"
    rec1.write_bytes(b"mp4-1")
    rec2.write_bytes(b"mp4-2")

    tl = TimelinePlan(
        game="cs2",
        demo_path="deselected_first.dem",
        map_name="de_mirage",
        tickrate=64.0,
        target_players=["Fxci"],
        clips=[
            HighlightClip(
                clip_id="c0_unselected",
                round_num=1,
                player_steamid="1",
                player_name="Fxci",
                start_tick=64,
                end_tick=384,
                duration_sec=5.0,
                round_kill_count=3,
                clip_kill_count=3,
                selected=False,
                recorded_path=str(rec1),
            ),
            HighlightClip(
                clip_id="c1_selected",
                round_num=2,
                player_steamid="1",
                player_name="Fxci",
                start_tick=640,
                end_tick=960,
                duration_sec=5.0,
                round_kill_count=3,
                clip_kill_count=3,
                selected=True,
                recorded_path=str(rec2),
            ),
        ],
    )
    tl.save_json(proj_dir / "timeline.json")

    # Contact sheet has 2 rows: row 0 = green (the only selected clip c1_selected), row 1 = red
    col_step = CONTACT_SHEET_THUMB_WIDTH + CONTACT_SHEET_PAD
    row_step = CONTACT_SHEET_THUMB_HEIGHT + CONTACT_SHEET_LABEL_HEIGHT + CONTACT_SHEET_PAD
    sheet_w = 3 * CONTACT_SHEET_THUMB_WIDTH + 4 * CONTACT_SHEET_PAD
    sheet_h = 2 * row_step + CONTACT_SHEET_PAD
    sheet = Image.new("RGB", (sheet_w, sheet_h), color=(14, 18, 26))
    thumb_size = (CONTACT_SHEET_THUMB_WIDTH, CONTACT_SHEET_THUMB_HEIGHT)
    for col in range(3):
        x0 = CONTACT_SHEET_PAD + col * col_step
        y0 = CONTACT_SHEET_PAD + 0 * row_step + CONTACT_SHEET_LABEL_HEIGHT
        y1 = CONTACT_SHEET_PAD + 1 * row_step + CONTACT_SHEET_LABEL_HEIGHT
        sheet.paste(Image.new("RGB", thumb_size, (20, 210, 40)), (x0, y0))
        sheet.paste(Image.new("RGB", thumb_size, (220, 30, 30)), (x0, y1))
    sheet.save(proj_dir / "director_contact_sheet.jpg", format="JPEG", quality=95)

    cfg = CutcutConfig(workspace_dir=str(ws_root))
    svc = MatchTimelineService(cfg)

    thumb = svc.resolve_clip_thumbnail("deselected_first", "c1_selected")
    assert thumb is not None and thumb.exists()
    with Image.open(thumb) as img:
        r, g, b = img.getpixel((160, 90))
        assert g > 150 and r < 80 and b < 80, f"Expected green row 0, got {(r, g, b)}"

    # Tier-2 TimeoutExpired on deselected clip (not on contact sheet) returns None and cleans tmp
    import cutcut.web.service as svc_mod

    monkeypatch.setattr(svc_mod.shutil, "which", lambda _: "ffmpeg")

    def _timeout_run(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"partial")
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)

    monkeypatch.setattr(svc_mod.subprocess, "run", _timeout_run)
    assert svc.resolve_clip_thumbnail("deselected_first", "c0_unselected") is None
    assert not list((proj_dir / ".thumb_cache").glob("*.tmp*"))


def test_recording_mutex_cancel_registration_pruning_and_both_primary_path(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import threading

    from cutcut.web.jobs import PipelineJobManager

    monkeypatch.chdir(tmp_path)
    ws_root = tmp_path / "work"
    out_root = tmp_path / "output"
    tl_path, plan_path = _seed_studio_project(ws_root)

    started_ev = threading.Event()
    release_ev = threading.Event()

    class BlockingRecorder:
        def record_plan(self, plan, raw_dir, *, dry_run=False, force=False, on_clip_saved=None):
            if not dry_run:
                started_ev.set()
                release_ev.wait(timeout=5.0)
            for idx, clip in enumerate(plan.selected_clips, start=1):
                clip.recorded_path = str(Path(raw_dir) / f"clip{idx:02d}.mp4")
            return plan

    demo_file = tmp_path / "mutex.dem"
    demo_file.write_bytes(b"HL2DEMO")

    def fake_parser(path: str | Path):
        m = build_sample_match()
        m.demo_path = str(path)
        return m

    cfg = CutcutConfig(workspace_dir=str(ws_root), output_dir=str(out_root))
    svc = MatchTimelineService(cfg, parser_fn=fake_parser)
    jm = PipelineJobManager(
        cfg,
        svc,
        recorder_factory=lambda _cfg, _cb: BlockingRecorder(),
    )
    client = TestClient(create_app(cfg, service=svc, job_manager=jm))

    # 1. Non-dry-run record acquires mutex -> concurrent non-dry-run record returns HTTP 409
    r_first = client.post(
        "/api/jobs/record",
        json={"timeline_paths": [str(tl_path)], "dry_run": False},
    )
    assert r_first.status_code == 200
    assert started_ev.wait(timeout=3.0)

    r_conflict = client.post(
        "/api/jobs/record",
        json={"timeline_paths": [str(tl_path)], "dry_run": False},
    )
    assert r_conflict.status_code == 409

    # Dry-run record does NOT conflict with hardware recording
    r_dry = client.post(
        "/api/jobs/record",
        json={"timeline_paths": [str(tl_path)], "dry_run": True},
    )
    assert r_dry.status_code == 200
    assert _wait_job(client, r_dry.json()["job_id"])["status"] == "completed"

    release_ev.set()
    assert _wait_job(client, r_first.json()["job_id"])["status"] == "completed"

    # 2. start_job() registers _cancel_events[job_id] and get_job_if_changed tracks versions
    loaded = client.post(
        "/api/load-demo",
        json={"demo_path": str(demo_file), "player": "Fxci", "use_saved_timeline": False},
    ).json()
    fxci_sid = loaded["selected_player"]["steamid"]
    run_job = jm.start_job(
        demo_path=str(demo_file),
        player_steamid=fxci_sid,
        clips=[HighlightClip.model_validate(c) for c in loaded["clips"][:1]],
        dry_run=True,
    )
    assert run_job.job_id in jm._cancel_events
    run_st = _wait_job(client, run_job.job_id)
    assert run_st["status"] == "completed", run_st

    snap1, ver1, exists1 = jm.get_job_if_changed(run_job.job_id, -1)
    assert exists1 is True and snap1 is not None and ver1 >= 1
    snap2, ver2, exists2 = jm.get_job_if_changed(run_job.job_id, ver1)
    assert exists2 is True and snap2 is None and ver2 == ver1

    # 3. Bounded job store prunes oldest finished jobs (>50) while keeping running jobs
    for i in range(55):
        jid = f"done_{i:02d}"
        jm._jobs[jid] = run_job.model_copy(update={"job_id": jid, "status": "completed"})
        jm._cancel_events[jid] = threading.Event()
        jm._versions[jid] = 1
    jm._jobs["still_running"] = run_job.model_copy(
        update={"job_id": "still_running", "status": "running"}
    )
    jm._cancel_events["still_running"] = threading.Event()
    jm._versions["still_running"] = 1
    with jm._lock:
        jm._prune_finished_jobs_locked()
    assert len(jm._jobs) <= 50
    assert "still_running" in jm._jobs
    assert "done_00" not in jm._jobs and "done_00" not in jm._cancel_events

    # 4. aspect_ratio == "both" preserves primary 16:9 path in saved director_plan.json
    prod_both = client.post(
        "/api/jobs/produce",
        json={
            "director_plan_path": str(plan_path),
            "aspect_ratio": "both",
            "snap_beats": False,
            "bgm_shift_sec": 0.0,
            "dry_run": True,
        },
    )
    assert prod_both.status_code == 200, prod_both.text
    st_both = _wait_job(client, prod_both.json()["job_id"])
    assert st_both["status"] == "completed", st_both
    saved_after = DirectorPlan.load_json(plan_path)
    assert saved_after.final_output_path is not None
    assert saved_after.final_output_path.endswith("_fragmovie.mp4")
    assert not saved_after.final_output_path.endswith("_9x16.mp4")


def test_beat_preview_uses_real_audio_beats_with_offline_fallback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import cutcut.web.app as app_mod
    from cutcut.director.models import AudioAnalysis

    ws_root = tmp_path / "work"
    _, plan_path = _seed_studio_project(ws_root)
    bgm_file = tmp_path / "real_bgm.mp3"
    bgm_file.write_bytes(b"ID3")

    plan = DirectorPlan.load_json(plan_path)
    plan.bgm_path = str(bgm_file)
    # Clear target_beat_sec so snapping only succeeds if real analyze_audio beats are used
    for c in plan.clips:
        c.target_beat_sec = None

    analyze_calls: list[Path] = []

    def fake_analyze(audio_path: str | Path, *, ffmpeg_path: str = "ffmpeg", **_kwargs):
        analyze_calls.append(Path(audio_path))
        return AudioAnalysis(
            audio_path=str(audio_path),
            duration_sec=120.0,
            bpm=120.0,
            beats_sec=[81.9, 82.12, 85.85, 86.15],
            strong_beats_sec=[82.12, 86.15],
        )

    monkeypatch.setattr(app_mod, "analyze_audio", fake_analyze)

    cfg = CutcutConfig(workspace_dir=str(ws_root))
    client = TestClient(create_app(cfg))

    resp = client.post(
        "/api/studio/beat-preview",
        json={"plan": plan.model_dump(), "bgm_shift_sec": 0.0, "snap_beats": True, "fps": 60},
    )
    assert resp.status_code == 200, resp.text
    assert analyze_calls == [bgm_file]
    rows = resp.json()
    assert rows[0]["target_beat_sec"] == 82.12
    assert rows[0]["applied_shift_sec"] != 0.0

    # Offline fallback when analyze_audio fails (e.g. FFmpeg absent)
    def broken_analyze(*_args, **_kwargs):
        raise RuntimeError("ffmpeg missing")

    monkeypatch.setattr(app_mod, "analyze_audio", broken_analyze)
    plan_with_targets = DirectorPlan.load_json(plan_path)
    plan_with_targets.bgm_path = str(bgm_file)
    fallback = client.post(
        "/api/studio/beat-preview",
        json={
            "plan": plan_with_targets.model_dump(),
            "bgm_shift_sec": 0.05,
            "snap_beats": True,
            "fps": 60,
        },
    )
    assert fallback.status_code == 200, fallback.text
    fb_rows = fallback.json()
    assert len(fb_rows) == 2
    assert fb_rows[0]["target_beat_sec"] == 82.0


def test_produce_inherits_config_defaults_and_doctor_checks_csgo_dir(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import cutcut.web.jobs as jobs_mod

    monkeypatch.chdir(tmp_path)
    ws_root = tmp_path / "work"
    out_root = tmp_path / "output"
    tl_path, _ = _seed_studio_project(ws_root)
    tl_seed = TimelinePlan.load_json(tl_path)
    for idx, clip in enumerate(tl_seed.clips, start=1):
        clip.recorded_path = str(tmp_path / "video" / f"clip{idx:02d}.mp4")
    tl_seed.save_json(tl_path)

    cs2_exe = tmp_path / "cs2.exe"
    cs2_exe.write_bytes(b"MZ")
    missing_csgo = tmp_path / "missing_csgo"

    cfg = CutcutConfig(workspace_dir=str(ws_root), output_dir=str(out_root))
    cfg.render.encoder = "libx264"
    cfg.render.aspect_ratio = "9:16"
    cfg.render.vertical_layout = "crop"
    cfg.cs2.exe_path = str(cs2_exe)
    cfg.cs2.csgo_dir = str(missing_csgo)
    cfg.director.local_base_url = "http://127.0.0.1:1"

    captured_encoders: list[str] = []
    captured_aspects: list[tuple[str, str]] = []
    real_composer = jobs_mod.FFmpegComposer

    class SpyComposer(real_composer):
        def compose(self, plan, output_mp4, **kwargs):
            captured_encoders.append(self.config.encoder)
            captured_aspects.append(
                (str(kwargs.get("aspect_ratio")), str(kwargs.get("vertical_layout")))
            )
            return super().compose(plan, output_mp4, **kwargs)

    monkeypatch.setattr(jobs_mod, "FFmpegComposer", SpyComposer)

    client = TestClient(create_app(cfg))

    # Omitting encoder/aspect_ratio/vertical_layout inherits cfg.render.* instead of h264_nvenc
    resp = client.post(
        "/api/jobs/produce",
        json={"timeline_paths": [str(tl_path)], "dry_run": True},
    )
    assert resp.status_code == 200, resp.text
    st = _wait_job(client, resp.json()["job_id"])
    assert st["status"] == "completed", st
    assert captured_encoders == ["libx264"]
    assert captured_aspects == [("9:16", "crop")]

    # Doctor flags missing csgo_dir even when cs2.exe exists
    doc_missing = client.get("/api/doctor").json()
    cs2_item = next(it for it in doc_missing["items"] if it["key"] == "cs2")
    assert cs2_item["status"] == "warn"
    assert str(missing_csgo) in cs2_item["detail"]

    # Creating csgo_dir turns CS2 diagnostic status to ok
    missing_csgo.mkdir()
    doc_ready = client.get("/api/doctor").json()
    cs2_ready = next(it for it in doc_ready["items"] if it["key"] == "cs2")
    assert cs2_ready["status"] == "ok"


def test_studio_favorite_clips_save_single_and_multi_match_and_ui_markers(
    tmp_path: Path,
) -> None:
    from cutcut.demo.detector import detect_highlights

    ws_root = tmp_path / "work"
    out_root = tmp_path / "output"
    match_a = build_sample_match()
    match_a.demo_path = str(tmp_path / "match_a.dem")
    match_b = build_sample_match()
    match_b.demo_path = str(tmp_path / "match_b.dem")
    tl1 = detect_highlights(match_a, players_filter=["Fxci"])
    tl2 = detect_highlights(match_b, players_filter=["Fxci"])
    assert len(tl1.clips) >= 2 and len(tl2.clips) >= 1
    # Deselect clip 1 in match_a to verify marking favorite auto-selects it too
    tl1.clips[1].selected = False
    tl1_path = tl1.save_json(ws_root / "match_a" / "timeline.json")
    tl2_path = tl2.save_json(ws_root / "match_b" / "timeline.json")

    cfg = CutcutConfig(workspace_dir=str(ws_root), output_dir=str(out_root))
    client = TestClient(create_app(cfg))

    # 1. Single-match favorite save persists favorite=True and auto-enables selected=True
    cid = tl1.clips[1].clip_id
    resp = client.post(
        "/api/studio/plan/save",
        json={
            "timeline_path": str(tl1_path),
            "timeline_favorites": {cid: True},
        },
    )
    assert resp.status_code == 200, resp.text
    reloaded = TimelinePlan.load_json(tl1_path)
    assert reloaded.clips[1].favorite is True
    assert reloaded.clips[1].selected is True

    # 2. Multi-match in-memory preview syncs favorite flag back to source match timelines
    ws_resp = client.post(
        "/api/studio/load-workspace",
        json={"timeline_paths": [str(tl1_path), str(tl2_path)]},
    )
    assert ws_resp.status_code == 200, ws_resp.text
    ws_data = ws_resp.json()
    m1_clip = next(c for c in ws_data["timeline"]["clips"] if c["clip_id"].startswith("m01_"))
    m2_clip = next(c for c in ws_data["timeline"]["clips"] if c["clip_id"].startswith("m02_"))
    assert any(c["favorite"] for c in ws_data["timeline"]["clips"] if c["source_match_index"] == 1)

    save_multi = client.post(
        "/api/studio/plan/save",
        json={
            "timeline_path": ws_data["timeline_path"],
            "source_timeline_paths": ws_data["source_timeline_paths"],
            "timeline_favorites": {m2_clip["clip_id"]: True, m1_clip["clip_id"]: True},
        },
    )
    assert save_multi.status_code == 200, save_multi.text
    tl2_after = TimelinePlan.load_json(tl2_path)
    assert tl2_after.clips[0].favorite is True

    # 3. Studio static assets expose favorite filter and toggle handler
    html = client.get("/").text
    js = client.get("/static/app.js").text
    assert 'data-filter="favorite"' in html
    assert "toggleClipFavorite" in js
    assert "timeline_favorites" in js
