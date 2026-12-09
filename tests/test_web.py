"""Offline API and timeline service tests for the Cutcut Web Timeline Studio."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from cutcut.config import CutcutConfig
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

    assert client.get("/static/style.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200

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
