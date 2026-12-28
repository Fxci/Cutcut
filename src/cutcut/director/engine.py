"""AI Director orchestration: style extraction, beat-synced planning, and dataset logging."""

from __future__ import annotations

import json
import math
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, get_args

from cutcut.config import CutcutConfig
from cutcut.director.audio import analyze_audio, build_contact_sheets, detect_scene_cuts
from cutcut.director.bridge import RunnerFn, run_cli_director_prompt
from cutcut.director.local_llm import (
    HttpRequesterFn,
    build_local_director_schema,
    run_local_llm_prompt,
)
from cutcut.director.models import (
    AudioAnalysis,
    DirectedClipSpec,
    DirectorPlan,
    IntroCardSpec,
    OutroCardSpec,
    ShotCutSummary,
    StyleBlueprint,
    TransitionType,
)
from cutcut.director.producer import align_plan_to_beats
from cutcut.director.styles import (
    NATIVE_STYLE_NAME,
    build_imported_style,
    collect_reference_videos,
    ensure_style_library,
    load_style_blueprint,
    normalize_style_name,
)
from cutcut.models import HighlightClip, TimelinePlan

ProviderName = Literal["local", "agy", "codex", "manual", "rule"]
DirectorMode = Literal["deep", "fast"]
_MAX_BRIEF_BEATS = 1500
_MAX_LOCAL_BRIEF_BEATS = 200
_VALID_TRANSITIONS: frozenset[str] = frozenset(get_args(TransitionType))
_SUBCLIP_SUFFIX_RE = re.compile(r"__s\d+$")
_HARD_DEFECT_KEYWORDS = (
    "黑屏",
    "加载",
    "错位",
    "坏片",
    "无画面",
    "损坏",
    "盲穿",
    "全白",
    "闪白遮挡",
    "烟雾遮挡",
    "black",
    "corrupt",
    "loading",
    "flashbang",
)


def _base_clip_id(clip_id: str) -> str:
    """Map optional sub-clip IDs like `m01_r16__s2` back to their source candidate `clip_id`."""
    return _SUBCLIP_SUFFIX_RE.sub("", clip_id)


def _is_hard_defect_reason(reason: str) -> bool:
    low = reason.lower()
    return any(kw in low for kw in _HARD_DEFECT_KEYWORDS)


def _apply_outro_slowmo(
    plan: DirectorPlan,
    style: StyleBlueprint,
    clips_by_id: dict[str, HighlightClip],
) -> None:
    """Apply style-configured ending slow-motion tail to the final kept clip."""
    for clip in plan.clips:
        if not style.effects_enabled or style.outro_slowmo_sec <= 0.0:
            clip.tail_slowmo_sec = 0.0
            clip.tail_slowmo_speed = 1.0

    if (
        not style.effects_enabled
        or style.outro_slowmo_sec <= 0.0
        or style.outro_slowmo_speed >= 0.999
    ):
        return

    active = plan.active_clips
    if not active:
        return

    # Keep tail slow-motion strictly on the finale clip to avoid mid-video pacing drops
    for clip in active[:-1]:
        clip.tail_slowmo_sec = 0.0
        clip.tail_slowmo_speed = 1.0

    last_clip = active[-1]
    last_kill = max(last_clip.kill_offsets_sec) if last_clip.kill_offsets_sec else 0.0
    safe_start = last_kill + 0.25 if last_clip.kill_offsets_sec else 0.0

    # If the source clip has extra recorded tail after the last kill, extend smoothly for slow-mo
    orig = clips_by_id.get(_base_clip_id(last_clip.clip_id))
    if orig is not None:
        max_avail_dur = max(last_clip.duration_sec, orig.duration_sec - last_clip.trim_start_sec)
        desired_dur = safe_start + style.outro_slowmo_sec
        if last_clip.duration_sec < desired_dur <= max_avail_dur + 0.01:
            last_clip.duration_sec = round(min(max_avail_dur, desired_dur), 3)

    available_tail = max(0.0, last_clip.duration_sec - safe_start)
    requested_tail = (
        last_clip.tail_slowmo_sec if last_clip.tail_slowmo_sec >= 0.3 else style.outro_slowmo_sec
    )
    eff_tail = round(min(requested_tail, available_tail, last_clip.duration_sec * 0.6), 3)
    if eff_tail >= 0.3:
        last_clip.tail_slowmo_sec = eff_tail
        last_clip.tail_slowmo_speed = (
            last_clip.tail_slowmo_speed
            if 0.25 <= last_clip.tail_slowmo_speed < 0.999
            else style.outro_slowmo_speed
        )
        if plan.outro.enabled and last_clip.transition_after == "hard_cut":
            last_clip.transition_after = "flash_black"
            last_clip.transition_duration_sec = 0.35
    else:
        last_clip.tail_slowmo_sec = 0.0
        last_clip.tail_slowmo_speed = 1.0


def _build_style_extract_prompt(
    style_name: str,
    summaries: list[ShotCutSummary],
    *,
    include_schema: bool = True,
) -> str:
    compact_metrics = [
        {
            "video_path": s.video_path,
            "duration_sec": s.duration_sec,
            "total_cuts": len(s.cuts_sec),
            "cuts_sec_sample": s.cuts_sec[:40],
            "avg_shot_sec": s.avg_shot_sec,
            "bpm": s.bpm,
            "drop_sec": s.drop_sec,
        }
        for s in summaries
    ]
    metrics_json = json.dumps(compact_metrics, indent=2, ensure_ascii=False)
    schema_block = ""
    if include_schema:
        schema_json = json.dumps(StyleBlueprint.model_json_schema(), indent=2, ensure_ascii=False)
        schema_block = (
            "请严格返回一个符合以下 JSON Schema 的纯 JSON 对象（不要输出额外解释文字）：\n"
            f"{schema_json}\n\n"
        )
    else:
        schema_block = (
            "请严格返回符合 `--output-schema` 约束的纯 JSON 对象"
            "（不要输出额外解释文字）。\n\n"
        )
    return (
        "你是一位顶级 CS2 Fragmovie 剪辑导演。请分析提供的参考 CS2 集锦视频与客观切镜/节拍统计，"
        "反向提炼出一份可复用的剪辑风格配方 JSON（StyleBlueprint）。\n\n"
        f"目标风格名称: {style_name}\n\n"
        f"客观分析指标（切镜时间戳、平均镜头时长、BGM BPM 与高潮 Drop）:\n{metrics_json}\n\n"
        f"{schema_block}"
        "要求：\n"
        "1. 重点归纳该风格的剪辑克制度（hard_cut_ratio）、常用转场（preferred_transitions）、"
        "叙事排序策略（ordering_strategy）与片头片尾时长；\n"
        "2. 在 editing_notes 中用简洁中文写出 3~5 条可执行的具体剪辑要领。"
    )


def extract_style_blueprint(
    video_paths: list[str | Path],
    style_name: str,
    config: CutcutConfig,
    *,
    provider: Literal["local", "agy", "codex", "manual"] | None = None,
    output_path: str | Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    cli_runner: RunnerFn | None = None,
    local_http_requester: HttpRequesterFn | None = None,
    analyze_video_fn: Callable[[str | Path], ShotCutSummary] | None = None,
) -> tuple[StyleBlueprint, Path, Path | None]:
    """Extract a reusable StyleBlueprint from 1..N reference CS2 fragmovie MP4s.

    Returns:
        (blueprint, saved_style_json_path, optional_manual_kit_dir)
    """
    if not video_paths:
        raise ValueError("请至少提供 1 个参考集锦视频文件或目录。")

    clean_name = normalize_style_name(style_name)
    styles_root = ensure_style_library(config.director.styles_dir)
    target_json = (
        Path(output_path) if output_path is not None else styles_root / f"{clean_name}.json"
    )
    if output_path is None:
        if clean_name == NATIVE_STYLE_NAME:
            raise ValueError(
                "内置风格 `native` 受保护，不能覆盖；请导入到 `imported` 或新建风格名。"
            )
        if target_json.exists() and StyleBlueprint.load_json(target_json).builtin:
            raise ValueError(f"内置风格 `{clean_name}` 受保护，不能覆盖。")

    resolved_videos = collect_reference_videos(video_paths)

    analyzer = analyze_video_fn or (
        lambda p: detect_scene_cuts(p, ffmpeg_path=config.render.ffmpeg_path)
    )
    summaries = [analyzer(vp) for vp in resolved_videos]

    avg_shots = [s.avg_shot_sec for s in summaries if s.avg_shot_sec > 0]
    mean_shot = round(sum(avg_shots) / len(avg_shots), 2) if avg_shots else 5.5

    active_provider = provider or (
        config.director.provider
        if config.director.provider in ("local", "agy", "codex", "manual")
        else "manual"
    )

    prompt = _build_style_extract_prompt(
        clean_name,
        summaries,
        include_schema=active_provider not in ("codex", "local"),
    )

    if active_provider == "manual":
        kit_dir = styles_root / f"{clean_name}_manual_kit"
        kit_dir.mkdir(parents=True, exist_ok=True)
        (kit_dir / "style_extract_prompt.md").write_text(prompt, encoding="utf-8")
        (kit_dir / "style_metrics.json").write_text(
            json.dumps([s.model_dump() for s in summaries], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        (kit_dir / "style_blueprint.schema.json").write_text(
            json.dumps(StyleBlueprint.model_json_schema(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        starter = build_imported_style().model_copy(
            update={
                "name": clean_name,
                "builtin": False,
                "status": "pending_import",
                "source_videos": [str(vp) for vp in resolved_videos],
                "avg_shot_sec": mean_shot,
            }
        )
        saved = starter.save_json(target_json)
        return starter, saved, kit_dir

    if active_provider == "local":

        def _validate_style(raw: dict[str, Any]) -> StyleBlueprint:
            merged = dict(raw)
            merged["name"] = clean_name
            merged["builtin"] = False
            merged["status"] = "ready"
            merged.setdefault("effects_enabled", True)
            merged["source_videos"] = [str(vp) for vp in resolved_videos]
            return StyleBlueprint.model_validate(merged)

        _, validated_bp = run_local_llm_prompt(
            prompt,
            config.director,
            work_dir=styles_root / f"_{clean_name}_work",
            output_schema=StyleBlueprint.model_json_schema(),
            schema_name="style_blueprint",
            validate_fn=_validate_style,
            http_requester=local_http_requester,
        )
        assert validated_bp is not None
        saved = validated_bp.save_json(target_json)
        return validated_bp, saved, None

    kwargs: dict[str, Any] = {
        "work_dir": styles_root / f"_{clean_name}_work",
        "media_files": resolved_videos,
        "output_schema": StyleBlueprint.model_json_schema(),
        "runner": cli_runner,
    }
    if which_fn is not None:
        kwargs["which_fn"] = which_fn

    raw_json = run_cli_director_prompt(
        active_provider,
        prompt,
        config.director,
        **kwargs,
    )
    raw_json["name"] = clean_name
    raw_json["builtin"] = False
    raw_json["status"] = "ready"
    raw_json.setdefault("effects_enabled", True)
    raw_json["source_videos"] = [str(vp) for vp in resolved_videos]
    blueprint = StyleBlueprint.model_validate(raw_json)
    saved = blueprint.save_json(target_json)
    return blueprint, saved, None


def _nearest_beat(target_sec: float, beats: list[float]) -> float | None:
    if not beats:
        return None
    return min(beats, key=lambda b: abs(b - target_sec))


def _build_rule_director_plan(
    timeline_plan: TimelinePlan,
    style: StyleBlueprint,
    *,
    timeline_path: str = "",
    bgm_analysis: AudioAnalysis | None = None,
) -> DirectorPlan:
    """Deterministic beat-synced director (works 100% offline & serves as reliable baseline)."""
    selected = list(timeline_plan.selected_clips)
    if not selected:
        raise ValueError("timeline.json 中没有已启用的高光片段。")

    effects_on = style.effects_enabled

    # 1. Cull lower-scoring clips first when the style specifies a max target duration
    #    (user-favorited clips are always locked in and never culled).
    dropped_clips: list[HighlightClip] = []
    if effects_on and style.target_max_duration_sec is not None:
        card_overhead = (
            (style.intro_duration_sec if style.intro_duration_sec > 0 else 0.0)
            + (style.outro_duration_sec if style.outro_duration_sec > 0 else 0.0)
            + (
                style.outro_slowmo_sec * (1.0 / style.outro_slowmo_speed - 1.0)
                if style.outro_slowmo_sec > 0 and style.outro_slowmo_speed < 0.999
                else 0.0
            )
        )
        gameplay_budget = max(10.0, style.target_max_duration_sec - card_overhead)
        if sum(c.duration_sec for c in selected) > gameplay_budget:
            chosen_ids: set[str] = {c.clip_id for c in selected if c.favorite}
            acc_dur = sum(c.duration_sec for c in selected if c.clip_id in chosen_ids)
            ranked = sorted(
                (c for c in selected if c.clip_id not in chosen_ids),
                key=lambda c: (-c.score, c.source_match_index, c.round_num, c.start_tick),
            )
            for c in ranked:
                if not chosen_ids or acc_dur + c.duration_sec <= gameplay_budget:
                    chosen_ids.add(c.clip_id)
                    acc_dur += c.duration_sec
            dropped_clips = [c for c in selected if c.clip_id not in chosen_ids]
            selected = [c for c in selected if c.clip_id in chosen_ids]

    # 2. Order kept clips according to StyleBlueprint narrative arc
    if style.ordering_strategy == "chronological":
        ordered = sorted(
            selected, key=lambda c: (c.source_match_index, c.round_num, c.start_tick)
        )
    elif style.ordering_strategy == "hook_then_build":
        top = max(selected, key=lambda c: c.score)
        rest = sorted(
            [c for c in selected if c.clip_id != top.clip_id],
            key=lambda c: (c.source_match_index, c.round_num, c.start_tick),
        )
        ordered = [top, *rest]
    else:
        # climax_at_drop: medium build-up -> highest score at climax -> strong closer
        by_score = sorted(selected, key=lambda c: c.score)
        if len(by_score) <= 2:
            ordered = by_score
        else:
            climax = by_score[-1]
            middle = sorted(
                by_score[:-1],
                key=lambda c: (c.source_match_index, c.round_num, c.start_tick),
            )
            insert_pos = max(1, round(len(middle) * 0.65))
            ordered = [*middle[:insert_pos], climax, *middle[insert_pos:]]

    player_name = (
        timeline_plan.target_players[0]
        if timeline_plan.target_players
        else ordered[0].player_name
    )
    total_kills = sum(c.clip_kill_count for c in ordered)
    total_hs = sum(c.headshot_count for c in ordered)

    effective_bgm = bgm_analysis if (effects_on and style.bgm_volume > 0.0) else None

    intro = IntroCardSpec(
        enabled=effects_on and style.intro_duration_sec > 0,
        duration_sec=style.intro_duration_sec if effects_on else 0.0,
        title=f"{timeline_plan.map_name.upper()} // {player_name}",
        subtitle=f"{len(ordered)} HIGHLIGHTS · {total_kills} KILLS · {total_hs} HS",
    )
    outro = OutroCardSpec(
        enabled=effects_on and style.outro_duration_sec > 0,
        duration_sec=style.outro_duration_sec if effects_on else 0.0,
        title="GG WP",
        subtitle=f"{player_name} · {timeline_plan.map_name.upper()} · CUT BY CUTCUT",
    )

    # 2. Pick BGM start offset so the highest-scoring climax clip aligns near the BGM Drop
    bgm_offset = 0.0
    beats = effective_bgm.beats_sec if effective_bgm is not None else []
    if effective_bgm is not None and effective_bgm.drop_sec is not None:
        climax_id = max(ordered, key=lambda c: c.score).clip_id
        time_before_climax = intro.duration_sec if intro.enabled else 0.0
        for c in ordered:
            if c.clip_id == climax_id:
                first_kill_off = c.kill_markers[0].offset_sec if c.kill_markers else 2.0
                time_before_climax += first_kill_off
                break
            time_before_climax += c.duration_sec
        bgm_offset = round(max(0.0, effective_bgm.drop_sec - time_before_climax), 2)

    non_hard_transitions: list[TransitionType] = [
        t for t in style.preferred_transitions if t != "hard_cut"
    ] or ["flash_black"]

    # 3. Assign transitions & fine-tune trim_start_sec to land primary kills on BGM beats
    directed_clips: list[DirectedClipSpec] = []
    cursor_sec = intro.duration_sec if intro.enabled else 0.0

    for idx, clip in enumerate(ordered):
        raw_source = clip.recorded_path or f"{clip.clip_id}.mp4"
        trim_start = max(0.0, clip.trim_start_sec)
        kill_offsets = [m.offset_sec for m in clip.kill_markers]
        target_beat: float | None = None

        if effects_on and style.beat_sync_enabled and beats and kill_offsets:
            expected_kill_in_bgm = bgm_offset + cursor_sec + kill_offsets[0]
            beat = _nearest_beat(expected_kill_in_bgm, beats)
            if beat is not None:
                delta = expected_kill_in_bgm - beat
                if abs(delta) <= 0.45:
                    # Shift trim_start by delta so the first kill snaps cleanly onto `beat`
                    shifted = max(0.0, round(trim_start + delta, 3))
                    actual_shift = shifted - trim_start
                    trim_start = shifted
                    kill_offsets = [round(max(0.0, off - actual_shift), 3) for off in kill_offsets]
                    target_beat = round(beat, 3)

        # Restrained transitions: hard_cut inside same round; light transition across rounds/matches
        transition: TransitionType = "hard_cut"
        trans_dur = 0.0
        if effects_on and idx < len(ordered) - 1:
            next_clip = ordered[idx + 1]
            is_round_switch = (
                next_clip.source_match_index != clip.source_match_index
                or next_clip.round_num != clip.round_num
            )
            if is_round_switch and style.hard_cut_ratio < 0.95:
                transition = non_hard_transitions[idx % len(non_hard_transitions)]
                trans_dur = 0.25

        directed_clips.append(
            DirectedClipSpec(
                clip_id=clip.clip_id,
                source_path=raw_source,
                source_match_index=clip.source_match_index,
                source_map_name=clip.source_map_name or timeline_plan.map_name,
                round_num=clip.round_num,
                title=clip.title,
                keep=True,
                order_index=idx,
                trim_start_sec=round(trim_start, 3),
                duration_sec=clip.duration_sec,
                speed=1.0,
                target_beat_sec=target_beat,
                transition_after=transition,
                transition_duration_sec=trans_dur,
                kill_offsets_sec=kill_offsets,
                score=clip.score,
                tags=list(clip.tags),
                reason=(
                    "原生顺序无特效剪辑"
                    if not effects_on
                    else f"Rule director ({style.ordering_strategy})"
                ),
            )
        )
        cursor_sec += max(0.5, clip.duration_sec - trans_dur)

    for drop_offset, clip in enumerate(dropped_clips):
        directed_clips.append(
            DirectedClipSpec(
                clip_id=clip.clip_id,
                source_path=clip.recorded_path or f"{clip.clip_id}.mp4",
                source_match_index=clip.source_match_index,
                source_map_name=clip.source_map_name or timeline_plan.map_name,
                round_num=clip.round_num,
                title=clip.title,
                keep=False,
                order_index=len(ordered) + drop_offset,
                trim_start_sec=round(max(0.0, clip.trim_start_sec), 3),
                duration_sec=clip.duration_sec,
                speed=1.0,
                target_beat_sec=None,
                transition_after="hard_cut",
                transition_duration_sec=0.0,
                kill_offsets_sec=[m.offset_sec for m in clip.kill_markers],
                score=clip.score,
                tags=list(clip.tags),
                reason="按风格目标时长预算淘汰（优先级较低）",
            )
        )

    kept_count = len(ordered)
    summary = (
        f"按 `{style.name}` 风格完成原生顺序无特效编排（保留 {kept_count} 段原生画面）。"
        if not effects_on
        else (
            f"按 `{style.name}` 风格完成编排（排序策略: {style.ordering_strategy}，"
            f"精选保留 {kept_count}/{kept_count + len(dropped_clips)} 段高光"
            + (f"，BGM BPM={effective_bgm.bpm}" if effective_bgm else "，无外置 BGM")
            + "）。"
        )
    )

    plan = DirectorPlan(
        demo_path=timeline_plan.demo_path,
        timeline_path=timeline_path,
        map_name=timeline_plan.map_name,
        player_name=player_name,
        style_name=style.name,
        provider="rule",
        bgm_path=effective_bgm.audio_path if effective_bgm is not None else None,
        bgm_start_offset_sec=bgm_offset,
        bgm_volume=style.bgm_volume if effects_on else 0.0,
        game_volume=style.game_volume,
        duck_on_kills=style.duck_on_kills if effects_on else False,
        intro=intro,
        outro=outro,
        clips=directed_clips,
        reasoning_summary=summary,
    )
    _apply_outro_slowmo(plan, style, {c.clip_id: c for c in selected})
    return plan


def _select_brief_beats(
    beats: list[float],
    drop_sec: float | None,
    *,
    limit: int = _MAX_BRIEF_BEATS,
) -> list[float]:
    # shortcut: caps beat list at limit, windowing around drop_sec if longer
    if len(beats) <= limit:
        return list(beats)
    if drop_sec is not None:
        drop_idx = min(range(len(beats)), key=lambda i: abs(beats[i] - drop_sec))
        start = max(0, min(drop_idx - limit // 2, len(beats) - limit))
        return list(beats[start : start + limit])
    return list(beats[:limit])


def _build_director_brief(
    timeline_plan: TimelinePlan,
    style: StyleBlueprint,
    bgm_analysis: AudioAnalysis | None,
    *,
    compact_beats: bool = False,
) -> dict[str, Any]:
    candidates = [
        {
            "clip_id": c.clip_id,
            "match_index": c.source_match_index,
            "map_name": c.source_map_name or timeline_plan.map_name,
            "round_num": c.round_num,
            "title": c.title,
            "player_name": c.player_name,
            "duration_sec": c.duration_sec,
            "trim_start_sec": c.trim_start_sec,
            "round_kill_count": c.round_kill_count,
            "clip_kill_count": c.clip_kill_count,
            "headshot_count": c.headshot_count,
            "clutch_vs": c.clutch_vs,
            "score": c.score,
            "favorite": c.favorite,
            "tags": c.tags,
            "kill_markers": [m.model_dump() for m in c.kill_markers],
        }
        for c in timeline_plan.selected_clips
    ]
    bgm_info = None
    if bgm_analysis is not None:
        beat_limit = _MAX_LOCAL_BRIEF_BEATS if compact_beats else _MAX_BRIEF_BEATS
        bgm_info = {
            "duration_sec": bgm_analysis.duration_sec,
            "bpm": bgm_analysis.bpm,
            "drop_sec": bgm_analysis.drop_sec,
            "high_energy_windows": bgm_analysis.high_energy_windows,
            "beats_sec": _select_brief_beats(
                bgm_analysis.beats_sec, bgm_analysis.drop_sec, limit=beat_limit
            ),
            "strong_beats_sec": _select_brief_beats(
                bgm_analysis.strong_beats_sec, bgm_analysis.drop_sec, limit=beat_limit
            ),
        }
    return {
        "map_name": timeline_plan.map_name,
        "match_count": max(1, len(timeline_plan.source_demos)),
        "source_maps": timeline_plan.source_maps or [timeline_plan.map_name],
        "target_players": timeline_plan.target_players,
        "style_blueprint": style.model_dump(),
        "bgm": bgm_info,
        "candidate_clips": candidates,
    }


def _build_director_prompt(
    brief: dict[str, Any],
    *,
    mode: DirectorMode = "deep",
    include_schema: bool = True,
    include_tail_slowmo_rule: bool = True,
) -> str:
    brief_str = json.dumps(brief, indent=2, ensure_ascii=False)
    style_bp = brief.get("style_blueprint", {}) or {}
    min_spd = float(style_bp.get("min_clip_speed", 0.95))
    max_spd = float(style_bp.get("max_clip_speed", 1.05))
    min_keep_ratio = float(style_bp.get("min_keep_ratio", 0.75))
    target_min_dur = style_bp.get("target_min_duration_sec")
    target_max_dur = style_bp.get("target_max_duration_sec")
    cand_clips = brief.get("candidate_clips", [])
    cand_count = len(cand_clips)
    fav_ids = [str(c["clip_id"]) for c in cand_clips if c.get("favorite")]
    min_keep_count = min(cand_count, max(1, math.ceil(cand_count * min_keep_ratio)))
    slowmo_sec = float(style_bp.get("outro_slowmo_sec", 0.0))
    slowmo_spd = float(style_bp.get("outro_slowmo_speed", 0.5))

    favorite_rule = (
        "   - **喜爱片段严禁淘汰（最高优先级硬约束）**：用户已将以下片段标记为喜爱"
        f"（`favorite: true`）：`{', '.join(fav_ids)}`。"
        "这些片段**必须保留（`keep: true`）且不得遗漏**；"
        "如需控制总时长，请优先淘汰其他非喜爱片段；\n"
        if fav_ids
        else ""
    )

    if target_min_dur is not None or target_max_dur is not None:
        lo_s = float(target_min_dur) if target_min_dur is not None else 60.0
        hi_s = float(target_max_dur) if target_max_dur is not None else max(lo_s + 30.0, 90.0)
        keep_floor_note = (
            f"（同时不少于 {min_keep_count} 段不同原始高光）"
            if min_keep_ratio > 0.0
            else ""
        )
        curation_header = (
            f"1. **优中选优淘汰 + 目标总时长控制（核心）**：本次共 {cand_count} 段候选高光。"
            f"请充分行使导演选片与淘汰权，将**最终成片总时长（含片头片尾与结尾慢放）严格控制在 "
            f"{lo_s:.0f}~{hi_s:.0f} 秒**之间{keep_floor_note}！\n"
            "   - **积极淘汰弱片、只留精华**：当素材库充足时，大胆淘汰平庸、重复视角或含金量"
            "较低的片段（设 `keep: false` 并简述理由），优先保留 ACE / 4K / 1vN 残局 / "
            "紧凑多爆头 / 画面干净的高燃交火；若全部有效素材加起来仍不足 "
            f"{lo_s:.0f} 秒，则如实保留全部高质量镜头，不必硬凑或重复；\n"
        )
        bgm_offset_note = (
            f"若 BGM 完整时长或主 Drop（`bgm.drop_sec`）晚于目标片长上限（{hi_s:.0f}s），"
            "请主动设置 `bgm_start_offset_sec` 切入音乐中后段，使主 Drop 或核心副歌正好落在"
            "成片 55%~80% 的高潮压轴位置，同时跳过开头无鼓点清唱/静谧前奏；"
        )
    elif min_keep_ratio > 0.0:
        curation_header = (
            f"1. **紧凑节奏 + 长片拆切 + 高保留率（核心）**：本次共 {cand_count} 段候选高光，"
            f"**请至少保留 {min_keep_count} 段不同原始高光**（比例不低于 {min_keep_ratio:.0%}），"
            "但**节奏密度优先于拉满整首 BGM 时长**——绝不要为了凑满 3 分钟歌曲而保留"
            " 10~20 秒跑图/换弹/盯墙发呆画面！\n"
        )
        bgm_offset_note = (
            "若 BGM 开头存在无鼓点清唱/静谧前奏，可设置 `bgm_start_offset_sec` 跳过前奏让首段"
            "实战直接踩进鼓点；"
        )
    else:
        curation_header = (
            f"1. **优中选优淘汰 + 紧凑节奏（核心）**：本次共 {cand_count} 段候选高光，"
            "请自主行使导演淘汰权（对平庸、重复或节奏拖沓的片段设 `keep: false`），"
            "**节奏密度优先于拉满整首 BGM 时长**！\n"
        )
        bgm_offset_note = (
            "若 BGM 开头存在无鼓点清唱/静谧前奏，可设置 `bgm_start_offset_sec` 跳过前奏让首段"
            "实战直接踩进鼓点；"
        )

    if not include_tail_slowmo_rule:
        slowmo_rule = ""
    elif slowmo_sec > 0.0:
        slowmo_rule = (
            f"6. **结尾慢动作收尾**：请为最后一个保留片段在末杀之后约 0.2s 衔接约 "
            f"{slowmo_sec:.1f}s 切刀/胜利画面（末杀后总尾声约 {slowmo_sec + 0.25:.1f}s），"
            f"并设置 `tail_slowmo_sec`（约 {slowmo_sec:.1f}s）与 `tail_slowmo_speed`"
            f"（{slowmo_spd:.2f}），其余常规片段保持 "
            "`tail_slowmo_sec = 0.0`、`tail_slowmo_speed = 1.0`；\n"
        )
    else:
        slowmo_rule = (
            "6. **常规片段不启用尾段慢放**："
            "保持 `tail_slowmo_sec = 0.0`、`tail_slowmo_speed = 1.0`；\n"
        )

    if mode == "fast":
        mode_block = (
            "### 执行模式：FAST（快速纯编排）\n"
            "- 下方 `bgm.beats_sec` 已包含全曲完整节拍网格，附带联系表图像已覆盖全部候选片段；\n"
            "- 请**仅根据**下方 Brief 与附带图像直接完成选片、排序、转场与卡点规划并输出 JSON；\n"
            "- **严禁**调用 shell / FFmpeg / Python 扫描本地视频或音频，"
            "也**不要**读取项目源码。\n\n"
        )
    else:
        mode_block = (
            "### 执行模式：DEEP（深度精剪）\n"
            "- 下方 `bgm.beats_sec` 已包含全曲完整节拍网格，附带联系表图像已覆盖全部候选片段，"
            "无需重新解码分析 BGM 节拍或读取渲染器源码；\n"
            "- 你可以按需抽帧核对原片关键帧/击杀栏、主动淘汰黑屏或画面错位的坏片，"
            "并精细微调 `trim_start_sec` 与 `duration_sec` 实现精准踩拍。\n\n"
        )

    schema_section = ""
    if include_schema:
        schema_str = json.dumps(DirectorPlan.model_json_schema(), indent=2, ensure_ascii=False)
        schema_section = f"\n\n### 输出 JSON Schema\n{schema_str}\n"

    return (
        "你是一位专业 CS2 高光集锦剪辑导演（AI Director）。\n"
        "请根据下方候选高光片段的对局数据、参考风格配方（StyleBlueprint）、BGM 节拍与高潮点"
        "（以及附带的关键帧联系表图像，如有），输出完整的剪辑决策方案（DirectorPlan JSON）。\n\n"
        "编排原则与硬性约束：\n"
        f"{curation_header}"
        f"{favorite_rule}"
        "   - **单杀段时长预算**：常规单杀片段控制在 **`2.0~3.2s`**"
        "（前摇 `0.9~1.4s`、后摇 `0.5~0.9s`；副歌/Drop 高能段收紧到 "
        "`0.6~1.0s` 前摇 + `0.4~0.7s` 后摇），不要套用千篇一律的 2.2s+1.6s 模板；\n"
        "   - **长片段必须拆子切片跳过空窗**：包含紧凑连杀（<=3 秒内连杀或 `3K 3HS`）时"
        "优先**完整保留全部击杀**；但只要同一段原片内相邻两杀间隔 **超过 `4.0s`**"
        "（纯跑图、换弹或盯掩体等待），请将该原片拆成多个子切片"
        "（使用 `<clip_id>__s1`、`<clip_id>__s2` 命名，共享同一原片并分别填写各自的 "
        "`trim_start_sec`、`duration_sec` 与 `kill_offsets_sec`）跳过中间死寂，"
        "不要整段硬塞进副歌或高能窗口；\n"
        "   - **主动淘汰脏镜头**：可淘汰确实存在黑屏、加载界面、视角错位、全屏浓烟盲穿看不到目标或 "
        "60% 以上闪光发白遮挡的镜头；\n"
        f"2. **严禁明显加速（核心）**：所有实战片段 `speed` 必须严格控制在 "
        f"**[{min_spd:.2f}, {max_spd:.2f}]** 范围内（首选 `1.0` 原速）。多杀片段只需对齐"
        "主击杀/首杀或末杀拍点，**严禁为了凑齐段内两次击杀而把全段加速到 1.1x~1.8x 快进**；\n"
        "3. **音乐结构与起播偏移**：通过 `order_index` 打造起承转合"
        f"（高光钩子、高潮压轴踩在 `bgm.drop_sec`）；{bgm_offset_note}"
        "`bgm.high_energy_windows` 与副歌区间内**严禁出现 >3.5s 的跑图/换弹/盯掩体空窗**；\n"
        "4. **转场设计**：同回合连杀与同原片子切片之间优先 `hard_cut`；在进出副歌、Drop 切换"
        "或跨地图大段落边界适度使用短促 `flash_white` / `flash_black` / `zoom_blur` / "
        "`whip_left`（`0.10~0.18s`）增强段落呼吸感；\n"
        "5. **强拍优先对齐与片头片尾**：微调 `trim_start_sec` 让关键击杀优先精准踩在 "
        "`bgm.strong_beats_sec`（4/4 重拍与底鼓重音）上，其次才是普通 `bgm.beats_sec`；"
        "`target_beat_sec` 填你实际锚定的那个击杀（首杀或末杀均可）所对准的鼓点时间戳；"
        "`kill_offsets_sec` 按裁切后的源片时间填写，并设计有冲击力的 `intro` / `outro` 文案；\n"
        f"{slowmo_rule}\n"
        "渲染时序参考：\n"
        "- 若启用片头，片头与首段之间会自动叠加 "
        "`min(0.25, intro.duration_sec * 0.35)` 秒 `flash_black` 过渡；\n"
        "- 存在片头或任意非硬切转场时，渲染器通过 `xfade` 拼接片段（`hard_cut` 重叠 `0.04s`，"
        "其他转场重叠 `transition_duration_sec`）。\n\n"
        f"{mode_block}"
        "输出格式：\n"
        "- 每个片段的 `clip_id` 必须来自下方 `candidate_clips`（对长原片拆分多个非连续切点时，"
        "使用 `<clip_id>__s1`、`<clip_id>__s2` 后缀，确保每条 `clip_id` 全局唯一）；\n"
        "- 只输出合法的纯 JSON 对象，严格匹配输出 JSON Schema。\n\n"
        f"### 输入素材 Brief\n{brief_str}"
        f"{schema_section}"
    )


def _coerce_float(
    value: Any,
    default: float,
    *,
    lo: float | None = None,
    hi: float | None = None,
) -> float:
    if value is None or isinstance(value, bool):
        num = default
    else:
        try:
            num = float(value)
            if not math.isfinite(num):
                num = default
        except (TypeError, ValueError):
            num = default
    if lo is not None:
        num = max(lo, num)
    if hi is not None:
        num = min(hi, num)
    return num


def _coerce_int(
    value: Any,
    default: int,
    *,
    lo: int | None = None,
    hi: int | None = None,
) -> int:
    if value is None or isinstance(value, bool):
        num = default
    else:
        try:
            fval = float(value)
            num = round(fval) if math.isfinite(fval) else default
        except (TypeError, ValueError):
            num = default
    if lo is not None:
        num = max(lo, num)
    if hi is not None:
        num = min(hi, num)
    return num


def _coerce_optional_nonneg_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0.0:
        return None
    return round(num, 3)


def _sanitize_ai_clip(
    item: dict[str, Any],
    *,
    idx: int,
    final_cid: str,
    orig: HighlightClip,
    base_spec: DirectedClipSpec | None,
    timeline_plan: TimelinePlan,
    style: StyleBlueprint,
) -> dict[str, Any]:
    merged = dict(item)
    merged["clip_id"] = final_cid
    # Always trust local recorded path rather than AI-hallucinated paths
    merged["source_path"] = orig.recorded_path or (
        base_spec.source_path if base_spec else f"{orig.clip_id}.mp4"
    )
    merged["source_match_index"] = orig.source_match_index
    merged["source_map_name"] = orig.source_map_name or timeline_plan.map_name
    merged["round_num"] = _coerce_int(merged.get("round_num"), orig.round_num, lo=0)
    merged["title"] = str(merged.get("title") or orig.title)
    merged["keep"] = True if merged.get("keep") is None else bool(merged.get("keep"))
    merged["order_index"] = _coerce_int(merged.get("order_index"), idx, lo=0)

    base_trim = max(0.0, orig.trim_start_sec)
    trim_start = round(_coerce_float(merged.get("trim_start_sec"), base_trim, lo=0.0), 3)
    merged["trim_start_sec"] = trim_start

    default_dur = orig.duration_sec
    if merged.get("duration_sec") is None and merged.get("trim_end_sec") is not None:
        trim_end = _coerce_float(
            merged.get("trim_end_sec"),
            trim_start + orig.duration_sec,
            lo=trim_start + 0.5,
        )
        default_dur = max(0.5, trim_end - trim_start)
    merged.pop("trim_end_sec", None)
    merged["duration_sec"] = round(
        _coerce_float(merged.get("duration_sec"), default_dur, lo=0.5), 3
    )

    raw_kills = merged.get("kill_offsets_sec")
    if isinstance(raw_kills, list):
        merged["kill_offsets_sec"] = [
            k
            for raw_k in raw_kills
            if (k := _coerce_optional_nonneg_float(raw_k)) is not None
        ]
    else:
        merged["kill_offsets_sec"] = [m.offset_sec for m in orig.kill_markers]

    merged["score"] = _coerce_float(merged.get("score"), orig.score)
    raw_tags = merged.get("tags")
    merged["tags"] = (
        [str(t) for t in raw_tags if t is not None]
        if isinstance(raw_tags, list)
        else list(orig.tags)
    )
    merged["reason"] = "" if merged.get("reason") is None else str(merged.get("reason"))
    merged["target_beat_sec"] = _coerce_optional_nonneg_float(merged.get("target_beat_sec"))

    # Coerce non-canonical transition names sometimes emitted by smaller local models
    raw_trans = str(merged.get("transition_after") or "hard_cut").strip().lower()
    if raw_trans not in _VALID_TRANSITIONS:
        merged["transition_after"] = (
            "hard_cut" if raw_trans in ("cut", "none", "") else "flash_black"
        )
    else:
        merged["transition_after"] = raw_trans
    default_tdur = 0.0 if merged["transition_after"] == "hard_cut" else 0.25
    merged["transition_duration_sec"] = round(
        _coerce_float(merged.get("transition_duration_sec"), default_tdur, lo=0.0, hi=1.5),
        3,
    )

    # Enforce style speed bounds & zero-effect native invariants
    if not style.effects_enabled:
        merged["speed"] = 1.0
        merged["tail_slowmo_sec"] = 0.0
        merged["tail_slowmo_speed"] = 1.0
        merged["transition_after"] = "hard_cut"
        merged["transition_duration_sec"] = 0.0
        merged["target_beat_sec"] = None
        merged["trim_start_sec"] = base_trim
    else:
        raw_speed = _coerce_float(merged.get("speed"), 1.0, lo=0.5, hi=2.0)
        merged["speed"] = round(
            max(style.min_clip_speed, min(style.max_clip_speed, raw_speed)), 4
        )
        merged["tail_slowmo_sec"] = round(
            _coerce_float(merged.get("tail_slowmo_sec"), 0.0, lo=0.0, hi=6.0), 3
        )
        merged["tail_slowmo_speed"] = round(
            _coerce_float(merged.get("tail_slowmo_speed"), 1.0, lo=0.25, hi=1.0), 4
        )

    return merged


def _enforce_favorite_clips(
    sanitized_clips: list[dict[str, Any]],
    clips_by_id: dict[str, HighlightClip],
    baseline_by_id: dict[str, DirectedClipSpec],
    timeline_plan: TimelinePlan,
    style: StyleBlueprint,
) -> int:
    """Guarantee every user-favorited clip stays kept even if AI dropped or omitted it."""
    fav_originals = [c for c in clips_by_id.values() if c.favorite]
    if not fav_originals:
        return 0

    kept_items = [c for c in sanitized_clips if c.get("keep", True)]
    kept_base_ids = {_base_clip_id(str(c["clip_id"])) for c in kept_items}
    enforced: list[dict[str, Any]] = []

    for orig in fav_originals:
        if orig.clip_id in kept_base_ids:
            continue

        existing_dropped = next(
            (
                c
                for c in sanitized_clips
                if _base_clip_id(str(c["clip_id"])) == orig.clip_id and not c.get("keep", True)
            ),
            None,
        )
        if existing_dropped is not None:
            prev_reason = str(existing_dropped.get("reason", "")).strip()
            existing_dropped["keep"] = True
            existing_dropped["reason"] = (
                f"用户喜爱片段强制保留（原说明：{prev_reason}）"
                if prev_reason
                else "用户喜爱片段强制保留"
            )
            enforced.append(existing_dropped)
        else:
            base_spec = baseline_by_id.get(orig.clip_id)
            seed: dict[str, Any] = (
                base_spec.model_dump()
                if base_spec is not None
                else {"clip_id": orig.clip_id}
            )
            seed["keep"] = True
            seed["transition_after"] = "hard_cut"
            seed["transition_duration_sec"] = 0.0
            seed["reason"] = "用户喜爱片段强制保留（AI 遗漏自动补回）"
            added = _sanitize_ai_clip(
                seed,
                idx=len(sanitized_clips),
                final_cid=orig.clip_id,
                orig=orig,
                base_spec=base_spec,
                timeline_plan=timeline_plan,
                style=style,
            )
            sanitized_clips.append(added)
            enforced.append(added)
        kept_base_ids.add(orig.clip_id)

    if enforced:
        kept_ordered = sorted(kept_items, key=lambda c: int(c.get("order_index", 0)))
        if len(kept_ordered) >= 1:
            new_kept = [*kept_ordered[:-1], *enforced, kept_ordered[-1]]
        else:
            new_kept = enforced
        still_dropped = [c for c in sanitized_clips if not c.get("keep", True)]
        for idx, item in enumerate([*new_kept, *still_dropped]):
            item["order_index"] = idx
    return len(enforced)


def _restore_min_keep_clips(
    sanitized_clips: list[dict[str, Any]],
    clips_by_id: dict[str, HighlightClip],
    style: StyleBlueprint,
) -> int:
    """Enforce minimum keep ratio across distinct source clips (never restoring hard defects)."""
    if not (style.effects_enabled and style.min_keep_ratio > 0.0):
        return 0

    distinct_present = {_base_clip_id(str(c["clip_id"])) for c in sanitized_clips}
    min_keep_target = min(
        len(distinct_present), max(1, math.ceil(len(distinct_present) * style.min_keep_ratio))
    )
    kept_items = [c for c in sanitized_clips if c.get("keep", True)]
    kept_base_ids = {_base_clip_id(str(c["clip_id"])) for c in kept_items}
    if len(kept_base_ids) >= min_keep_target:
        return 0

    dropped_by_base: dict[str, dict[str, Any]] = {}
    for c in sanitized_clips:
        bc = _base_clip_id(str(c["clip_id"]))
        if (
            not c.get("keep", True)
            and bc not in kept_base_ids
            and bc not in dropped_by_base
            and not _is_hard_defect_reason(str(c.get("reason", "")))
        ):
            dropped_by_base[bc] = c
    dropped_pool = list(dropped_by_base.values())
    dropped_pool.sort(key=lambda c: (-float(c.get("score", 0.0)), int(c.get("order_index", 0))))
    needed = min_keep_target - len(kept_base_ids)
    max_dur_cap = style.target_max_duration_sec
    current_dur = sum(
        float(c.get("duration_sec", 0.0)) / max(float(c.get("speed", 1.0)), 0.1)
        for c in kept_items
    )
    restored: list[dict[str, Any]] = []
    for item in dropped_pool:
        if len(restored) >= needed:
            break
        orig = clips_by_id[_base_clip_id(str(item["clip_id"]))]
        est_dur = min(orig.duration_sec, 6.0) if orig.duration_sec > 8.0 else orig.duration_sec
        if max_dur_cap is not None and current_dur + est_dur > max_dur_cap:
            continue
        current_dur += est_dur
        restored.append(item)

    for item in restored:
        orig = clips_by_id[_base_clip_id(str(item["clip_id"]))]
        item["keep"] = True
        item["speed"] = 1.0
        item["transition_after"] = "hard_cut"
        item["transition_duration_sec"] = 0.0
        # Compact overly long (>8s) restored clips around their densest kill burst while
        # preserving orig.trim_start_sec (seek lead-in offset in the recorded source file).
        if orig.duration_sec > 8.0 and orig.kill_markers:
            base_trim = max(0.0, orig.trim_start_sec)
            first_k = orig.kill_markers[0].offset_sec
            burst_end = first_k
            for m in orig.kill_markers[1:]:
                if m.offset_sec - burst_end <= 4.5:
                    burst_end = m.offset_sec
                else:
                    break
            trim_s = round(max(0.0, first_k - 2.0), 3)
            trim_e = round(min(orig.duration_sec, burst_end + 2.2), 3)
            item["trim_start_sec"] = round(base_trim + trim_s, 3)
            item["duration_sec"] = round(max(1.5, trim_e - trim_s), 3)
            item["kill_offsets_sec"] = [
                round(m.offset_sec - trim_s, 3)
                for m in orig.kill_markers
                if trim_s <= m.offset_sec <= trim_e
            ]
        item["reason"] = f"按风格保底保留率自动补回高光（原说明：{item.get('reason', '')}）"

    if restored:
        kept_ordered = sorted(kept_items, key=lambda c: int(c.get("order_index", 0)))
        # Keep original finale clip at the very end for closing slow-motion
        if len(kept_ordered) >= 1:
            new_kept = [*kept_ordered[:-1], *restored, kept_ordered[-1]]
        else:
            new_kept = restored
        still_dropped = [c for c in sanitized_clips if not c.get("keep", True)]
        for idx, item in enumerate([*new_kept, *still_dropped]):
            item["order_index"] = idx
    return len(restored)


def _reconcile_ai_plan(
    raw_plan: dict[str, Any],
    timeline_plan: TimelinePlan,
    baseline: DirectorPlan,
    style: StyleBlueprint,
    provider: str,
) -> DirectorPlan:
    """Validate AI JSON while binding file paths and style invariants back to trusted clips."""
    clips_by_id: dict[str, HighlightClip] = {c.clip_id: c for c in timeline_plan.selected_clips}
    baseline_by_id: dict[str, DirectedClipSpec] = {c.clip_id: c for c in baseline.clips}

    raw_clips = raw_plan.get("clips") or []
    if not isinstance(raw_clips, list):
        raw_clips = []

    sanitized_clips: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for idx, item in enumerate(raw_clips):
        if not isinstance(item, dict):
            continue
        raw_cid = str(item.get("clip_id", "")).strip()
        base_cid = _base_clip_id(raw_cid)
        if base_cid not in clips_by_id:
            continue

        # Allow splitting one recorded clip into non-contiguous sub-clips (`id__s1`, `__s2`)
        # while guaranteeing every DirectedClipSpec keeps a unique `clip_id`.
        final_cid = raw_cid
        if final_cid in used_ids:
            seq = 2
            while f"{base_cid}__s{seq}" in used_ids:
                seq += 1
            final_cid = f"{base_cid}__s{seq}"
        used_ids.add(final_cid)

        sanitized_clips.append(
            _sanitize_ai_clip(
                item,
                idx=idx,
                final_cid=final_cid,
                orig=clips_by_id[base_cid],
                base_spec=baseline_by_id.get(base_cid),
                timeline_plan=timeline_plan,
                style=style,
            )
        )

    if not sanitized_clips:
        raise ValueError("AI 返回的 DirectorPlan 未包含任何有效的 candidate clip_id。")

    enforced_fav_count = _enforce_favorite_clips(
        sanitized_clips, clips_by_id, baseline_by_id, timeline_plan, style
    )
    restored_count = _restore_min_keep_clips(sanitized_clips, clips_by_id, style)

    if not style.effects_enabled and style.ordering_strategy == "chronological":
        sanitized_clips.sort(
            key=lambda item: (
                clips_by_id[_base_clip_id(str(item["clip_id"]))].source_match_index,
                clips_by_id[_base_clip_id(str(item["clip_id"]))].round_num,
                clips_by_id[_base_clip_id(str(item["clip_id"]))].start_tick,
                float(item.get("trim_start_sec", 0.0)),
            )
        )
        for idx, item in enumerate(sanitized_clips):
            item["order_index"] = idx

    payload = dict(raw_plan)
    payload["demo_path"] = timeline_plan.demo_path
    payload["timeline_path"] = baseline.timeline_path
    payload["map_name"] = timeline_plan.map_name
    payload["player_name"] = baseline.player_name
    payload["style_name"] = baseline.style_name
    payload["provider"] = provider
    payload["bgm_path"] = baseline.bgm_path
    payload["bgm_start_offset_sec"] = round(
        _coerce_float(payload.get("bgm_start_offset_sec"), baseline.bgm_start_offset_sec, lo=0.0),
        3,
    )
    payload["bgm_volume"] = round(
        _coerce_float(payload.get("bgm_volume"), baseline.bgm_volume, lo=0.0, hi=1.5), 4
    )
    payload["game_volume"] = round(
        _coerce_float(payload.get("game_volume"), baseline.game_volume, lo=0.0, hi=2.0), 4
    )
    payload["duck_on_kills"] = (
        baseline.duck_on_kills
        if payload.get("duck_on_kills") is None
        else bool(payload.get("duck_on_kills"))
    )
    payload["reasoning_summary"] = (
        "" if payload.get("reasoning_summary") is None else str(payload.get("reasoning_summary"))
    )
    for card_key, base_card in (("intro", baseline.intro), ("outro", baseline.outro)):
        raw_card = payload.get(card_key)
        merged_card = base_card.model_dump()
        if isinstance(raw_card, dict):
            merged_card.update({k: v for k, v in raw_card.items() if v is not None})
        merged_card["enabled"] = bool(merged_card.get("enabled", base_card.enabled))
        merged_card["duration_sec"] = round(
            _coerce_float(
                merged_card.get("duration_sec"), base_card.duration_sec, lo=0.0, hi=10.0
            ),
            3,
        )
        merged_card["fade_sec"] = round(
            _coerce_float(merged_card.get("fade_sec"), base_card.fade_sec, lo=0.0, hi=2.0),
            3,
        )
        merged_card["title"] = str(merged_card.get("title") or base_card.title)
        merged_card["subtitle"] = str(merged_card.get("subtitle") or "")
        merged_card["accent_color"] = str(merged_card.get("accent_color") or base_card.accent_color)
        payload[card_key] = merged_card
    payload["clips"] = sanitized_clips
    if enforced_fav_count > 0:
        prev_note = str(payload.get("reasoning_summary", "")).strip()
        fav_note = f"（已强制保留 {enforced_fav_count} 段用户喜爱片段）"
        payload["reasoning_summary"] = f"{prev_note} {fav_note}".strip()
    if restored_count > 0:
        prev_note = str(payload.get("reasoning_summary", "")).strip()
        extra = (
            f"（已按风格最低保留率 {style.min_keep_ratio:.0%} "
            f"自动补回 {restored_count} 段有效高光）"
        )
        payload["reasoning_summary"] = f"{prev_note} {extra}".strip()

    if not style.effects_enabled:
        payload["bgm_path"] = None
        payload["bgm_start_offset_sec"] = 0.0
        payload["bgm_volume"] = 0.0
        payload["duck_on_kills"] = False
        payload["intro"] = baseline.intro.model_dump()
        payload["outro"] = baseline.outro.model_dump()

    validated = DirectorPlan.model_validate(payload)
    _apply_outro_slowmo(validated, style, clips_by_id)
    return validated


def _append_dataset_record(
    config: CutcutConfig,
    *,
    provider: str,
    brief: dict[str, Any],
    plan: DirectorPlan,
) -> Path | None:
    if not config.director.save_dataset:
        return None
    ds_dir = Path(config.director.dataset_dir)
    ds_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = ds_dir / "director_runs.jsonl"
    record = {
        "timestamp": datetime.now(tz=UTC).isoformat(),
        "provider": provider,
        "style_name": plan.style_name,
        "brief": brief,
        "plan": plan.model_dump(),
    }
    with jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return jsonl_path


def generate_director_plan(
    timeline_plan: TimelinePlan,
    config: CutcutConfig,
    *,
    timeline_path: str | Path = "",
    bgm_path: str | Path | None = None,
    style_ref: str | Path | None = None,
    provider: ProviderName | None = None,
    mode: DirectorMode | None = None,
    timeout_sec: int | None = None,
    work_dir: str | Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    cli_runner: RunnerFn | None = None,
    local_http_requester: HttpRequesterFn | None = None,
    bgm_analyzer: Callable[[str | Path], AudioAnalysis] | None = None,
    soft_timeout: bool = False,
    on_output_line: Callable[[str], None] | None = None,
    on_soft_timeout: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[DirectorPlan, Path | None]:
    """Generate a DirectorPlan via `local` LLM, `agy`, `codex`, `manual`, or `rule` engine.

    Returns:
        (director_plan, optional_manual_kit_dir)
    """
    active_provider: ProviderName = provider or config.director.provider
    cfg_updates: dict[str, Any] = {}
    if mode is not None:
        cfg_updates["mode"] = mode
    if timeout_sec is not None:
        cfg_updates["timeout_sec"] = timeout_sec
    director_cfg = (
        config.director.model_copy(update=cfg_updates) if cfg_updates else config.director
    )
    style = load_style_blueprint(
        style_ref or config.director.default_style,
        styles_dir=config.director.styles_dir,
    )

    bgm_analysis: AudioAnalysis | None = None
    if bgm_path is not None and style.effects_enabled and style.bgm_volume > 0.0:
        analyzer = bgm_analyzer or (
            lambda p: analyze_audio(p, ffmpeg_path=config.render.ffmpeg_path)
        )
        bgm_analysis = analyzer(bgm_path)

    out_work = (
        Path(work_dir)
        if work_dir is not None
        else (
            Path(timeline_path).parent
            if timeline_path
            else Path(config.workspace_dir) / Path(timeline_plan.demo_path).stem
        )
    )
    out_work.mkdir(parents=True, exist_ok=True)

    baseline = _build_rule_director_plan(
        timeline_plan,
        style,
        timeline_path=str(timeline_path),
        bgm_analysis=bgm_analysis,
    )
    fps = config.render.fps or 60
    should_snap_beats = (
        style.effects_enabled
        and style.beat_sync_enabled
        and bgm_analysis is not None
        and bool(bgm_analysis.beats_sec)
    )
    if should_snap_beats and bgm_analysis is not None:
        align_plan_to_beats(
            baseline,
            bgm_analysis.beats_sec,
            fps=fps,
            strong_beats_sec=bgm_analysis.strong_beats_sec,
        )
    brief = _build_director_brief(
        timeline_plan,
        style,
        bgm_analysis,
        compact_beats=active_provider == "local",
    )

    if active_provider == "rule":
        _append_dataset_record(config, provider="rule", brief=brief, plan=baseline)
        return baseline, None

    # Best-effort paginated contact sheets covering all recorded selected clips.
    # Skip frame extraction for text-only local models (`local_vision=False`) to stay fast.
    contact_sheets: list[Path] = []
    if active_provider != "local" or director_cfg.local_vision:
        try:
            contact_sheets = build_contact_sheets(
                timeline_plan.selected_clips,
                out_work / "director_contact_sheet.jpg",
                ffmpeg_path=config.render.ffmpeg_path,
            )
        except Exception:
            contact_sheets = []

    prompt = _build_director_prompt(
        brief,
        mode="fast" if active_provider == "local" else director_cfg.mode,
        include_schema=active_provider not in ("codex", "local"),
        include_tail_slowmo_rule=active_provider != "local",
    )

    if active_provider == "manual":
        kit_dir = out_work / "director_manual_kit"
        kit_dir.mkdir(parents=True, exist_ok=True)
        (kit_dir / "director_brief.json").write_text(
            json.dumps(brief, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        (kit_dir / "director_prompt.md").write_text(prompt, encoding="utf-8")
        (kit_dir / "director_plan.schema.json").write_text(
            json.dumps(DirectorPlan.model_json_schema(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        baseline.provider = "manual"
        return baseline, kit_dir

    if active_provider == "local":
        _, plan_obj = run_local_llm_prompt(
            prompt,
            director_cfg,
            work_dir=out_work,
            image_files=contact_sheets or None,
            output_schema=build_local_director_schema(),
            schema_name="director_plan",
            validate_fn=lambda raw: _reconcile_ai_plan(
                raw, timeline_plan, baseline, style, provider="local"
            ),
            http_requester=local_http_requester,
            soft_timeout=soft_timeout,
            on_output_line=on_output_line,
            on_soft_timeout=on_soft_timeout,
            cancel_event=cancel_event,
        )
        assert plan_obj is not None
        plan = plan_obj
    else:
        kwargs: dict[str, Any] = {
            "work_dir": out_work,
            "media_files": contact_sheets,
            "output_schema": DirectorPlan.model_json_schema(),
            "runner": cli_runner,
            "soft_timeout": soft_timeout,
            "on_output_line": on_output_line,
            "on_soft_timeout": on_soft_timeout,
            "cancel_event": cancel_event,
        }
        if which_fn is not None:
            kwargs["which_fn"] = which_fn

        raw_plan = run_cli_director_prompt(
            active_provider,
            prompt,
            director_cfg,
            **kwargs,
        )
        plan = _reconcile_ai_plan(
            raw_plan, timeline_plan, baseline, style, provider=active_provider
        )
    if should_snap_beats and bgm_analysis is not None:
        align_plan_to_beats(
            plan,
            bgm_analysis.beats_sec,
            fps=fps,
            strong_beats_sec=bgm_analysis.strong_beats_sec,
        )
    _append_dataset_record(config, provider=active_provider, brief=brief, plan=plan)
    return plan, None
