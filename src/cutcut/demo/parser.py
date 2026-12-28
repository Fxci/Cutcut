"""CS2 .dem parser built on top of demoparser2."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd

from cutcut.models import KillEvent, MatchData, PlayerInfo, RoundInfo

CS2_DEFAULT_TICKRATE = 64.0


def _clean_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def _clean_int(value: Any, default: int | None = None) -> int | None:
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _clean_float(value: Any, default: float | None = None) -> float | None:
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clean_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(int(value))
    return str(value).strip().lower() in {"1", "true", "yes"}


def _normalize_team(value: Any) -> int | None:
    """Normalize CS2 team values to 2 (T) or 3 (CT)."""
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, str):
        upper = value.strip().upper()
        if upper in {"T", "TERRORIST", "2"}:
            return 2
        if upper in {"CT", "COUNTERTERRORIST", "COUNTER-TERRORIST", "3"}:
            return 3
    team_num = _clean_int(value)
    if team_num in (2, 3):
        return team_num
    return None


def _row_get(row: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in row and row[key] is not None:
            val = row[key]
            try:
                if pd.isna(val):
                    continue
            except (TypeError, ValueError):
                pass
            return val
    return default


class CS2DemoParser:
    """Parses CS2 `.dem` files into Cutcut's normalized `MatchData` model."""

    def __init__(self, backend_factory: Callable[[str], Any] | None = None) -> None:
        self._backend_factory = backend_factory

    def _create_backend(self, demo_path: Path) -> Any:
        if self._backend_factory is not None:
            return self._backend_factory(str(demo_path))
        from demoparser2 import DemoParser

        return DemoParser(str(demo_path))

    def parse(self, demo_path: str | Path) -> MatchData:
        path = Path(demo_path)
        if self._backend_factory is None and not path.exists():
            raise FileNotFoundError(f"CS2 demo file not found: {path}")

        backend = self._create_backend(path)
        header = self._safe_header(backend)
        map_name = _clean_str(header.get("map_name"), "unknown")
        tickrate = self._infer_tickrate(header)

        players = self._parse_players(backend)
        player_team_map = {p.steamid: p.team_number for p in players if p.team_number in (2, 3)}
        player_name_map = {p.steamid: p.name for p in players}

        events = self._collect_events(backend)
        rounds = self._build_rounds(events, tickrate)
        self._populate_round_rosters(backend, rounds)

        kills = self._build_kills(
            events.get("player_death", pd.DataFrame()),
            rounds=rounds,
            player_team_map=player_team_map,
            player_name_map=player_name_map,
        )

        # Backfill any players seen in kills but absent from parse_player_info()
        known_ids = {p.steamid for p in players}
        for kill in kills:
            for sid, name, team in (
                (kill.attacker_steamid, kill.attacker_name, kill.attacker_team),
                (kill.victim_steamid, kill.victim_name, kill.victim_team),
            ):
                if sid and sid != "0" and sid not in known_ids:
                    players.append(PlayerInfo(steamid=sid, name=name or sid, team_number=team))
                    known_ids.add(sid)

        total_ticks = _clean_int(header.get("playback_ticks"), 0) or 0
        if total_ticks == 0:
            candidate_ticks = [r.end_tick for r in rounds] + [k.tick for k in kills]
            total_ticks = max(candidate_ticks, default=0)

        return MatchData(
            demo_path=str(path),
            map_name=map_name,
            tickrate=tickrate,
            total_ticks=total_ticks,
            players=players,
            rounds=rounds,
            kills=kills,
        )

    def _safe_header(self, backend: Any) -> dict[str, Any]:
        try:
            header = backend.parse_header()
            if isinstance(header, dict):
                return header
            if isinstance(header, pd.DataFrame) and not header.empty:
                return dict(header.iloc[0])
        except Exception:
            pass
        return {}

    def _infer_tickrate(self, header: dict[str, Any]) -> float:
        explicit = _clean_float(header.get("tickrate"))
        if explicit and explicit > 0:
            return explicit
        ticks = _clean_float(header.get("playback_ticks"))
        duration = _clean_float(header.get("playback_time"))
        if ticks and duration and duration > 1.0:
            estimated = ticks / duration
            if 60.0 <= estimated <= 68.0:
                return 64.0
            if 124.0 <= estimated <= 132.0:
                return 128.0
        return CS2_DEFAULT_TICKRATE

    def _parse_players(self, backend: Any) -> list[PlayerInfo]:
        try:
            df = backend.parse_player_info()
        except Exception:
            return []
        if df is None or not isinstance(df, pd.DataFrame) or df.empty:
            return []

        players: dict[str, PlayerInfo] = {}
        for row in df.to_dict(orient="records"):
            steamid = _clean_str(_row_get(row, "steamid", "steam_id", "xuid"))
            if not steamid or steamid == "0":
                continue
            name = _clean_str(_row_get(row, "name", "player_name"), steamid)
            team = _normalize_team(_row_get(row, "team_number", "team_num", "team"))
            user_id = _clean_int(_row_get(row, "user_id", "userid"))
            players[steamid] = PlayerInfo(
                steamid=steamid,
                name=name,
                team_number=team,
                user_id=user_id,
            )
        return list(players.values())

    def _safe_parse_event(
        self,
        backend: Any,
        event_name: str,
        player: list[str] | None = None,
        other: list[str] | None = None,
    ) -> pd.DataFrame:
        kwargs: dict[str, Any] = {}
        if player:
            kwargs["player"] = player
        if other:
            kwargs["other"] = other
        try:
            df = backend.parse_event(event_name, **kwargs)
            if isinstance(df, pd.DataFrame):
                return df
        except Exception:
            if kwargs:
                # Retry without optional props in case a demo lacks certain fields
                try:
                    df = backend.parse_event(event_name)
                    if isinstance(df, pd.DataFrame):
                        return df
                except Exception:
                    return pd.DataFrame()
        return pd.DataFrame()

    def _collect_events(self, backend: Any) -> dict[str, pd.DataFrame]:
        common_other = ["total_rounds_played", "is_warmup_period"]
        event_names = [
            "round_start",
            "round_freeze_end",
            "round_end",
            "round_officially_ended",
            "bomb_planted",
            "bomb_defused",
            "player_death",
        ]

        parse_events = getattr(backend, "parse_events", None)
        if callable(parse_events):
            try:
                raw = parse_events(event_names, player=["team_num"], other=common_other)
                pairs: Any = None
                if isinstance(raw, dict):
                    pairs = raw.items()
                elif isinstance(raw, (list, tuple)):
                    pairs = raw

                if pairs is not None:
                    collected: dict[str, pd.DataFrame] = {
                        name: pd.DataFrame() for name in event_names
                    }
                    for name, df in pairs:
                        if name in collected and isinstance(df, pd.DataFrame):
                            collected[name] = df
                    return collected
            except Exception:
                pass

        return {
            "round_start": self._safe_parse_event(backend, "round_start", other=common_other),
            "round_freeze_end": self._safe_parse_event(
                backend, "round_freeze_end", other=common_other
            ),
            "round_end": self._safe_parse_event(backend, "round_end", other=common_other),
            "round_officially_ended": self._safe_parse_event(
                backend, "round_officially_ended", other=common_other
            ),
            "bomb_planted": self._safe_parse_event(backend, "bomb_planted"),
            "bomb_defused": self._safe_parse_event(backend, "bomb_defused"),
            "player_death": self._safe_parse_event(
                backend,
                "player_death",
                player=["team_num"],
                other=common_other,
            ),
        }

    def _build_rounds(self, events: dict[str, pd.DataFrame], tickrate: float) -> list[RoundInfo]:
        starts_df = events.get("round_start", pd.DataFrame())
        freeze_df = events.get("round_freeze_end", pd.DataFrame())
        ends_df = events.get("round_end", pd.DataFrame())
        official_df = events.get("round_officially_ended", pd.DataFrame())
        planted_df = events.get("bomb_planted", pd.DataFrame())
        defused_df = events.get("bomb_defused", pd.DataFrame())

        start_rows = self._filter_live_rows(starts_df)
        freeze_rows = self._filter_live_rows(freeze_df)
        end_rows = self._filter_live_rows(ends_df)
        official_rows = self._filter_live_rows(official_df)

        # Fallback if a demo lacks round_start events
        if not start_rows and freeze_rows:
            start_rows = freeze_rows

        if not start_rows:
            return self._infer_rounds_from_deaths(
                events.get("player_death", pd.DataFrame()),
                tickrate,
            )

        # Handle match restarts (e.g. knife round / mp_restartgame resetting total_rounds_played=0)
        start_rows = self._trim_before_last_reset(start_rows)

        freeze_ticks = sorted(
            t for r in freeze_rows if (t := _clean_int(r.get("tick"))) is not None
        )
        end_pairs = sorted(
            (t, _normalize_team(_row_get(r, "winner", "winner_team")))
            for r in end_rows
            if (t := _clean_int(r.get("tick"))) is not None
        )
        official_ticks = sorted(
            t for r in official_rows if (t := _clean_int(r.get("tick"))) is not None
        )
        planted_ticks = self._extract_ticks(planted_df)
        defused_ticks = self._extract_ticks(defused_df)

        rounds: list[RoundInfo] = []
        default_round_len = round(115 * tickrate)

        for idx, row in enumerate(start_rows):
            start_tick = _clean_int(row.get("tick"), 0) or 0
            next_start_tick = (
                (_clean_int(start_rows[idx + 1].get("tick")) or (start_tick + default_round_len))
                if idx + 1 < len(start_rows)
                else None
            )

            window_end = next_start_tick if next_start_tick is not None else 10**12

            freeze_end = next(
                (t for t in freeze_ticks if start_tick <= t < window_end),
                start_tick,
            )
            matching_end = next(
                ((t, w) for t, w in end_pairs if start_tick < t <= window_end),
                None,
            )
            official_end = next(
                (t for t in official_ticks if start_tick < t <= window_end),
                None,
            )

            if matching_end is not None:
                end_tick, winner_team = matching_end
            else:
                end_tick = (
                    official_end
                    if official_end is not None
                    else (
                        next_start_tick - 1
                        if next_start_tick is not None
                        else start_tick + default_round_len
                    )
                )
                winner_team = None

            bomb_planted = next((t for t in planted_ticks if start_tick <= t <= window_end), None)
            bomb_defused = next((t for t in defused_ticks if start_tick <= t <= window_end), None)

            rounds.append(
                RoundInfo(
                    round_num=idx + 1,
                    start_tick=start_tick,
                    freeze_end_tick=freeze_end,
                    end_tick=max(end_tick, freeze_end),
                    official_end_tick=official_end,
                    winner_team=winner_team,
                    bomb_planted_tick=bomb_planted,
                    bomb_defused_tick=bomb_defused,
                    is_warmup=False,
                )
            )

        return rounds

    def _filter_live_rows(self, df: pd.DataFrame) -> list[dict[str, Any]]:
        if df is None or df.empty:
            return []
        records = df.to_dict(orient="records")
        live = [r for r in records if not _clean_bool(r.get("is_warmup_period"), False)]
        live.sort(key=lambda r: _clean_int(r.get("tick"), 0) or 0)
        return live

    def _trim_before_last_reset(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop earlier knife/warmup-restart rounds if total_rounds_played resets to 0."""
        last_zero_idx = 0
        seen_positive = False
        for idx, row in enumerate(rows):
            played = _clean_int(row.get("total_rounds_played"))
            if played is None:
                continue
            if played > 0:
                seen_positive = True
            elif played == 0 and seen_positive:
                last_zero_idx = idx
                seen_positive = False
        return rows[last_zero_idx:]

    def _extract_ticks(self, df: pd.DataFrame) -> list[int]:
        if df is None or df.empty or "tick" not in df.columns:
            return []
        return sorted(
            t for val in df["tick"].tolist() if (t := _clean_int(val)) is not None
        )

    def _infer_rounds_from_deaths(
        self, deaths_df: pd.DataFrame, tickrate: float = CS2_DEFAULT_TICKRATE
    ) -> list[RoundInfo]:
        if deaths_df is None or deaths_df.empty:
            return []
        rows = self._filter_live_rows(deaths_df)
        grouped: dict[int, list[int]] = {}
        for r in rows:
            rnum = (_clean_int(r.get("total_rounds_played"), 0) or 0) + 1
            tick = _clean_int(r.get("tick"), 0) or 0
            grouped.setdefault(rnum, []).append(tick)

        pre_pad = round(10.0 * tickrate)
        edge_pad = round(5.0 * tickrate)
        rounds: list[RoundInfo] = []
        for rnum in sorted(grouped):
            ticks = sorted(grouped[rnum])
            rounds.append(
                RoundInfo(
                    round_num=rnum,
                    start_tick=max(0, ticks[0] - pre_pad),
                    freeze_end_tick=max(0, ticks[0] - edge_pad),
                    end_tick=ticks[-1] + edge_pad,
                    is_warmup=False,
                )
            )
        return rounds

    def _populate_round_rosters(self, backend: Any, rounds: list[RoundInfo]) -> None:
        """Query alive players at each round's freeze_end tick for accurate 1vN clutch detection."""
        if not rounds or not hasattr(backend, "parse_ticks"):
            return
        sample_ticks = sorted({r.freeze_end_tick for r in rounds if r.freeze_end_tick > 0})
        if not sample_ticks:
            return
        try:
            df = backend.parse_ticks(["is_alive", "team_num"], ticks=sample_ticks)
        except Exception:
            return
        if df is None or not isinstance(df, pd.DataFrame) or df.empty:
            return

        by_tick: dict[int, tuple[list[str], list[str]]] = {}
        for row in df.to_dict(orient="records"):
            tick = _clean_int(row.get("tick"))
            if tick is None:
                continue
            if not _clean_bool(row.get("is_alive"), True):
                continue
            sid = _clean_str(_row_get(row, "steamid", "steam_id"))
            team = _normalize_team(_row_get(row, "team_num", "team_number"))
            if not sid or sid == "0" or team not in (2, 3):
                continue
            ct_list, t_list = by_tick.setdefault(tick, ([], []))
            if team == 3 and sid not in ct_list:
                ct_list.append(sid)
            elif team == 2 and sid not in t_list:
                t_list.append(sid)

        for rnd in rounds:
            if rnd.freeze_end_tick in by_tick:
                ct_list, t_list = by_tick[rnd.freeze_end_tick]
                rnd.ct_players = ct_list
                rnd.t_players = t_list

    def _build_kills(
        self,
        deaths_df: pd.DataFrame,
        rounds: list[RoundInfo],
        player_team_map: dict[str, int],
        player_name_map: dict[str, str],
    ) -> list[KillEvent]:
        if deaths_df is None or deaths_df.empty:
            return []

        kills: list[KillEvent] = []
        for row in deaths_df.to_dict(orient="records"):
            if _clean_bool(row.get("is_warmup_period"), False):
                continue

            tick = _clean_int(row.get("tick"))
            if tick is None:
                continue

            attacker_sid = _clean_str(_row_get(row, "attacker_steamid", "attacker_xuid"))
            victim_sid = _clean_str(_row_get(row, "user_steamid", "victim_steamid", "user_xuid"))
            if not attacker_sid or attacker_sid == "0":
                continue

            round_num = self._resolve_round_num(tick, row, rounds)
            if round_num is None:
                continue

            attacker_name = _clean_str(
                _row_get(row, "attacker_name"),
                player_name_map.get(attacker_sid, attacker_sid),
            )
            victim_name = _clean_str(
                _row_get(row, "user_name", "victim_name"),
                player_name_map.get(victim_sid, victim_sid),
            )
            attacker_team = _normalize_team(
                _row_get(row, "attacker_team_num", "attacker_team_number", "attacker_team")
            ) or player_team_map.get(attacker_sid)
            victim_team = _normalize_team(
                _row_get(
                    row,
                    "user_team_num",
                    "victim_team_num",
                    "user_team_number",
                    "victim_team",
                )
            ) or player_team_map.get(victim_sid)

            is_suicide = attacker_sid == victim_sid
            is_teamkill = (
                not is_suicide
                and attacker_team is not None
                and victim_team is not None
                and attacker_team == victim_team
            )

            kills.append(
                KillEvent(
                    tick=tick,
                    round_num=round_num,
                    attacker_steamid=attacker_sid,
                    attacker_name=attacker_name,
                    attacker_team=attacker_team,
                    victim_steamid=victim_sid,
                    victim_name=victim_name,
                    victim_team=victim_team,
                    weapon=_clean_str(_row_get(row, "weapon")),
                    headshot=_clean_bool(_row_get(row, "headshot")),
                    noscope=_clean_bool(_row_get(row, "noscope")),
                    thrusmoke=_clean_bool(_row_get(row, "thrusmoke")),
                    attackerblind=_clean_bool(_row_get(row, "attackerblind")),
                    attackerinair=_clean_bool(_row_get(row, "attackerinair")),
                    penetrated=_clean_int(_row_get(row, "penetrated"), 0) or 0,
                    distance=_clean_float(_row_get(row, "distance")),
                    is_teamkill=is_teamkill,
                    is_suicide=is_suicide,
                )
            )

        kills.sort(key=lambda k: k.tick)
        return kills

    def _resolve_round_num(
        self, tick: int, row: dict[str, Any], rounds: list[RoundInfo]
    ) -> int | None:
        if not rounds:
            played = _clean_int(row.get("total_rounds_played"), 0) or 0
            return played + 1

        # Drop kills occurring before the first live round (e.g. warmup/knife)
        if tick < rounds[0].start_tick:
            return None

        for idx, rnd in enumerate(rounds):
            next_start = rounds[idx + 1].start_tick if idx + 1 < len(rounds) else 10**12
            if rnd.start_tick <= tick < next_start:
                return rnd.round_num

        return rounds[-1].round_num


def parse_demo(demo_path: str | Path) -> MatchData:
    """Convenience wrapper to parse a CS2 .dem file into MatchData."""
    return CS2DemoParser().parse(demo_path)
