"""Unit tests for CS2 highlight detection, clutch analysis, and kill clustering."""

from __future__ import annotations

from pathlib import Path

from cutcut.config import HighlightRulesConfig
from cutcut.demo.detector import detect_highlights
from cutcut.models import TimelinePlan
from tests.fixtures import build_sample_match


def test_detect_highlights_default_rules_for_target_player() -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])

    # Expected clips for Fxci:
    # - Round 0 (warmup): skipped
    # - Round 1: 1 clip (compact 4K)
    # - Round 2: 2 clips (split-round 4K, 30s rotation gap > 12s)
    # - Round 3: skipped (2K + TK + suicide; default min_kills=3, fast_2k=False)
    # - Round 4: 1 clip (1v2 clutch won with 2 kills)
    # - Round 5: donk's ACE excluded by players_filter
    assert len(plan.clips) == 4
    assert [c.round_num for c in plan.clips] == [1, 2, 2, 4]

    # Round 1 compact 4K checks
    r1 = plan.clips[0]
    assert r1.round_kill_count == 4
    assert r1.clip_kill_count == 4
    assert r1.headshot_count == 3
    assert "4K" in r1.tags
    assert "SMOKE" in r1.tags
    assert len(r1.kill_markers) == 4
    # First kill at 60s, pre_roll = 3.5s -> offset_sec == 3.5s
    assert r1.kill_markers[0].offset_sec == 3.5
    assert r1.kill_markers[-1].offset_sec == 11.5

    # Round 2 split-round 4K checks
    r2_p1, r2_p2 = plan.clips[1], plan.clips[2]
    assert r2_p1.total_segments_in_round == 2
    assert r2_p1.segment_index == 1
    assert r2_p2.segment_index == 2
    assert r2_p1.round_kill_count == 4
    assert r2_p1.clip_kill_count == 2
    assert r2_p2.clip_kill_count == 2
    assert r2_p1.end_tick < r2_p2.start_tick

    # Round 4 1v2 clutch check
    r4 = plan.clips[3]
    assert r4.clutch_vs == 2
    assert "CLUTCH_1V2" in r4.tags
    assert r4.clip_kill_count == 2


def test_detect_highlights_all_players_and_score_sorting() -> None:
    match = build_sample_match()
    rules = HighlightRulesConfig(sort_by="score", max_clips=2)
    plan = detect_highlights(match, rules=rules)

    assert len(plan.clips) == 2
    # donk's 5K ACE with noscope + blind + wallbang should rank #1
    top = plan.clips[0]
    assert top.player_name == "donk"
    assert top.round_num == 5
    assert "ACE" in top.tags
    assert {"NOSCOPE", "BLIND", "WALLBANG"}.issubset(set(top.tags))
    assert plan.clips[0].score >= plan.clips[1].score


def test_fast_2k_and_steamid_filter() -> None:
    match = build_sample_match()
    rules = HighlightRulesConfig(include_fast_2k=True, fast_2k_window_sec=2.0)
    plan = detect_highlights(match, rules=rules, players_filter=["76561198000000001"])

    round_nums = [c.round_num for c in plan.clips]
    assert 3 in round_nums
    r3 = next(c for c in plan.clips if c.round_num == 3)
    # Teamkill and suicide must NOT be counted
    assert r3.round_kill_count == 2
    assert r3.clip_kill_count == 2


def test_nonexistent_player_returns_empty_plan() -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["NobodyHere"])
    assert plan.clips == []


def test_timeline_json_roundtrip(tmp_path: Path) -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips[1].selected = False

    out_json = tmp_path / "timeline.json"
    plan.save_json(out_json)
    reloaded = TimelinePlan.load_json(out_json)

    assert reloaded.map_name == "de_mirage"
    assert len(reloaded.clips) == 4
    assert len(reloaded.selected_clips) == 3
    assert reloaded.clips[0].kill_markers[0].offset_sec == 3.5


def test_final_round_end_tick_clamped_within_demo_total_ticks() -> None:
    match = build_sample_match()
    # Shrink demo total_ticks so Round 5's last kill (378s) sits right near demo EOF
    last_kill_tick = max(k.tick for k in match.kills if k.round_num == 5)
    match.total_ticks = last_kill_tick + 20  # < 0.5s after last kill
    match.rounds[-1].end_tick = match.total_ticks
    match.rounds[-1].official_end_tick = None

    plan = detect_highlights(match, players_filter=["donk"])
    assert len(plan.clips) == 1
    clip = plan.clips[0]
    assert clip.end_tick <= match.total_ticks
    assert clip.end_tick > last_kill_tick

    # When >0.5s remains after the last kill, leave a 0.5s safety tail margin before demo EOF
    match.total_ticks = last_kill_tick + 80
    match.rounds[-1].end_tick = match.total_ticks
    plan2 = detect_highlights(match, players_filter=["donk"])
    assert plan2.clips[0].end_tick == match.total_ticks - 32
