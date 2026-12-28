"""Session caching, full kill/death timeline extraction, and manual clip editing."""

from __future__ import annotations

import bz2
import contextlib
import os
import re
import shutil
import socket
import subprocess
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from urllib.parse import quote

from cutcut.composer.ffmpeg import inspect_ffmpeg
from cutcut.config import CutcutConfig, HighlightRulesConfig
from cutcut.demo.detector import detect_highlights
from cutcut.demo.parser import parse_demo
from cutcut.director.audio import (
    CONTACT_SHEET_CLIPS_PER_SHEET,
    CONTACT_SHEET_LABEL_HEIGHT,
    CONTACT_SHEET_PAD,
    CONTACT_SHEET_THUMB_HEIGHT,
    CONTACT_SHEET_THUMB_WIDTH,
)
from cutcut.director.bridge import probe_director_runtimes
from cutcut.director.local_llm import probe_local_llm
from cutcut.director.models import DirectorPlan
from cutcut.director.producer import compute_clip_beat_alignments
from cutcut.director.styles import list_styles
from cutcut.models import (
    HighlightClip,
    KillEvent,
    KillMarker,
    MatchData,
    RoundInfo,
    TimelinePlan,
    merge_timeline_plans,
)
from cutcut.recorder import inspect_native_capture
from cutcut.recorder.obs import OBSRecorderClient
from cutcut.web.schemas import (
    BgmFileItem,
    DemoFileItem,
    DoctorCheckItem,
    DoctorReportResponse,
    PlayerSummary,
    PlayerTimelineResponse,
    RoundTimeline,
    SavedDirectorPlanItem,
    StudioBeatAlignmentItem,
    StudioWorkspaceResponse,
    TimelineEvent,
    WorkspaceProjectItem,
)

_DECOMPRESS_LOCKS_GUARD = threading.Lock()
_DECOMPRESS_LOCKS: dict[Path, threading.Lock] = {}


def require_within_roots(
    path: Path | str,
    roots: tuple[Path, ...],
    *,
    label: str = "路径",
) -> Path:
    """Resolve `path` and verify it lies inside at least one allowed root directory."""
    if not str(path).strip():
        raise ValueError(f"{label}不能为空。")
    resolved = Path(path).resolve()
    for root in roots:
        if resolved.is_relative_to(root.resolve()):
            return resolved
    allowed = ", ".join(str(r.resolve()) for r in roots)
    raise ValueError(f"{label}越界，仅允许访问配置的工作/输出目录 ({allowed}): {path}")


def _decompress_lock(target: Path) -> threading.Lock:
    key = target.resolve()
    with _DECOMPRESS_LOCKS_GUARD:
        lock = _DECOMPRESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DECOMPRESS_LOCKS[key] = lock
        return lock


def _ensure_decompressed_demo(path: Path) -> Path:
    """Transparently decompress `.dem.bz2` archives next to the archive if needed."""
    if path.suffix.lower() != ".bz2":
        return path
    target = path.with_suffix("")  # foo.dem.bz2 -> foo.dem
    with _decompress_lock(target):
        if target.exists() and target.stat().st_size > 0:
            return target
        tmp = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with bz2.open(path, "rb") as src, tmp.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            if tmp.stat().st_size == 0:
                raise OSError(f"Decompressed demo archive is empty: {path}")
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise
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
        self._cache_lock = threading.RLock()
        self._match_locks_guard = threading.Lock()
        self._match_locks: dict[str, threading.Lock] = {}
        self._thumb_locks_guard = threading.Lock()
        self._thumb_locks: dict[tuple[str, str], threading.Lock] = {}
        self._thumb_ffmpeg_sem = threading.Semaphore(3)

    def _get_match_lock(self, cache_key: str) -> threading.Lock:
        with self._match_locks_guard:
            lock = self._match_locks.get(cache_key)
            if lock is None:
                lock = threading.Lock()
                self._match_locks[cache_key] = lock
            return lock

    def _get_thumb_lock(self, key: tuple[str, str]) -> threading.Lock:
        with self._thumb_locks_guard:
            lock = self._thumb_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._thumb_locks[key] = lock
            return lock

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
        with self._cache_lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                return cached

        with self._get_match_lock(cache_key):
            with self._cache_lock:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    self._cache.move_to_end(cache_key)
                    return cached

            match = self._parser_fn(effective_path)
            with self._cache_lock:
                self._cache[cache_key] = match
                self._cache.move_to_end(cache_key)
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
            favorite=first.favorite or second.favorite,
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
        raw_target = (
            Path(output_path)
            if output_path is not None
            else self.default_timeline_path(match.demo_path)
        )
        target = require_within_roots(
            raw_target,
            (Path(self.config.workspace_dir), Path(self.config.output_dir)),
            label="output_path",
        )
        saved = plan.save_json(target)
        return saved, plan

    def _find_director_plan_for_project(
        self,
        project_name: str,
        project_dir: Path,
    ) -> Path | None:
        new_plan = self.config.director_plan_path(project_name)
        if new_plan.exists():
            return new_plan.resolve()
        legacy_plan = project_dir / "director_plan.json"
        if legacy_plan.exists():
            return legacy_plan.resolve()
        return None

    def list_workspace_projects(self) -> list[WorkspaceProjectItem]:
        """Discover match/compilation projects in `work/` and legacy `output/` subdirs."""
        roots: list[Path] = []
        for raw_root in (self.config.workspace_dir, self.config.output_dir):
            p = Path(raw_root).resolve()
            if p.exists() and p.is_dir() and p not in roots:
                roots.append(p)

        seen_names: set[str] = set()
        items: list[WorkspaceProjectItem] = []
        for root in roots:
            for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir() or child.name in seen_names:
                    continue
                tl_file = child / "timeline.json"
                if not tl_file.exists():
                    continue
                try:
                    tl = TimelinePlan.load_json(tl_file)
                except Exception:
                    continue
                seen_names.add(child.name)
                plan_file = self._find_director_plan_for_project(child.name, child)
                kind = (
                    "compilation"
                    if child.name.startswith("compilation_") or len(tl.source_demos) > 1
                    else "match"
                )
                recorded = sum(
                    1 for c in tl.clips if c.recorded_path and Path(c.recorded_path).exists()
                )
                items.append(
                    WorkspaceProjectItem(
                        name=child.name,
                        kind=kind,  # type: ignore[arg-type]
                        map_name=tl.map_name,
                        player_name=tl.target_players[0] if tl.target_players else "",
                        timeline_path=str(tl_file.resolve()),
                        director_plan_path=str(plan_file) if plan_file is not None else None,
                        clip_count=len(tl.clips),
                        selected_count=len(tl.selected_clips),
                        recorded_count=recorded,
                    )
                )
        items.sort(key=lambda i: (0 if i.kind == "compilation" else 1, i.name.lower()))
        return items

    def list_saved_plans(self) -> list[SavedDirectorPlanItem]:
        """Discover saved DirectorPlan files in `output/` and `output/<subdir>/`."""
        out_root = Path(self.config.output_dir).resolve()
        if not out_root.exists() or not out_root.is_dir():
            return []

        candidates: list[tuple[str | None, Path]] = []
        for child in sorted(out_root.iterdir(), key=lambda p: p.name.lower()):
            if child.is_file() and child.name.endswith("director_plan.json"):
                candidates.append((None, child))
            elif child.is_dir():
                sub_names = [
                    "director_plan.json",
                    *sorted(p.name for p in child.glob("*_director_plan.json")),
                ]
                for fname in sub_names:
                    fp = child / fname
                    if fp.is_file():
                        candidates.append((child.name, fp))
                        break

        items: list[SavedDirectorPlanItem] = []
        for subdir, fp in candidates:
            try:
                plan = DirectorPlan.load_json(fp)
            except Exception:
                continue
            bgm_name = Path(plan.bgm_path).name if plan.bgm_path else "无BGM"
            base_label = f"output/{subdir}" if subdir else f"output/{fp.stem}"
            items.append(
                SavedDirectorPlanItem(
                    label=f"{base_label} · {bgm_name}",
                    output_subdir=subdir,
                    director_plan_path=str(fp.resolve()),
                    timeline_path=plan.timeline_path,
                    style_name=plan.style_name,
                    bgm_name=bgm_name,
                    kept_count=len(plan.active_clips),
                )
            )
        return items

    def list_bgm_files(self) -> list[BgmFileItem]:
        """Discover local BGM audio files inside `bgm/`."""
        bgm_dir = Path("bgm")
        if not bgm_dir.exists() or not bgm_dir.is_dir():
            return []
        exts = {".mp3", ".wav", ".flac", ".m4a", ".ogg"}
        files: list[BgmFileItem] = []
        for fp in sorted(bgm_dir.iterdir(), key=lambda p: p.name.lower()):
            if fp.is_file() and fp.suffix.lower() in exts:
                files.append(
                    BgmFileItem(
                        name=fp.name,
                        path=str(fp.resolve()),
                        size_mb=round(fp.stat().st_size / (1024 * 1024), 1),
                    )
                )
        return files

    def load_studio_workspace(
        self,
        *,
        timeline_paths: list[str] | None = None,
        director_plan_path: str | None = None,
    ) -> StudioWorkspaceResponse:
        """Load 1..N match timelines or an existing `director_plan.json` into Studio state."""
        plan: DirectorPlan | None = None
        plan_file: Path | None = None

        source_timeline_paths: list[str] = []
        if director_plan_path:
            plan_file = Path(director_plan_path).resolve()
            if not plan_file.exists():
                raise FileNotFoundError(f"未找到导演方案: {plan_file}")
            plan = DirectorPlan.load_json(plan_file)
            project_stem = Path(plan.demo_path).stem
            candidates = [
                Path(plan.timeline_path) if plan.timeline_path else None,
                self.config.project_work_dir(project_stem) / "timeline.json",
                plan_file.parent / "timeline.json",
            ]
            timeline_file = next((p.resolve() for p in candidates if p and p.exists()), None)
            if timeline_file is None:
                ref = plan.timeline_path or plan_file.parent
                raise FileNotFoundError(f"未找到关联的 timeline.json（参考路径: {ref}）")
            timeline = TimelinePlan.load_json(timeline_file)
            project_dir = timeline_file.parent
            source_timeline_paths = [str(timeline_file)]
            resolved_sources: list[Path] = [timeline_file]
        else:
            inputs = timeline_paths or []
            if not inputs:
                raise ValueError("请至少选择 1 个对局 timeline.json 或目录。")
            timeline, resolved_sources = merge_timeline_plans(inputs)
            source_timeline_paths = [str(p.resolve()) for p in resolved_sources]
            if len(resolved_sources) > 1:
                # Merge in memory for Step 1/2 preview & recording without creating
                # work/compilation_* on disk before an actual multi-match direct/render.
                project_dir = self.config.project_work_dir(timeline.demo_path).resolve()
                timeline_file = project_dir / "timeline.json"
            else:
                timeline_file = resolved_sources[0]
                project_dir = timeline_file.parent
            if project_dir.exists():
                candidate_plan = self._find_director_plan_for_project(
                    project_dir.name, project_dir
                )
                if candidate_plan is not None:
                    with contextlib.suppress(Exception):
                        plan = DirectorPlan.load_json(candidate_plan)
                        plan_file = candidate_plan

        fps = self.config.render.fps or 60
        alignments = (
            [
                StudioBeatAlignmentItem(**asdict(a))
                for a in compute_clip_beat_alignments(plan, fps=fps)
            ]
            if plan is not None
            else []
        )

        def _rel_project_name(pdir: Path) -> str:
            for root_raw in (self.config.workspace_dir, self.config.output_dir):
                root_path = Path(root_raw).resolve()
                try:
                    return pdir.resolve().relative_to(root_path).as_posix()
                except ValueError:
                    continue
            return pdir.name

        # Use compilation thumbs if materialized on disk; else resolve from each source match dir
        if len(resolved_sources) > 1 and not timeline_file.exists():
            src_rels = [_rel_project_name(p.parent) for p in resolved_sources]
            thumb_urls = {}
            for c in timeline.clips:
                m_idx = c.source_match_index
                if 1 <= m_idx <= len(src_rels):
                    orig_cid = re.sub(rf"^m{m_idx:02d}_", "", c.clip_id)
                    thumb_urls[c.clip_id] = (
                        f"/api/studio/thumb?project={quote(src_rels[m_idx - 1])}"
                        f"&clip_id={quote(orig_cid)}"
                    )
        else:
            rel_dir = _rel_project_name(project_dir)
            thumb_urls = {
                c.clip_id: (
                    f"/api/studio/thumb?project={quote(rel_dir)}&clip_id={quote(c.clip_id)}"
                )
                for c in timeline.clips
            }

        output_subdir: str | None = None
        if plan_file is not None:
            out_root = Path(self.config.output_dir).resolve()
            plan_parent = plan_file.resolve().parent
            if plan_parent != out_root and plan_parent.parent == out_root:
                output_subdir = plan_parent.name

        return StudioWorkspaceResponse(
            project_dir=str(project_dir.resolve()),
            timeline_path=str(timeline_file.resolve()),
            source_timeline_paths=source_timeline_paths,
            director_plan_path=str(plan_file.resolve()) if plan_file is not None else None,
            output_subdir=output_subdir,
            timeline=timeline,
            plan=plan,
            alignments=alignments,
            thumb_urls=thumb_urls,
            styles=list_styles(self.config.director.styles_dir),
        )

    def resolve_clip_thumbnail(self, project_rel: str, clip_id: str) -> Path | None:
        """Resolve or lazily generate a JPEG thumbnail inside `work/` or legacy `output/`."""
        project_dir: Path | None = None
        for root_raw in (self.config.workspace_dir, self.config.output_dir):
            root_path = Path(root_raw).resolve()
            candidate = (root_path / project_rel).resolve()
            if not candidate.is_relative_to(root_path):
                continue
            if (candidate / "timeline.json").exists():
                project_dir = candidate
                break

        if project_dir is None:
            return None

        tl_file = project_dir / "timeline.json"

        cache_dir = project_dir / ".thumb_cache"
        safe_id = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in clip_id)
        cached = cache_dir / f"{safe_id}.jpg"
        if cached.exists() and cached.stat().st_size > 0:
            return cached

        with self._get_thumb_lock((str(project_dir), safe_id)):
            if cached.exists() and cached.stat().st_size > 0:
                return cached

            tl = TimelinePlan.load_json(tl_file)
            lookup_id = re.sub(r"__s\d+$", "", clip_id)
            clip = next((c for c in tl.clips if c.clip_id in (clip_id, lookup_id)), None)
            if clip is None:
                return None

            # Match `build_contact_sheets` index basis: selected recorded clips on disk;
            # fall back to selected clips (then all clips) for offline synthetic sheets.
            recorded_selected = [
                c
                for c in tl.clips
                if c.selected and c.recorded_path and Path(c.recorded_path).exists()
            ]
            if recorded_selected:
                sheet_idx = next(
                    (
                        i
                        for i, c in enumerate(recorded_selected)
                        if c.clip_id in (clip_id, lookup_id)
                    ),
                    None,
                )
            else:
                selected_clips = [c for c in tl.clips if c.selected]
                sheet_idx = next(
                    (
                        i
                        for i, c in enumerate(selected_clips)
                        if c.clip_id in (clip_id, lookup_id)
                    ),
                    None,
                )
                if sheet_idx is None:
                    sheet_idx = next(
                        (i for i, c in enumerate(tl.clips) if c.clip_id in (clip_id, lookup_id)),
                        None,
                    )

            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = cache_dir / f".{safe_id}.{os.getpid()}.{threading.get_ident()}.tmp.jpg"

            # Tier 1: Crop directly from existing contact sheet (works 100% offline without FFmpeg)
            if sheet_idx is not None:
                page_num = sheet_idx // CONTACT_SHEET_CLIPS_PER_SHEET + 1
                row = sheet_idx % CONTACT_SHEET_CLIPS_PER_SHEET
                sheet_path = project_dir / f"director_contact_sheet_p{page_num}.jpg"
                if not sheet_path.exists() and page_num == 1:
                    sheet_path = project_dir / "director_contact_sheet.jpg"
                if sheet_path.exists():
                    col_step = CONTACT_SHEET_THUMB_WIDTH + CONTACT_SHEET_PAD
                    row_step = (
                        CONTACT_SHEET_THUMB_HEIGHT
                        + CONTACT_SHEET_LABEL_HEIGHT
                        + CONTACT_SHEET_PAD
                    )
                    try:
                        import numpy as np
                        from PIL import Image

                        with Image.open(sheet_path) as sheet:
                            best_crop = None
                            best_score = -1.0
                            for col in (1, 2, 0):
                                x = CONTACT_SHEET_PAD + col * col_step
                                y = CONTACT_SHEET_PAD + row * row_step + CONTACT_SHEET_LABEL_HEIGHT
                                if (
                                    x + CONTACT_SHEET_THUMB_WIDTH <= sheet.width
                                    and y + CONTACT_SHEET_THUMB_HEIGHT <= sheet.height
                                ):
                                    crop = sheet.crop(
                                        (
                                            x,
                                            y,
                                            x + CONTACT_SHEET_THUMB_WIDTH,
                                            y + CONTACT_SHEET_THUMB_HEIGHT,
                                        )
                                    )
                                    arr = np.asarray(crop, dtype=np.float32)
                                    score = float(arr.std()) + 0.3 * float(arr.mean())
                                    if col == 1 and arr.std() > 28 and arr.mean() > 25:
                                        best_crop = crop
                                        break
                                    if score > best_score:
                                        best_score = score
                                        best_crop = crop
                            if best_crop is not None:
                                best_crop.save(tmp, format="JPEG", quality=80)
                                os.replace(tmp, cached)
                                return cached
                    except Exception:
                        with contextlib.suppress(OSError):
                            tmp.unlink(missing_ok=True)

            # Tier 2: Extract 1 keyframe via FFmpeg from local recorded MP4
            if clip.recorded_path and Path(clip.recorded_path).exists():
                ffmpeg_exe = shutil.which(self.config.render.ffmpeg_path)
                if ffmpeg_exe:
                    ts = max(0.0, clip.trim_start_sec) + (
                        clip.kill_markers[0].offset_sec
                        if clip.kill_markers
                        else clip.duration_sec * 0.5
                    )
                    with self._thumb_ffmpeg_sem:
                        try:
                            proc = subprocess.run(
                                [
                                    ffmpeg_exe,
                                    "-y",
                                    "-hide_banner",
                                    "-loglevel",
                                    "error",
                                    "-ss",
                                    f"{ts:.3f}",
                                    "-i",
                                    str(clip.recorded_path),
                                    "-vframes",
                                    "1",
                                    "-vf",
                                    "scale=384:216:force_original_aspect_ratio=decrease,"
                                    "pad=384:216:(ow-iw)/2:(oh-ih)/2",
                                    "-f",
                                    "image2",
                                    str(tmp),
                                ],
                                capture_output=True,
                                check=False,
                                timeout=10,
                            )
                            if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
                                os.replace(tmp, cached)
                                return cached
                        except subprocess.TimeoutExpired:
                            return None
                        finally:
                            with contextlib.suppress(OSError):
                                tmp.unlink(missing_ok=True)

            return None

    def run_doctor_diagnostics(self) -> DoctorReportResponse:
        """Run live local environment checks mirroring `cutcut doctor`."""

        def _probe_ffmpeg() -> DoctorCheckItem:
            ff = inspect_ffmpeg(self.config.render.ffmpeg_path)
            if ff.available:
                enc_list = ", ".join(ff.encoders) if ff.encoders else "仅基础编码器"
                return DoctorCheckItem(
                    key="ffmpeg",
                    label="FFmpeg + 硬件编码",
                    status="ok" if ff.has_nvenc else "warn",
                    detail=f"可用编码器: {enc_list}",
                )
            return DoctorCheckItem(
                key="ffmpeg",
                label="FFmpeg + 硬件编码",
                status="offline",
                detail="未在 PATH 中找到 ffmpeg（本机若为开发机可正常离线编辑与预览）",
            )

        def _probe_cs2() -> DoctorCheckItem:
            cs2_exe = Path(self.config.cs2.exe_path)
            csgo_dir = Path(self.config.cs2.csgo_dir)
            exe_ok = cs2_exe.exists()
            dir_ok = csgo_dir.exists()
            if exe_ok and dir_ok:
                detail = (
                    f"已就绪 · spec_mode={self.config.cs2.spec_mode} · "
                    f"录完退出={'开' if self.config.cs2.quit_after_record else '关'}"
                )
            else:
                missing: list[str] = []
                if not exe_ok:
                    missing.append(str(cs2_exe))
                if not dir_ok:
                    missing.append(str(csgo_dir))
                detail = f"未检测到 {'、'.join(missing)}（请在 cutcut.toml 配置实际路径）"
            return DoctorCheckItem(
                key="cs2",
                label=f"CS2 客户端 ({self.config.cs2.region or '默认区服'})",
                status="ok" if (exe_ok and dir_ok) else "warn",
                detail=detail,
            )

        def _probe_recorder() -> DoctorCheckItem:
            if self.config.recorder.backend == "obs":
                obs_open = False
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.settimeout(0.35)
                    obs_open = sock.connect_ex((self.config.obs.host, self.config.obs.port)) == 0
                if obs_open:
                    obs_client = OBSRecorderClient(self.config.obs)
                    try:
                        obs_client.connect()
                        rec_dir = obs_client.get_record_directory()
                        cursor_warns = obs_client.cursor_sources()
                        extra = (
                            " · 录制时将自动关闭 cs2.exe 捕获光标"
                            if any(t for _, _, t in cursor_warns)
                            else ""
                        )
                        return DoctorCheckItem(
                            key="obs",
                            label="OBS Studio WebSocket",
                            status="ok",
                            detail=f"已连接 {self.config.obs.host}:{self.config.obs.port} "
                            f"(目录: {rec_dir}){extra}",
                        )
                    except Exception as exc:
                        return DoctorCheckItem(
                            key="obs",
                            label="OBS Studio WebSocket",
                            status="warn",
                            detail=f"端口开放但连接失败: {exc}",
                        )
                    finally:
                        obs_client.close()
                return DoctorCheckItem(
                    key="obs",
                    label="OBS Studio WebSocket",
                    status="offline",
                    detail=(
                        f"{self.config.obs.host}:{self.config.obs.port} "
                        "未监听（请启动 OBS 并开启 WebSocket）"
                    ),
                )
            native_diag = inspect_native_capture(self.config.recorder)
            return DoctorCheckItem(
                key="recorder",
                label="原生录屏 (WGC + WASAPI)",
                status="ok" if native_diag.available else "offline",
                detail=native_diag.detail,
            )

        def _probe_director() -> DoctorCheckItem:
            if self.config.director.provider == "local":
                local_st = probe_local_llm(self.config.director)
                if local_st.online and local_st.model_found:
                    dir_status = "ok"
                elif local_st.online or self.config.director.local_server_cmd:
                    dir_status = "warn"
                else:
                    dir_status = "offline"
                return DoctorCheckItem(
                    key="director",
                    label=f"本地小模型导演 ({local_st.model})",
                    status=dir_status,
                    detail=local_st.detail,
                )
            runtimes = probe_director_runtimes(self.config.director)
            avail = [f"{name} ({rt.mode})" for name, rt in runtimes.items() if rt is not None]
            return DoctorCheckItem(
                key="director",
                label="AI 导演 CLI (Codex / AGY)",
                status="ok" if avail else "warn",
                detail=(
                    f"已检测到: {', '.join(avail)} · 默认模式 {self.config.director.mode}"
                    if avail
                    else "未检测到 agy/codex CLI，可切换本地小模型或使用本地 rule 规则卡点"
                ),
            )

        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_ffmpeg = pool.submit(_probe_ffmpeg)
            fut_recorder = pool.submit(_probe_recorder)
            fut_director = pool.submit(_probe_director)
            cs2_item = _probe_cs2()
            items = [
                fut_ffmpeg.result(),
                cs2_item,
                fut_recorder.result(),
                fut_director.result(),
            ]

        ok_count = sum(1 for it in items if it.status == "ok")
        return DoctorReportResponse(ok_count=ok_count, total_count=len(items), items=items)
