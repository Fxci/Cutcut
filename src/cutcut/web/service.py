"""Session caching, full kill/death timeline extraction, and manual clip editing."""

from __future__ import annotations

import bz2
import shutil
import uuid
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from cutcut.config import CutcutConfig, HighlightRulesConfig
from cutcut.demo.detector import detect_highlights
from cutcut.demo.parser import parse_demo
from cutcut.models import (
    HighlightClip,
    KillEvent,
    KillMarker,
    MatchData,
    RoundInfo,
    TimelinePlan,
)
from cutcut.web.schemas import (
    DemoFileItem,
    PlayerSummary,
    PlayerTimelineResponse,
    RoundTimeline,
    TimelineEvent,
)


def _ensure_decompressed_demo(path: Path) -> Path:
    """Transparently decompress `.dem.bz2` archives next to the archive if needed."""
    if path.suffix.lower() != ".bz2":
        return path
    target = path.with_suffix("")  # foo.dem.bz2 -> foo.dem
    if target.exists() and target.stat().st_size > 0:
        return target
    with bz2.open(path, "rb") as src, target.open("wb") as dst:
        shutil.copyfileobj(src, dst, length=1024 * 1024)
    return target


class MatchTimelineService:
    """Caches parsed CS2 matches and handles timeline construction + manual clip edits."""

    def __init__(
        self,
        config: CutcutConfig,
        *,
        parser_fn: Callable[[str | Path], MatchData] = parse_demo,
        max_cached_matches: int = 4,
    ) -> None:
        self.config = config
        self._parser_fn = parser_fn
        self._max_cached = max_cached_matches
        self._cache: OrderedDict[str, MatchData] = OrderedDict()

    def list_local_demos(self, extra_dirs: list[Path] | None = None) -> list[DemoFileItem]:
        """Discover `.dem` and `.dem.bz2` files in common workspace/CS2 directories."""
        search_dirs: list[Path] = [Path("demo"), Path(".")]
        csgo_dir = Path(self.config.cs2.csgo_dir)
        if csgo_dir.exists():
            search_dirs.append(csgo_dir)
            replays = csgo_dir / "replays"
            if replays.exists():
                search_dirs.append(replays)
        if extra_dirs:
            search_dirs.extend(extra_dirs)

        seen: set[str] = set()
        items: list[DemoFileItem] = []

        for directory in search_dirs:
            if not directory.exists() or not directory.is_dir():
                continue
            for pattern in ("*.dem", "*.dem.bz2"):
                for file_path in sorted(directory.glob(pattern)):
                    if file_path.name == "_cutcut_active.dem":
                        continue
                    resolved = str(file_path.resolve())
                    if resolved in seen:
                        continue
                    seen.add(resolved)
                    size_mb = round(file_path.stat().st_size / (1024 * 1024), 1)
                    items.append(
                        DemoFileItem(
                            name=file_path.name,
                            path=resolved,
                            size_mb=size_mb,
                            compressed=file_path.suffix.lower() == ".bz2",
                        )
                    )

        items.sort(key=lambda item: (item.compressed, item.name.lower()))
        return items

    def get_match(self, demo_path: str | Path) -> MatchData:
        raw_path = Path(demo_path)
        if not raw_path.exists():
            raise FileNotFoundError(f"Demo file not found: {raw_path}")

        effective_path = _ensure_decompressed_demo(raw_path)
        cache_key = str(effective_path.resolve())
        if cache_key in self._cache:
            self._cache.move_to_end(cache_key)
            return self._cache[cache_key]

        match = self._parser_fn(effective_path)
        self._cache[cache_key] = match
        while len(self._cache) > self._max_cached:
            self._cache.popitem(last=False)
        return match

    def default_timeline_path(self, demo_path: str | Path) -> Path:
        stem = Path(demo_path).stem
        if stem.endswith(".dem"):
            stem = stem[:-4]
        return Path(self.config.workspace_dir) / stem / "timeline.json"

    def _summarize_players(
        self,
        match: MatchData,
        rules: HighlightRulesConfig,
    ) -> list[PlayerSummary]:
        all_plan = detect_highlights(match, rules=rules)
        auto_counts: dict[str, int] = {}
        for clip in all_plan.clips:
            auto_counts[clip.player_steamid] = auto_counts.get(clip.player_steamid, 0) + 1

        warmup_rounds = (
            {r.round_num for r in match.rounds if r.is_warmup} if rules.skip_warmup else set()
        )

        kills_by_sid: dict[str, int] = {}
        hs_by_sid: dict[str, int] = {}
        deaths_by_sid: dict[str, int] = {}
        names: dict[str, str] = {p.steamid: p.name for p in match.players}
        teams: dict[str, int | None] = {p.steamid: p.team_number for p in match.players}

        for k in match.kills:
            if k.round_num in warmup_rounds:
                continue
            names.setdefault(k.attacker_steamid, k.attacker_name)
            names.setdefault(k.victim_steamid, k.victim_name)
            if k.attacker_team in (2, 3):
                teams.setdefault(k.attacker_steamid, k.attacker_team)
            if k.victim_team in (2, 3):
                teams.setdefault(k.victim_steamid, k.victim_team)

            if not k.is_suicide and not (rules.ignore_teamkills and k.is_teamkill):
                kills_by_sid[k.attacker_steamid] = kills_by_sid.get(k.attacker_steamid, 0) + 1
                if k.headshot:
                    hs_by_sid[k.attacker_steamid] = hs_by_sid.get(k.attacker_steamid, 0) + 1
            if k.victim_steamid and k.victim_steamid != "0":
                deaths_by_sid[k.victim_steamid] = deaths_by_sid.get(k.victim_steamid, 0) + 1

        summaries = [
            PlayerSummary(
                steamid=sid,
                name=name,
                team_number=teams.get(sid),
                kills=kills_by_sid.get(sid, 0),
                deaths=deaths_by_sid.get(sid, 0),
                headshots=hs_by_sid.get(sid, 0),
                auto_clip_count=auto_counts.get(sid, 0),
            )
            for sid, name in names.items()
            if sid and sid != "0"
        ]
        summaries.sort(key=lambda p: (-p.kills, -p.auto_clip_count, p.name.lower()))
        return summaries

    def _pick_player(
        self,
        players: list[PlayerSummary],
        query: str | None,
    ) -> PlayerSummary | None:
        if not players:
            return None
        if not query:
            return players[0]
        q_clean = query.strip()
        q_lower = q_clean.lower()
        for p in players:
            if p.steamid == q_clean or p.name.lower() == q_lower:
                return p
        for p in players:
            if q_lower in p.name.lower():
                return p
        return players[0]

    def _build_rounds_for_player(
        self,
        match: MatchData,
        player_steamid: str | None,
        rules: HighlightRulesConfig,
    ) -> list[RoundTimeline]:
        tickrate = match.tickrate if match.tickrate > 0 else 64.0
        kills_by_round: dict[int, list[TimelineEvent]] = {}
        deaths_by_round: dict[int, list[TimelineEvent]] = {}

        rounds_by_num = {r.round_num: r for r in match.rounds}

        if player_steamid:
            for idx, k in enumerate(sorted(match.kills, key=lambda item: item.tick)):
                rnd = rounds_by_num.get(k.round_num)
                if rnd is not None and rules.skip_warmup and rnd.is_warmup:
                    continue
                freeze_tick = rnd.freeze_end_tick if rnd is not None else 0
                match_sec = round(k.tick / tickrate, 3)
                round_offset_sec = round((k.tick - freeze_tick) / tickrate, 3)

                if k.attacker_steamid == player_steamid and not k.is_suicide:
                    if rules.ignore_teamkills and k.is_teamkill:
                        continue
                    kills_by_round.setdefault(k.round_num, []).append(
                        TimelineEvent(
                            event_id=f"k_{k.round_num}_{k.tick}_{idx}",
                            kind="kill",
                            tick=k.tick,
                            round_num=k.round_num,
                            match_sec=match_sec,
                            round_offset_sec=round_offset_sec,
                            weapon=k.weapon,
                            headshot=k.headshot,
                            tags=k.style_tags(),
                            other_player=k.victim_name,
                            is_teamkill=k.is_teamkill,
                            is_suicide=k.is_suicide,
                        )
                    )

                if k.victim_steamid == player_steamid:
                    other_name = "Self" if k.is_suicide else k.attacker_name
                    deaths_by_round.setdefault(k.round_num, []).append(
                        TimelineEvent(
                            event_id=f"d_{k.round_num}_{k.tick}_{idx}",
                            kind="death",
                            tick=k.tick,
                            round_num=k.round_num,
                            match_sec=match_sec,
                            round_offset_sec=round_offset_sec,
                            weapon=k.weapon,
                            headshot=k.headshot,
                            tags=k.style_tags(),
                            other_player=other_name,
                            is_teamkill=k.is_teamkill,
                            is_suicide=k.is_suicide,
                        )
                    )

        timeline_rounds: list[RoundTimeline] = []
        for rnd in sorted(match.rounds, key=lambda r: r.round_num):
            if rules.skip_warmup and rnd.is_warmup:
                continue
            eff_end = rnd.official_end_tick or rnd.end_tick
            eff_end = max(eff_end, rnd.freeze_end_tick + round(tickrate))
            timeline_rounds.append(
                RoundTimeline(
                    round_num=rnd.round_num,
                    start_tick=rnd.start_tick,
                    freeze_end_tick=rnd.freeze_end_tick,
                    end_tick=eff_end,
                    official_end_tick=rnd.official_end_tick,
                    start_sec=round(rnd.start_tick / tickrate, 2),
                    freeze_end_sec=round(rnd.freeze_end_tick / tickrate, 2),
                    end_sec=round(eff_end / tickrate, 2),
                    duration_sec=round((eff_end - rnd.start_tick) / tickrate, 2),
                    winner_team=rnd.winner_team,
                    bomb_planted_tick=rnd.bomb_planted_tick,
                    bomb_defused_tick=rnd.bomb_defused_tick,
                    kills=kills_by_round.get(rnd.round_num, []),
                    deaths=deaths_by_round.get(rnd.round_num, []),
                )
            )
        return timeline_rounds

    def build_player_timeline(
        self,
        demo_path: str | Path,
        *,
        player_query: str | None = None,
        rules: HighlightRulesConfig | None = None,
        use_saved_timeline: bool = False,
    ) -> PlayerTimelineResponse:
        match = self.get_match(demo_path)
        active_rules = rules or self.config.highlight
        tickrate = match.tickrate if match.tickrate > 0 else 64.0

        players = self._summarize_players(match, active_rules)
        selected = self._pick_player(players, player_query)
        selected_sid = selected.steamid if selected is not None else None

        timeline_path = self.default_timeline_path(match.demo_path)
        clips: list[HighlightClip] = []

        if use_saved_timeline and timeline_path.exists() and selected_sid is not None:
            try:
                saved_plan = TimelinePlan.load_json(timeline_path)
                matching_saved = [c for c in saved_plan.clips if c.player_steamid == selected_sid]
                if matching_saved:
                    clips = [self.recalculate_clip(match, c) for c in matching_saved]
            except Exception:
                clips = []

        if not clips and selected_sid is not None:
            plan = detect_highlights(match, rules=active_rules, players_filter=[selected_sid])
            clips = plan.clips

        rounds = self._build_rounds_for_player(match, selected_sid, active_rules)
        total_ticks = max(
            match.total_ticks,
            max((r.end_tick for r in rounds), default=0),
        )

        return PlayerTimelineResponse(
            demo_path=match.demo_path,
            map_name=match.map_name,
            tickrate=tickrate,
            total_ticks=total_ticks,
            total_duration_sec=round(total_ticks / tickrate, 2),
            timeline_path=str(timeline_path.resolve()),
            players=players,
            selected_player=selected,
            rules=active_rules,
            rounds=rounds,
            clips=clips,
        )

    def _find_round_for_tick(self, match: MatchData, tick: int) -> RoundInfo | None:
        ordered = sorted(match.rounds, key=lambda r: r.start_tick)
        for idx, rnd in enumerate(ordered):
            next_start = ordered[idx + 1].start_tick if idx + 1 < len(ordered) else 10**12
            if rnd.start_tick <= tick < next_start:
                return rnd
        return ordered[-1] if ordered else None

    def _round_bounds(self, match: MatchData, rnd: RoundInfo | None) -> tuple[int, int]:
        tickrate = match.tickrate if match.tickrate > 0 else 64.0
        if rnd is None:
            return 0, max(match.total_ticks, round(tickrate * 3600))
        floor_tick = max(0, rnd.freeze_end_tick - round(1.0 * tickrate))
        ceil_tick = rnd.official_end_tick or (rnd.end_tick + round(4.0 * tickrate))
        if match.total_ticks > 0:
            ceil_tick = min(ceil_tick, match.total_ticks)
        return floor_tick, max(ceil_tick, floor_tick + round(tickrate))

    def _player_valid_kills_in_range(
        self,
        match: MatchData,
        player_steamid: str,
        start_tick: int,
        end_tick: int,
    ) -> list[KillEvent]:
        return sorted(
            [
                k
                for k in match.kills
                if k.attacker_steamid == player_steamid
                and start_tick <= k.tick <= end_tick
                and not k.is_suicide
                and not (self.config.highlight.ignore_teamkills and k.is_teamkill)
            ],
            key=lambda item: item.tick,
        )

    def recalculate_clip(self, match: MatchData, clip: HighlightClip) -> HighlightClip:
        """Normalize tick bounds and recompute exact kill_markers after any UI edit."""
        tickrate = match.tickrate if match.tickrate > 0 else 64.0
        min_ticks = max(1, round(0.5 * tickrate))

        start_tick = max(0, clip.start_tick)
        end_tick = max(start_tick + min_ticks, clip.end_tick)
        if match.total_ticks > 0:
            end_tick = min(end_tick, match.total_ticks)
            start_tick = min(start_tick, max(0, end_tick - min_ticks))

        in_range_kills = self._player_valid_kills_in_range(
            match,
            clip.player_steamid,
            start_tick,
            end_tick,
        )
        markers = [
            KillMarker(
                tick=k.tick,
                offset_sec=round((k.tick - start_tick) / tickrate, 3),
                victim_name=k.victim_name,
                weapon=k.weapon,
                headshot=k.headshot,
                tags=k.style_tags(),
            )
            for k in in_range_kills
        ]

        updated = clip.model_copy(deep=True)
        updated.start_tick = start_tick
        updated.end_tick = end_tick
        updated.duration_sec = round((end_tick - start_tick) / tickrate, 2)
        updated.kill_markers = markers
        updated.clip_kill_count = len(markers)
        updated.headshot_count = sum(1 for m in markers if m.headshot)

        if updated.source == "manual":
            kill_label = (
                "ACE"
                if updated.clip_kill_count >= 5
                else (f"{updated.clip_kill_count}K" if updated.clip_kill_count > 0 else "CLIP")
            )
            tags = [kill_label, "MANUAL"]
            if updated.headshot_count > 0:
                tags.append(f"{updated.headshot_count}HS")
            for special in ("NOSCOPE", "SMOKE", "BLIND", "WALLBANG", "AIR"):
                if any(special in m.tags for m in markers):
                    tags.append(special)
            updated.tags = tags
            updated.title = (
                f"R{updated.round_num:02d} | {updated.player_name} | {kill_label} (手动)"
            )
            if updated.round_kill_count < updated.clip_kill_count:
                updated.round_kill_count = updated.clip_kill_count

        return updated

    def create_clip_from_tick(
        self,
        match: MatchData,
        player_steamid: str,
        anchor_tick: int,
        *,
        pre_roll_sec: float = 3.5,
        post_roll_sec: float = 2.5,
    ) -> HighlightClip:
        """Create a manual HighlightClip centered around a clicked kill or timeline point."""
        tickrate = match.tickrate if match.tickrate > 0 else 64.0
        rnd = self._find_round_for_tick(match, anchor_tick)
        round_num = rnd.round_num if rnd is not None else 1
        floor_tick, ceil_tick = self._round_bounds(match, rnd)

        start_tick = max(floor_tick, anchor_tick - round(pre_roll_sec * tickrate))
        end_tick = min(ceil_tick, anchor_tick + round(post_roll_sec * tickrate))

        # Smartly avoid trailing into spectator POV if the player died shortly after the kill
        player_deaths = sorted(
            k.tick
            for k in match.kills
            if k.round_num == round_num
            and k.victim_steamid == player_steamid
            and k.tick >= anchor_tick
        )
        if player_deaths:
            death_cap = player_deaths[0] + round(1.2 * tickrate)
            end_tick = min(end_tick, max(anchor_tick + round(0.8 * tickrate), death_cap))

        player_name = player_steamid
        player_slot: int | None = None
        for idx, p in enumerate(match.players, start=1):
            if p.steamid == player_steamid:
                player_name = p.name
                player_slot = p.user_id if p.user_id is not None else idx
                break

        round_kills = self._player_valid_kills_in_range(
            match, player_steamid, floor_tick, ceil_tick
        )
        clip = HighlightClip(
            clip_id=f"r{round_num:02d}_manual_{uuid.uuid4().hex[:6]}",
            round_num=round_num,
            player_steamid=player_steamid,
            player_name=player_name,
            player_slot=player_slot,
            start_tick=start_tick,
            end_tick=end_tick,
            duration_sec=round((end_tick - start_tick) / tickrate, 2),
            round_kill_count=len(round_kills),
            clip_kill_count=0,
            score=round(len(round_kills) * 10.0, 1),
            source="manual",
            selected=True,
        )
        return self.recalculate_clip(match, clip)

    def merge_clips(
        self,
        match: MatchData,
        clip_a: HighlightClip,
        clip_b: HighlightClip,
    ) -> HighlightClip:
        """Merge two clips of the same player into one continuous segment."""
        if clip_a.player_steamid != clip_b.player_steamid:
            raise ValueError("Only clips belonging to the same player can be merged.")
        first, second = sorted([clip_a, clip_b], key=lambda c: c.start_tick)
        merged = HighlightClip(
            clip_id=f"r{first.round_num:02d}_merged_{uuid.uuid4().hex[:6]}",
            round_num=first.round_num,
            player_steamid=first.player_steamid,
            player_name=first.player_name,
            player_slot=first.player_slot or second.player_slot,
            start_tick=first.start_tick,
            end_tick=max(first.end_tick, second.end_tick),
            duration_sec=0.0,
            round_kill_count=max(first.round_kill_count, second.round_kill_count),
            clip_kill_count=0,
            clutch_vs=max(first.clutch_vs, second.clutch_vs),
            score=max(first.score, second.score),
            source="manual",
            selected=first.selected or second.selected,
        )
        return self.recalculate_clip(match, merged)

    def split_clip(
        self,
        match: MatchData,
        clip: HighlightClip,
        split_tick: int,
    ) -> tuple[HighlightClip, HighlightClip]:
        """Split a single clip into two segments at `split_tick`."""
        tickrate = match.tickrate if match.tickrate > 0 else 64.0
        min_ticks = round(0.5 * tickrate)
        if not (clip.start_tick + min_ticks <= split_tick <= clip.end_tick - min_ticks):
            raise ValueError("Split position must leave at least 0.5 seconds on both sides.")

        left = clip.model_copy(
            update={
                "clip_id": f"{clip.clip_id}_a_{uuid.uuid4().hex[:4]}",
                "end_tick": split_tick,
                "source": "manual",
            }
        )
        right = clip.model_copy(
            update={
                "clip_id": f"{clip.clip_id}_b_{uuid.uuid4().hex[:4]}",
                "start_tick": split_tick,
                "source": "manual",
            }
        )
        return self.recalculate_clip(match, left), self.recalculate_clip(match, right)

    def save_timeline(
        self,
        match: MatchData,
        player_steamid: str,
        clips: list[HighlightClip],
        output_path: str | Path | None = None,
    ) -> tuple[Path, TimelinePlan]:
        """Recalculate markers and persist a canonical TimelinePlan JSON."""
        normalized = [self.recalculate_clip(match, c) for c in clips]
        normalized.sort(key=lambda c: (c.round_num, c.start_tick))

        player_name = next(
            (p.name for p in match.players if p.steamid == player_steamid),
            player_steamid,
        )
        plan = TimelinePlan(
            game="cs2",
            demo_path=match.demo_path,
            map_name=match.map_name,
            tickrate=match.tickrate if match.tickrate > 0 else 64.0,
            target_players=[player_name] if player_name else [],
            clips=normalized,
        )
        target = (
            Path(output_path)
            if output_path is not None
            else self.default_timeline_path(match.demo_path)
        )
        saved = plan.save_json(target)
        return saved, plan
