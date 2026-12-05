"""Unit tests for CS2DemoParser using synthetic demoparser2 DataFrames."""

from __future__ import annotations

from typing import Any

import pandas as pd

from cutcut.demo.parser import CS2DemoParser


class FakeDemoBackend:
    """Mimics `demoparser2.DemoParser` responses for offline parser verification."""

    def parse_header(self) -> dict[str, Any]:
        return {
            "map_name": "de_inferno",
            "playback_ticks": 64000,
            "playback_time": 1000.0,
        }

    def parse_player_info(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {"steamid": 76561198000000001, "name": "Fxci", "team_number": 3, "user_id": 1},
                {"steamid": 76561198000000002, "name": "Enemy1", "team_number": 2, "user_id": 2},
                {"steamid": 76561198000000003, "name": "Enemy2", "team_number": 2, "user_id": 3},
            ]
        )

    def parse_event(self, event_name: str, **_: Any) -> pd.DataFrame:
        if event_name == "round_start":
            return pd.DataFrame(
                [
                    # Warmup round
                    {"tick": 100, "total_rounds_played": 0, "is_warmup_period": True},
                    # Knife round before mp_restartgame
                    {"tick": 1000, "total_rounds_played": 0, "is_warmup_period": False},
                    {"tick": 3000, "total_rounds_played": 1, "is_warmup_period": False},
                    # Match restarted -> real Round 1 & Round 2
                    {"tick": 5000, "total_rounds_played": 0, "is_warmup_period": False},
                    {"tick": 12000, "total_rounds_played": 1, "is_warmup_period": False},
                ]
            )
        if event_name == "round_freeze_end":
            return pd.DataFrame(
                [
                    {"tick": 5640, "total_rounds_played": 0, "is_warmup_period": False},
                    {"tick": 12640, "total_rounds_played": 1, "is_warmup_period": False},
                ]
            )
        if event_name == "round_end":
            return pd.DataFrame(
                [
                    {
                        "tick": 10000,
                        "winner": "CT",
                        "total_rounds_played": 0,
                        "is_warmup_period": False,
                    },
                    {
                        "tick": 18000,
                        "winner": 2,
                        "total_rounds_played": 1,
                        "is_warmup_period": False,
                    },
                ]
            )
        if event_name == "round_officially_ended":
            return pd.DataFrame(
                [
                    {"tick": 10320, "total_rounds_played": 0, "is_warmup_period": False},
                    {"tick": 18320, "total_rounds_played": 1, "is_warmup_period": False},
                ]
            )
        if event_name == "bomb_planted":
            return pd.DataFrame([{"tick": 8000}])
        if event_name == "bomb_defused":
            return pd.DataFrame([{"tick": 9800}])
        if event_name == "player_death":
            return pd.DataFrame(
                [
                    # Knife round kill before restart (tick < 5000 -> dropped)
                    {
                        "tick": 2000,
                        "attacker_steamid": "76561198000000001",
                        "attacker_name": "Fxci",
                        "attacker_team_num": 3,
                        "user_steamid": "76561198000000002",
                        "user_name": "Enemy1",
                        "user_team_num": 2,
                        "weapon": "knife",
                        "headshot": False,
                        "is_warmup_period": False,
                    },
                    # Real Round 1 kill
                    {
                        "tick": 7000,
                        "attacker_steamid": "76561198000000001",
                        "attacker_name": "Fxci",
                        "attacker_team_num": 3,
                        "user_steamid": "76561198000000002",
                        "user_name": "Enemy1",
                        "user_team_num": 2,
                        "weapon": "ak47",
                        "headshot": True,
                        "thrusmoke": True,
                        "penetrated": 1,
                        "is_warmup_period": False,
                    },
                ]
            )
        return pd.DataFrame()

    def parse_ticks(self, props: list[str], ticks: list[int]) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {"tick": 5640, "steamid": "76561198000000001", "is_alive": True, "team_num": 3},
                {"tick": 5640, "steamid": "76561198000000002", "is_alive": True, "team_num": 2},
                {"tick": 5640, "steamid": "76561198000000003", "is_alive": True, "team_num": 2},
            ]
        )


def test_parser_handles_restart_rounds_bombs_and_rosters() -> None:
    parser = CS2DemoParser(backend_factory=lambda _: FakeDemoBackend())
    match = parser.parse("fake_inferno.dem")

    assert match.map_name == "de_inferno"
    assert match.tickrate == 64.0
    assert len(match.rounds) == 2

    r1, r2 = match.rounds
    assert r1.round_num == 1
    assert r1.start_tick == 5000
    assert r1.freeze_end_tick == 5640
    assert r1.winner_team == 3
    assert r1.bomb_planted_tick == 8000
    assert r1.bomb_defused_tick == 9800
    assert r1.ct_players == ["76561198000000001"]
    assert set(r1.t_players) == {"76561198000000002", "76561198000000003"}

    assert r2.round_num == 2
    assert r2.winner_team == 2

    # Knife round kill before match restart must be excluded
    assert len(match.kills) == 1
    k = match.kills[0]
    assert k.round_num == 1
    assert k.attacker_steamid == "76561198000000001"
    assert k.headshot is True
    assert k.thrusmoke is True
    assert k.penetrated == 1
