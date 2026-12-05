"""Synthetic CS2 match fixtures for offline testing without real .dem files."""

from __future__ import annotations

from cutcut.models import KillEvent, MatchData, PlayerInfo, RoundInfo

TICKRATE = 64.0


def sec(seconds: float) -> int:
    return round(seconds * TICKRATE)


def build_sample_match() -> MatchData:
    """Build a realistic 5-round (+ warmup) CS2 Mirage match for testing."""
    ct_players = [
        PlayerInfo(steamid="76561198000000001", name="Fxci", team_number=3, user_id=1),
        PlayerInfo(steamid="76561198000000002", name="MateA", team_number=3, user_id=2),
        PlayerInfo(steamid="76561198000000003", name="MateB", team_number=3, user_id=3),
        PlayerInfo(steamid="76561198000000004", name="MateC", team_number=3, user_id=4),
        PlayerInfo(steamid="76561198000000005", name="MateD", team_number=3, user_id=5),
    ]
    t_players = [
        PlayerInfo(steamid="76561198000000011", name="donk", team_number=2, user_id=6),
        PlayerInfo(steamid="76561198000000012", name="Enemy2", team_number=2, user_id=7),
        PlayerInfo(steamid="76561198000000013", name="Enemy3", team_number=2, user_id=8),
        PlayerInfo(steamid="76561198000000014", name="Enemy4", team_number=2, user_id=9),
        PlayerInfo(steamid="76561198000000015", name="Enemy5", team_number=2, user_id=10),
    ]
    ct_ids = [p.steamid for p in ct_players]
    t_ids = [p.steamid for p in t_players]

    rounds = [
        # Round 0: Warmup (must be skipped)
        RoundInfo(
            round_num=0,
            start_tick=0,
            freeze_end_tick=sec(2),
            end_tick=sec(30),
            official_end_tick=sec(32),
            winner_team=3,
            is_warmup=True,
            ct_players=ct_ids,
            t_players=t_ids,
        ),
        # Round 1: Fxci compact 4K (3HS + 1 thrusmoke)
        RoundInfo(
            round_num=1,
            start_tick=sec(40),
            freeze_end_tick=sec(50),
            end_tick=sec(90),
            official_end_tick=sec(95),
            winner_team=3,
            ct_players=ct_ids,
            t_players=t_ids,
        ),
        # Round 2: Fxci split-round 4K (2 kills early + 30s rotation + 2 kills late)
        RoundInfo(
            round_num=2,
            start_tick=sec(100),
            freeze_end_tick=sec(110),
            end_tick=sec(185),
            official_end_tick=sec(190),
            winner_team=3,
            ct_players=ct_ids,
            t_players=t_ids,
        ),
        # Round 3: Fxci fast 2K + 1 teamkill + 1 suicide (not a 3K!)
        RoundInfo(
            round_num=3,
            start_tick=sec(200),
            freeze_end_tick=sec(210),
            end_tick=sec(260),
            official_end_tick=sec(265),
            winner_team=2,
            ct_players=ct_ids,
            t_players=t_ids,
        ),
        # Round 4: Fxci 1v2 Clutch win (only 2 kills, still qualifies via clutch!)
        RoundInfo(
            round_num=4,
            start_tick=sec(270),
            freeze_end_tick=sec(280),
            end_tick=sec(340),
            official_end_tick=sec(345),
            winner_team=3,
            ct_players=ct_ids,
            t_players=t_ids,
        ),
        # Round 5: donk 5K ACE (noscope + blind + wallbang)
        RoundInfo(
            round_num=5,
            start_tick=sec(350),
            freeze_end_tick=sec(360),
            end_tick=sec(400),
            official_end_tick=sec(405),
            winner_team=2,
            ct_players=ct_ids,
            t_players=t_ids,
        ),
    ]

    def mk_kill(
        round_num: int,
        at_sec: float,
        attacker: PlayerInfo,
        victim: PlayerInfo,
        *,
        weapon: str = "ak47",
        headshot: bool = False,
        noscope: bool = False,
        thrusmoke: bool = False,
        attackerblind: bool = False,
        penetrated: int = 0,
    ) -> KillEvent:
        is_suicide = attacker.steamid == victim.steamid
        is_tk = (not is_suicide) and attacker.team_number == victim.team_number
        return KillEvent(
            tick=sec(at_sec),
            round_num=round_num,
            attacker_steamid=attacker.steamid,
            attacker_name=attacker.name,
            attacker_team=attacker.team_number,
            victim_steamid=victim.steamid,
            victim_name=victim.name,
            victim_team=victim.team_number,
            weapon=weapon,
            headshot=headshot,
            noscope=noscope,
            thrusmoke=thrusmoke,
            attackerblind=attackerblind,
            penetrated=penetrated,
            is_teamkill=is_tk,
            is_suicide=is_suicide,
        )

    fxci, m_a, m_b, m_c, m_d = ct_players
    donk, e2, e3, e4, e5 = t_players

    kills = [
        # Warmup 3K by Fxci (should be ignored)
        mk_kill(0, 10, fxci, donk, headshot=True),
        mk_kill(0, 12, fxci, e2, headshot=True),
        mk_kill(0, 14, fxci, e3, headshot=True),
        # Round 1: Fxci compact 4K within 8s
        mk_kill(1, 60.0, fxci, donk, weapon="m4a1_silencer", headshot=True),
        mk_kill(1, 62.5, fxci, e2, weapon="m4a1_silencer", headshot=True),
        mk_kill(1, 65.0, fxci, e3, weapon="m4a1_silencer", thrusmoke=True),
        mk_kill(1, 68.0, fxci, e4, weapon="m4a1_silencer", headshot=True),
        # Round 2: Fxci split-round 4K (gap = 30s between kill 2 and kill 3)
        mk_kill(2, 120.0, fxci, donk, weapon="awp"),
        mk_kill(2, 123.0, fxci, e2, weapon="awp", headshot=True),
        mk_kill(2, 153.0, fxci, e3, weapon="deagle", headshot=True),
        mk_kill(2, 156.0, fxci, e4, weapon="deagle", headshot=True),
        # Round 3: Fxci fast 2K (1.5s gap) + 1 teamkill + 1 suicide
        mk_kill(3, 220.0, fxci, e2, weapon="ak47", headshot=True),
        mk_kill(3, 221.5, fxci, e3, weapon="ak47", headshot=True),
        mk_kill(3, 223.0, fxci, m_a, weapon="ak47"),  # teamkill
        mk_kill(3, 225.0, fxci, fxci, weapon="hegrenade"),  # suicide
        # Round 4: 4 CT mates die, 3 T enemies die earlier, leaving Fxci in 1v2 clutch!
        mk_kill(4, 290.0, m_a, e3),
        mk_kill(4, 291.0, m_b, e4),
        mk_kill(4, 292.0, m_c, e5),
        mk_kill(4, 294.0, donk, m_a),
        mk_kill(4, 295.0, donk, m_b),
        mk_kill(4, 296.0, e2, m_c),
        mk_kill(4, 298.0, e2, m_d),  # Now Fxci is 1v2 against donk & e2!
        mk_kill(4, 310.0, fxci, donk, weapon="ak47", headshot=True),
        mk_kill(4, 314.0, fxci, e2, weapon="ak47", headshot=True),
        # Round 5: donk 5K ACE
        mk_kill(5, 370.0, donk, m_a, weapon="awp", noscope=True),
        mk_kill(5, 372.0, donk, m_b, weapon="ak47", headshot=True),
        mk_kill(5, 374.0, donk, m_c, weapon="ak47", attackerblind=True),
        mk_kill(5, 376.0, donk, m_d, weapon="ak47", penetrated=1),
        mk_kill(5, 378.0, donk, fxci, weapon="ak47", headshot=True),
    ]

    return MatchData(
        demo_path="D:/demos/mirage_sample.dem",
        map_name="de_mirage",
        tickrate=TICKRATE,
        total_ticks=sec(420),
        players=ct_players + t_players,
        rounds=rounds,
        kills=kills,
    )
