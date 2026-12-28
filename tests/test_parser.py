"""Unit tests for CS2DemoParser using synthetic demoparser2 DataFrames."""

from __future__ import annotations

from typing import Any

import pandas as pd

from cutcut.demo.parser import CS2DemoParser, _clean_str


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


class BatchDemoBackend(FakeDemoBackend):
    """Fake backend supporting demoparser2-style single-pass `parse_events`."""

    def __init__(
        self,
        *,
        return_dict: bool = False,
        omit_events: set[str] | None = None,
        raise_on_batch: bool = False,
    ) -> None:
        self._return_dict = return_dict
        self._omit_events = omit_events or set()
        self._raise_on_batch = raise_on_batch
        self.parse_events_calls: list[tuple[list[str], list[str] | None, list[str] | None]] = []
        self.parse_event_calls: list[str] = []

    def parse_event(self, event_name: str, **kwargs: Any) -> pd.DataFrame:
        self.parse_event_calls.append(event_name)
        return super().parse_event(event_name, **kwargs)

    def parse_events(
        self,
        event_names: list[str],
        *,
        player: list[str] | None = None,
        other: list[str] | None = None,
    ) -> list[tuple[str, pd.DataFrame]] | dict[str, pd.DataFrame]:
        self.parse_events_calls.append((list(event_names), player, other))
        if self._raise_on_batch:
            raise RuntimeError("synthetic parse_events failure")
        pairs = [
            (name, FakeDemoBackend.parse_event(self, name))
            for name in event_names
            if name not in self._omit_events
        ]
        if self._return_dict:
            return dict(pairs)
        return pairs


def test_parse_events_single_pass_and_exception_fallback_parity() -> None:
    baseline = CS2DemoParser(backend_factory=lambda _: FakeDemoBackend()).parse("fake_inferno.dem")

    batch_backend = BatchDemoBackend()
    batch_match = CS2DemoParser(backend_factory=lambda _: batch_backend).parse("fake_inferno.dem")

    assert len(batch_backend.parse_events_calls) == 1
    names, player_props, other_props = batch_backend.parse_events_calls[0]
    assert names == [
        "round_start",
        "round_freeze_end",
        "round_end",
        "round_officially_ended",
        "bomb_planted",
        "bomb_defused",
        "player_death",
    ]
    assert player_props == ["team_num"]
    assert other_props == ["total_rounds_played", "is_warmup_period"]
    assert batch_backend.parse_event_calls == []
    assert batch_match == baseline

    # Dict return with omitted key defaults cleanly to empty DataFrame
    dict_backend = BatchDemoBackend(return_dict=True, omit_events={"bomb_defused"})
    dict_match = CS2DemoParser(backend_factory=lambda _: dict_backend).parse("fake_inferno.dem")
    assert len(dict_backend.parse_events_calls) == 1
    assert dict_backend.parse_event_calls == []
    assert dict_match.rounds[0].bomb_planted_tick == 8000
    assert dict_match.rounds[0].bomb_defused_tick is None

    # Exception in parse_events falls back cleanly to per-event parse_event loop
    failing_backend = BatchDemoBackend(raise_on_batch=True)
    fallback_match = CS2DemoParser(backend_factory=lambda _: failing_backend).parse(
        "fake_inferno.dem"
    )
    assert len(failing_backend.parse_events_calls) == 1
    assert len(failing_backend.parse_event_calls) == 7
    assert fallback_match == baseline


def test_infer_tickrate_128_and_death_fallback_scales_padding() -> None:
    parser = CS2DemoParser()
    assert parser._infer_tickrate({"playback_ticks": 128000, "playback_time": 1000.0}) == 128.0
    assert parser._infer_tickrate({"playback_ticks": 126000, "playback_time": 1000.0}) == 128.0
    assert parser._infer_tickrate({"playback_ticks": 130000, "playback_time": 1000.0}) == 128.0

    class DeathsOnly128TickBackend:
        def parse_header(self) -> dict[str, Any]:
            return {
                "map_name": "de_mirage",
                "playback_ticks": 128000,
                "playback_time": 1000.0,
            }

        def parse_player_info(self) -> pd.DataFrame:
            return pd.DataFrame(
                [
                    {"steamid": "76561198000000001", "name": "A", "team_number": 3},
                    {"steamid": "76561198000000002", "name": "B", "team_number": 2},
                ]
            )

        def parse_event(self, event_name: str, **_: Any) -> pd.DataFrame:
            if event_name == "player_death":
                return pd.DataFrame(
                    [
                        # Warmup death ignored
                        {
                            "tick": 200,
                            "total_rounds_played": 0,
                            "is_warmup_period": True,
                            "attacker_steamid": "76561198000000001",
                            "user_steamid": "76561198000000002",
                        },
                        # Round 1 early death -> clamps start_tick at 0 (1000 - 1280 < 0)
                        {
                            "tick": 1000,
                            "total_rounds_played": 0,
                            "is_warmup_period": False,
                            "attacker_steamid": "76561198000000001",
                            "user_steamid": "76561198000000002",
                        },
                        # Round 2 deaths -> full 1280/640 tick padding at 128-tick
                        {
                            "tick": 5000,
                            "total_rounds_played": 1,
                            "is_warmup_period": False,
                            "attacker_steamid": "76561198000000001",
                            "user_steamid": "76561198000000002",
                        },
                        {
                            "tick": 6500,
                            "total_rounds_played": 1,
                            "is_warmup_period": False,
                            "attacker_steamid": "76561198000000002",
                            "user_steamid": "76561198000000001",
                        },
                    ]
                )
            return pd.DataFrame()

    match = CS2DemoParser(backend_factory=lambda _: DeathsOnly128TickBackend()).parse(
        "fake_128.dem"
    )
    assert match.tickrate == 128.0
    assert len(match.rounds) == 2

    r1, r2 = match.rounds
    assert (r1.round_num, r1.start_tick, r1.freeze_end_tick, r1.end_tick) == (1, 0, 360, 1640)
    assert (r2.round_num, r2.start_tick, r2.freeze_end_tick, r2.end_tick) == (2, 3720, 4360, 7140)
    assert [k.round_num for k in match.kills] == [1, 2, 2]

    # 64-tick default preserves 640 / 320 padding
    r64 = parser._infer_rounds_from_deaths(
        pd.DataFrame([{"tick": 2000, "total_rounds_played": 0, "is_warmup_period": False}])
    )
    assert len(r64) == 1
    assert (r64[0].start_tick, r64[0].freeze_end_tick, r64[0].end_tick) == (1360, 1680, 2320)


def test_safe_parse_event_retries_without_optional_props_on_column_error() -> None:
    class ColumnErrorBackend:
        def __init__(self, *, always_fail: bool = False) -> None:
            self.always_fail = always_fail
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def parse_event(self, event_name: str, **kwargs: Any) -> pd.DataFrame:
            self.calls.append((event_name, dict(kwargs)))
            if self.always_fail or kwargs:
                raise ValueError("unknown column: team_num")
            return pd.DataFrame([{"tick": 4200, "weapon": "awp"}])

    parser = CS2DemoParser()
    backend = ColumnErrorBackend()
    df = parser._safe_parse_event(
        backend,
        "player_death",
        player=["team_num"],
        other=["total_rounds_played", "is_warmup_period"],
    )
    assert len(backend.calls) == 2
    assert backend.calls[0] == (
        "player_death",
        {"player": ["team_num"], "other": ["total_rounds_played", "is_warmup_period"]},
    )
    assert backend.calls[1] == ("player_death", {})
    assert df.to_dict(orient="records") == [{"tick": 4200, "weapon": "awp"}]

    always_failing = ColumnErrorBackend(always_fail=True)
    empty = parser._safe_parse_event(always_failing, "player_death", player=["team_num"])
    assert len(always_failing.calls) == 2
    assert empty.empty


def test_clean_str_float_steamid_teamkill_suicide_and_roster_backfill() -> None:
    assert _clean_str("76561198000000001.0") == "76561198000000001"
    assert _clean_str(1234567890.0) == "1234567890"
    assert _clean_str("v1.0") == "v1.0"
    assert _clean_str(float("nan"), "fallback") == "fallback"

    class RosterAndKillEdgeBackend:
        def parse_header(self) -> dict[str, Any]:
            return {"map_name": "de_nuke", "tickrate": 64.0}

        def parse_player_info(self) -> pd.DataFrame:
            # Deliberately omit MissingVictim (..003) and MissingAttacker (..004)
            return pd.DataFrame(
                [
                    {"steamid": "76561198000000001.0", "name": "CT1", "team_number": 3},
                    {"steamid": "76561198000000002.0", "name": "CT2", "team_number": 3},
                ]
            )

        def parse_event(self, event_name: str, **_: Any) -> pd.DataFrame:
            if event_name == "round_start":
                return pd.DataFrame(
                    [{"tick": 1000, "total_rounds_played": 0, "is_warmup_period": False}]
                )
            if event_name == "round_end":
                return pd.DataFrame(
                    [
                        {
                            "tick": 5000,
                            "winner": 3,
                            "total_rounds_played": 0,
                            "is_warmup_period": False,
                        }
                    ]
                )
            if event_name == "player_death":
                return pd.DataFrame(
                    [
                        # World kill (attacker_steamid == "0") -> ignored
                        {
                            "tick": 1500,
                            "attacker_steamid": "0",
                            "user_steamid": "76561198000000001.0",
                            "weapon": "world",
                            "is_warmup_period": False,
                        },
                        # Normal kill with float .0 SteamIDs + missing victim in roster
                        {
                            "tick": 2000,
                            "attacker_steamid": "76561198000000001.0",
                            "attacker_name": "CT1",
                            "attacker_team_num": 3,
                            "user_steamid": "76561198000000003.0",
                            "user_name": "MissingVictim",
                            "user_team_num": 2,
                            "weapon": "m4a1_silencer",
                            "is_warmup_period": False,
                        },
                        # Teamkill (CT1 kills CT2; team inferred from player_team_map)
                        {
                            "tick": 2500,
                            "attacker_steamid": "76561198000000001.0",
                            "user_steamid": "76561198000000002.0",
                            "weapon": "hegrenade",
                            "is_warmup_period": False,
                        },
                        # Suicide (CT2 kills self -> is_suicide True, is_teamkill False)
                        {
                            "tick": 3000,
                            "attacker_steamid": "76561198000000002.0",
                            "user_steamid": "76561198000000002.0",
                            "weapon": "inferno",
                            "is_warmup_period": False,
                        },
                        # Missing attacker backfilled into match.players
                        {
                            "tick": 3500,
                            "attacker_steamid": "76561198000000004.0",
                            "attacker_name": "MissingAttacker",
                            "attacker_team_num": 2,
                            "user_steamid": "76561198000000001.0",
                            "user_team_num": 3,
                            "weapon": "ak47",
                            "is_warmup_period": False,
                        },
                    ]
                )
            return pd.DataFrame()

    match = CS2DemoParser(backend_factory=lambda _: RosterAndKillEdgeBackend()).parse(
        "fake_nuke.dem"
    )

    assert len(match.kills) == 4
    normal, teamkill, suicide, backfill_kill = match.kills

    assert normal.attacker_steamid == "76561198000000001"
    assert normal.victim_steamid == "76561198000000003"
    assert normal.is_teamkill is False
    assert normal.is_suicide is False

    assert teamkill.attacker_steamid == "76561198000000001"
    assert teamkill.victim_steamid == "76561198000000002"
    assert teamkill.attacker_team == 3
    assert teamkill.victim_team == 3
    assert teamkill.is_teamkill is True
    assert teamkill.is_suicide is False

    assert suicide.attacker_steamid == "76561198000000002"
    assert suicide.victim_steamid == "76561198000000002"
    assert suicide.is_suicide is True
    assert suicide.is_teamkill is False

    assert backfill_kill.attacker_steamid == "76561198000000004"

    players_by_id = {p.steamid: p for p in match.players}
    assert set(players_by_id) == {
        "76561198000000001",
        "76561198000000002",
        "76561198000000003",
        "76561198000000004",
    }
    assert players_by_id["76561198000000003"].name == "MissingVictim"
    assert players_by_id["76561198000000003"].team_number == 2
    assert players_by_id["76561198000000004"].name == "MissingAttacker"
    assert players_by_id["76561198000000004"].team_number == 2
