"""CS2 highlight detection, 1vN clutch analysis, and smart kill-clustering."""

from __future__ import annotations

import re
from collections import defaultdict

from cutcut.config import HighlightRulesConfig
from cutcut.models import (
    HighlightClip,
    KillEvent,
    KillMarker,
    MatchData,
    RoundInfo,
    TimelinePlan,
)


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", text.strip()).strip("_").lower()
    return cleaned[:24] or "player"


def _resolve_target_steamids(match: MatchData, players_filter: list[str] | None) -> set[str] | None:
    """Match player queries (SteamID64 or case-insensitive name substring) to SteamIDs."""
    if not players_filter:
        return None

    queries = [q.strip() for q in players_filter if q.strip()]
    if not queries:
        return None

    matched: set[str] = set()
    roster: dict[str, str] = {p.steamid: p.name for p in match.players}
    for k in match.kills:
        roster.setdefault(k.attacker_steamid, k.attacker_name)

    for query in queries:
        q_lower = query.lower()
        for sid, name in roster.items():
            if sid == query or q_lower in name.lower():
                matched.add(sid)

    return matched


def _compute_round_clutches(
    rnd: RoundInfo,
    round_kills: list[KillEvent],
    match: MatchData,
) -> tuple[dict[str, int], set[int]]:
    """Simulate alive counts in a round to detect 1vN clutches won.

    Returns:
        (clutch_wins_by_steamid, clutch_kill_ticks_set)
    """
    ct_alive: set[str] = set(rnd.ct_players)
    t_alive: set[str] = set(rnd.t_players)

    # Fallback: infer participating teams from round kills and static roster
    if not ct_alive or not t_alive:
        for k in round_kills:
            if k.attacker_team == 3:
                ct_alive.add(k.attacker_steamid)
            elif k.attacker_team == 2:
                t_alive.add(k.attacker_steamid)
            if k.victim_team == 3:
                ct_alive.add(k.victim_steamid)
            elif k.victim_team == 2:
                t_alive.add(k.victim_steamid)
        for p in match.players:
            if p.team_number == 3 and len(ct_alive) < 5:
                ct_alive.add(p.steamid)
            elif p.team_number == 2 and len(t_alive) < 5:
                t_alive.add(p.steamid)

    if not ct_alive or not t_alive:
        return {}, set()

    entered_clutch: dict[str, int] = {}  # steamid -> enemy count when entering 1vN
    clutch_kill_ticks: set[int] = set()

    def check_entry() -> None:
        if len(ct_alive) == 1 and len(t_alive) >= 1:
            sole = next(iter(ct_alive))
            entered_clutch.setdefault(sole, len(t_alive))
        if len(t_alive) == 1 and len(ct_alive) >= 1:
            sole = next(iter(t_alive))
            entered_clutch.setdefault(sole, len(ct_alive))

    check_entry()

    for kill in sorted(round_kills, key=lambda k: k.tick):
        if kill.attacker_steamid in entered_clutch and not kill.is_teamkill and not kill.is_suicide:
            clutch_kill_ticks.add(kill.tick)

        ct_alive.discard(kill.victim_steamid)
        t_alive.discard(kill.victim_steamid)
        check_entry()

    clutch_wins: dict[str, int] = {}
    for sid, vs_count in entered_clutch.items():
        # Player must belong to the winning team (or be last alive if winner_team unknown)
        in_ct = sid in ct_alive
        in_t = sid in t_alive
        if rnd.winner_team == 3 and (
            in_ct or (len(t_alive) == 0 and sid in (set(rnd.ct_players) or {sid}))
        ):
            # Confirm player was CT
            was_ct = in_ct or sid in rnd.ct_players or any(
                k.attacker_steamid == sid and k.attacker_team == 3 for k in round_kills
            )
            if was_ct:
                clutch_wins[sid] = vs_count
        elif rnd.winner_team == 2:
            was_t = in_t or sid in rnd.t_players or any(
                k.attacker_steamid == sid and k.attacker_team == 2 for k in round_kills
            )
            if was_t:
                clutch_wins[sid] = vs_count
        elif rnd.winner_team is None and (
            (in_ct and len(t_alive) == 0) or (in_t and len(ct_alive) == 0)
        ):
            clutch_wins[sid] = vs_count

    return clutch_wins, clutch_kill_ticks


def _has_fast_multikill(kills: list[KillEvent], tickrate: float, window_sec: float) -> bool:
    if len(kills) < 2:
        return False
    max_ticks = window_sec * tickrate
    return any((kills[i].tick - kills[i - 1].tick) <= max_ticks for i in range(1, len(kills)))


def _cluster_kills(
    kills: list[KillEvent],
    tickrate: float,
    max_gap_sec: float,
) -> list[list[KillEvent]]:
    """Split a round's kills into compact contiguous segments to skip long dead-air rotations."""
    if not kills:
        return []
    ordered = sorted(kills, key=lambda k: k.tick)
    max_gap_ticks = max_gap_sec * tickrate

    clusters: list[list[KillEvent]] = [[ordered[0]]]
    for kill in ordered[1:]:
        if (kill.tick - clusters[-1][-1].tick) <= max_gap_ticks:
            clusters[-1].append(kill)
        else:
            clusters.append([kill])
    return clusters


def _score_clip(
    round_kill_count: int,
    cluster_kills: list[KillEvent],
    clutch_vs: int,
    tickrate: float,
) -> float:
    score = round_kill_count * 10.0
    if round_kill_count == 4:
        score += 15.0
    elif round_kill_count >= 5:
        score += 35.0

    if clutch_vs > 0:
        score += clutch_vs * 12.0

    for kill in cluster_kills:
        if kill.headshot:
            score += 2.5
        if kill.noscope:
            score += 6.0
        if kill.thrusmoke:
            score += 5.0
        if kill.attackerblind:
            score += 6.0
        if kill.penetrated > 0:
            score += 4.0
        if kill.attackerinair:
            score += 6.0

    if len(cluster_kills) >= 2:
        span_sec = (cluster_kills[-1].tick - cluster_kills[0].tick) / tickrate
        avg_gap = span_sec / (len(cluster_kills) - 1)
        if avg_gap <= 3.0:
            score += 8.0

    return round(score, 1)


def _build_tags_and_title(
    round_num: int,
    player_name: str,
    round_kill_count: int,
    cluster_kills: list[KillEvent],
    clutch_vs: int,
    segment_index: int,
    total_segments: int,
) -> tuple[list[str], str]:
    tags: list[str] = []
    kill_label = "ACE" if round_kill_count >= 5 else f"{round_kill_count}K"
    tags.append(kill_label)

    if clutch_vs > 0:
        tags.append(f"CLUTCH_1V{clutch_vs}")

    hs_count = sum(1 for k in cluster_kills if k.headshot)
    if hs_count > 0:
        tags.append(f"{hs_count}HS")

    for special in ("NOSCOPE", "SMOKE", "BLIND", "WALLBANG", "AIR"):
        if any(special in k.style_tags() for k in cluster_kills):
            tags.append(special)

    extras: list[str] = []
    if clutch_vs > 0:
        extras.append(f"1v{clutch_vs} Clutch")
    if hs_count > 0:
        extras.append(f"{hs_count}HS")
    if total_segments > 1:
        extras.append(f"Part {segment_index}/{total_segments}")

    suffix = f" ({', '.join(extras)})" if extras else ""
    title = f"R{round_num:02d} | {player_name} | {kill_label}{suffix}"
    return tags, title


def detect_highlights(
    match: MatchData,
    rules: HighlightRulesConfig | None = None,
    players_filter: list[str] | None = None,
) -> TimelinePlan:
    """Detect CS2 highlights from parsed MatchData and output a TimelinePlan."""
    rules = rules or HighlightRulesConfig()
    tickrate = match.tickrate if match.tickrate > 0 else 64.0
    target_steamids = _resolve_target_steamids(match, players_filter)

    rounds_by_num: dict[int, RoundInfo] = {r.round_num: r for r in match.rounds}
    player_slot_map: dict[str, int] = {
        p.steamid: (p.user_id if p.user_id is not None else idx)
        for idx, p in enumerate(match.players, start=1)
    }
    kills_by_round: dict[int, list[KillEvent]] = defaultdict(list)
    for kill in match.kills:
        kills_by_round[kill.round_num].append(kill)

    pre_roll_ticks = round(rules.pre_roll_sec * tickrate)
    post_roll_ticks = round(rules.post_roll_sec * tickrate)
    merge_overlap_ticks = round(1.0 * tickrate)

    clips: list[HighlightClip] = []

    for round_num in sorted(kills_by_round):
        rnd = rounds_by_num.get(round_num)
        if rnd is not None and rules.skip_warmup and rnd.is_warmup:
            continue

        round_all_kills = sorted(kills_by_round[round_num], key=lambda k: k.tick)
        clutch_wins: dict[str, int] = {}
        if rnd is not None and rules.include_clutches:
            clutch_wins, _ = _compute_round_clutches(rnd, round_all_kills, match)

        # Group valid kills by attacker
        by_attacker: dict[str, list[KillEvent]] = defaultdict(list)
        for kill in round_all_kills:
            if kill.is_suicide:
                continue
            if rules.ignore_teamkills and kill.is_teamkill:
                continue
            if target_steamids is not None and kill.attacker_steamid not in target_steamids:
                continue
            by_attacker[kill.attacker_steamid].append(kill)

        for steamid, player_kills in by_attacker.items():
            round_kill_count = len(player_kills)
            clutch_vs = clutch_wins.get(steamid, 0)
            qualifies_kills = round_kill_count >= rules.min_kills_per_round
            qualifies_clutch = rules.include_clutches and clutch_vs >= rules.min_clutch_vs
            qualifies_fast_2k = (
                rules.include_fast_2k
                and round_kill_count >= 2
                and _has_fast_multikill(player_kills, tickrate, rules.fast_2k_window_sec)
            )

            if not (qualifies_kills or qualifies_clutch or qualifies_fast_2k):
                continue

            raw_clusters = _cluster_kills(player_kills, tickrate, rules.max_kill_gap_sec)

            # Convert clusters into padded tick ranges and merge any overlapping windows
            round_floor = (
                max(0, rnd.freeze_end_tick - round(1.0 * tickrate))
                if rnd is not None
                else 0
            )
            round_ceil = (
                rnd.official_end_tick
                if (rnd is not None and rnd.official_end_tick is not None)
                else (
                    rnd.end_tick + round(4.0 * tickrate)
                    if rnd is not None
                    else (match.total_ticks or player_kills[-1].tick + post_roll_ticks)
                )
            )
            if match.total_ticks > 0:
                round_ceil = min(round_ceil, match.total_ticks)

            # Final-round guard: stop slightly before the demo's final tick so CS2 doesn't
            # disconnect to the main menu while recording the tail of the last highlight.
            tail_margin_ticks = round(0.5 * tickrate)
            demo_safe_ceil = (
                match.total_ticks - tail_margin_ticks
                if match.total_ticks > tail_margin_ticks
                else match.total_ticks
            )

            merged_segments: list[tuple[int, int, list[KillEvent]]] = []
            for cluster in raw_clusters:
                start_t = max(round_floor, cluster[0].tick - pre_roll_ticks)
                end_t = min(round_ceil, cluster[-1].tick + post_roll_ticks)
                end_t = max(end_t, cluster[-1].tick + round(0.5 * tickrate))
                if match.total_ticks > 0:
                    max_allowed = (
                        demo_safe_ceil if demo_safe_ceil > cluster[-1].tick else match.total_ticks
                    )
                    end_t = min(end_t, max_allowed)
                    end_t = max(end_t, min(cluster[-1].tick + 1, match.total_ticks))

                if (
                    merged_segments
                    and start_t <= merged_segments[-1][1] + merge_overlap_ticks
                ):
                    prev_start, prev_end, prev_kills = merged_segments[-1]
                    merged_segments[-1] = (
                        prev_start,
                        max(prev_end, end_t),
                        prev_kills + cluster,
                    )
                else:
                    merged_segments.append((start_t, end_t, list(cluster)))

            player_name = player_kills[0].attacker_name or steamid
            total_segs = len(merged_segments)
            kill_tag = "ace" if round_kill_count >= 5 else f"{round_kill_count}k"

            for seg_idx, (start_t, end_t, seg_kills) in enumerate(merged_segments, start=1):
                duration_sec = round((end_t - start_t) / tickrate, 2)
                markers = [
                    KillMarker(
                        tick=k.tick,
                        offset_sec=round((k.tick - start_t) / tickrate, 3),
                        victim_name=k.victim_name,
                        weapon=k.weapon,
                        headshot=k.headshot,
                        tags=k.style_tags(),
                    )
                    for k in seg_kills
                ]
                tags, title = _build_tags_and_title(
                    round_num=round_num,
                    player_name=player_name,
                    round_kill_count=round_kill_count,
                    cluster_kills=seg_kills,
                    clutch_vs=clutch_vs,
                    segment_index=seg_idx,
                    total_segments=total_segs,
                )
                score = _score_clip(
                    round_kill_count=round_kill_count,
                    cluster_kills=seg_kills,
                    clutch_vs=clutch_vs,
                    tickrate=tickrate,
                )
                seg_suffix = f"_p{seg_idx}" if total_segs > 1 else ""
                clip_id = f"r{round_num:02d}_{_slugify(player_name)}_{kill_tag}{seg_suffix}"

                clips.append(
                    HighlightClip(
                        clip_id=clip_id,
                        round_num=round_num,
                        segment_index=seg_idx,
                        total_segments_in_round=total_segs,
                        player_steamid=steamid,
                        player_name=player_name,
                        player_slot=player_slot_map.get(steamid),
                        start_tick=start_t,
                        end_tick=end_t,
                        duration_sec=duration_sec,
                        round_kill_count=round_kill_count,
                        clip_kill_count=len(seg_kills),
                        headshot_count=sum(1 for k in seg_kills if k.headshot),
                        clutch_vs=clutch_vs,
                        score=score,
                        tags=tags,
                        title=title,
                        kill_markers=markers,
                    )
                )

    if rules.sort_by == "score":
        clips.sort(key=lambda c: (-c.score, c.round_num, c.start_tick))
    else:
        clips.sort(key=lambda c: (c.round_num, c.start_tick))

    if rules.max_clips is not None:
        clips = clips[: rules.max_clips]

    return TimelinePlan(
        game="cs2",
        demo_path=match.demo_path,
        map_name=match.map_name,
        tickrate=tickrate,
        target_players=players_filter or [],
        clips=clips,
    )
