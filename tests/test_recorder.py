"""Integration tests for CS2NetconClient and CS2OBSRecorder using an in-memory socket double."""

from __future__ import annotations

from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cutcut.config import CS2Config, OBSConfig
from cutcut.demo.detector import detect_highlights
from cutcut.recorder.cs2_obs import CS2OBSRecorder
from cutcut.recorder.netcon import CS2NetconClient, parse_tick_from_console
from cutcut.recorder.obs import OBSRecorderClient
from tests.fixtures import build_sample_match


class FakeNetconSocket:
    """In-memory TCP socket double simulating CS2 `-netconport` byte I/O."""

    def __init__(self, *, load_polls_before_ready: int = 0) -> None:
        self.commands: list[str] = []
        self.current_tick: int = 0
        self.playing: bool = False
        self.closed: bool = False
        self._load_polls_remaining: int = load_polls_before_ready
        self._timeout: float = 1.0
        self._recv_queue: deque[bytes] = deque()

    def settimeout(self, timeout: float | None) -> None:
        self._timeout = timeout if timeout is not None else 1.0

    def gettimeout(self) -> float:
        return self._timeout

    def sendall(self, data: bytes) -> None:
        for line in data.decode("utf-8").splitlines():
            cmd = line.strip()
            if not cmd:
                continue
            self.commands.append(cmd)
            if cmd.startswith("playdemo "):
                self.current_tick = 0
                self.playing = True
            elif cmd.startswith("demo_gototick "):
                self.current_tick = int(cmd.split()[1])
            elif cmd == "demo_resume":
                self.playing = True
            elif cmd == "demo_pause":
                self.playing = False
            elif cmd == "demo_marktick":
                if self._load_polls_remaining > 0:
                    self._load_polls_remaining -= 1
                    reply = "Loading demo...\n"
                else:
                    if self.playing:
                        self.current_tick += 64
                    reply = f"Marked tick {self.current_tick} in '_cutcut_active.dem'\n"
                self._recv_queue.append(reply.encode("utf-8"))

    def recv(self, _: int) -> bytes:
        if self._recv_queue:
            return self._recv_queue.popleft()
        raise TimeoutError("no buffered console data")

    def close(self) -> None:
        self.closed = True


class InMemoryCS2NetconClient(CS2NetconClient):
    """Real CS2NetconClient wired to FakeNetconSocket for zero-network sandbox testing."""

    def __init__(self, fake_sock: FakeNetconSocket) -> None:
        super().__init__(host="127.0.0.1", port=2121, timeout=0.5)
        self._fake_sock = fake_sock

    def connect(self, retry_timeout_sec: float = 30.0, retry_interval_sec: float = 0.5) -> None:
        self._sock = self._fake_sock  # type: ignore[assignment]


class MockOBSClient:
    """In-memory OBS client double creating dummy raw video files."""

    def __init__(self, work_dir: Path) -> None:
        self.work_dir = work_dir
        self.record_dir = work_dir
        self.connected = False
        self.recording = False
        self.events: list[str] = []
        self._counter = 0

    def connect(self) -> None:
        self.connected = True
        self.events.append("connect")

    def close(self) -> None:
        self.connected = False
        self.events.append("close")

    def set_record_directory(self, directory: str | Path) -> None:
        self.record_dir = Path(directory)
        self.record_dir.mkdir(parents=True, exist_ok=True)
        self.events.append(f"set_dir:{self.record_dir.name}")

    def is_recording(self) -> bool:
        return self.recording

    def prepare_capture(self) -> None:
        self.events.append("prepare")

    def start_record(self) -> None:
        self.recording = True
        self._counter += 1
        self.events.append(f"start:{self._counter}")

    def stop_record(self) -> str:
        self.recording = False
        out = self.record_dir / f"obs_raw_{self._counter}.mp4"
        out.write_bytes(b"fake-mp4-data")
        self.events.append(f"stop:{self._counter}")
        return str(out)


def test_parse_tick_from_console_variants() -> None:
    assert parse_tick_from_console("Currently playing demo.dem at tick 12345 / 99999") == 12345
    assert parse_tick_from_console("current tick: 4321") == 4321
    assert parse_tick_from_console("no tick here") is None
    assert parse_tick_from_console("Marked tick 25882 in 'sample.dem'\r\n") == 25882
    assert parse_tick_from_console("server_start_tick: 1290\nplayback_ticks: 148051") is None


def test_marktick_ignores_stale_demo_and_server_messages() -> None:
    client = CS2NetconClient()
    client.query = Mock(
        side_effect=[
            "Marked tick 123 in 'old.dem'",
            "CGameRules - paused on tick 27172",
            "Marked tick 25882 in 'active.dem'",
        ]
    )
    assert client.get_current_tick(demo_name="active.dem") is None
    assert client.get_current_tick() is None
    assert client.get_current_tick(demo_name="active.dem") == 25882


def test_setup_can_leave_ui_and_crosshair_untouched() -> None:
    rec = CS2OBSRecorder(CS2Config(hide_demoui=False, spec_mode=3), OBSConfig())
    cmds = rec.build_setup_commands("sample.dem")
    assert cmds[0] == 'playdemo "sample.dem"'
    assert "snd_mute_losefocus 0" in cmds
    assert "gameinstructor_enable 0" in cmds
    assert "cl_autohelp 0" in cmds
    assert "sv_grenade_trajectory_time_spectator 0" in cmds
    assert "sv_grenade_trajectory_prac_pipreview 0" in cmds
    assert "sv_grenade_trajectory_prac_trailtime 0" in cmds
    assert not any(c.startswith(("demo", "cl_spec_show_bindings", "crosshair")) for c in cmds)


@pytest.mark.parametrize("tick", [None, 0, 500])
def test_missing_or_frozen_demo_never_starts_recording(
    tick: int | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = detect_highlights(build_sample_match(), players_filter=["Fxci"])
    demo = tmp_path / "test.dem"
    demo.touch()
    plan.demo_path = str(demo)
    client = Mock(spec=CS2NetconClient)
    client.get_current_tick.return_value = tick
    obs = MockOBSClient(tmp_path)
    recorder = CS2OBSRecorder(
        CS2Config(
            csgo_dir=str(tmp_path),
            auto_launch=False,
            demo_load_wait_sec=0,
            demo_ready_timeout_sec=1,
        ),
        OBSConfig(),
        netcon_factory=lambda: client,
        obs_factory=lambda: obs,
    )
    clock = Mock(monotonic=Mock(side_effect=[0, 0.1, 0.5, 1.1]))
    monkeypatch.setattr("cutcut.recorder.cs2_obs.time", clock)
    with pytest.raises(TimeoutError, match="未就绪"):
        recorder.record_plan(plan, tmp_path)
    client.query.assert_called_once_with("quit", wait_sec=1.0)
    assert not any(e.startswith("start:") for e in obs.events)
    assert obs.events[-1] == "close"


def test_failed_seek_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = CS2OBSRecorder(CS2Config(demo_ready_timeout_sec=1), OBSConfig())
    client = Mock(spec=CS2NetconClient)
    client.get_current_tick.return_value = 131
    clock = Mock(monotonic=Mock(side_effect=[0, 0.1, 1.1]))
    monkeypatch.setattr("cutcut.recorder.cs2_obs.time", clock)
    with pytest.raises(TimeoutError, match="25882"):
        recorder._wait_for_seek(client, 25882)


def test_obs_cursor_stays_disabled_after_close() -> None:
    client = Mock()
    client.get_current_program_scene.return_value.current_program_scene_name = "Scene"
    client.get_scene_item_list.return_value.scene_items = [
        dict(inputKind="game_capture", sceneItemEnabled=True, sourceName="CS2"),
        dict(inputKind="game_capture", sceneItemEnabled=False, sourceName="Disabled"),
        dict(inputKind="game_capture", sceneItemEnabled=True, sourceName="Other"),
    ]
    client.get_input_default_settings.return_value.default_input_settings = {"capture_cursor": True}
    settings = {
        "CS2": {"capture_mode": "window", "window": "CS2:SDL_app:cs2.exe"},
        "Other": {"capture_mode": "window", "window": None},
    }
    client.get_input_settings.side_effect = lambda name: SimpleNamespace(
        input_settings=settings[name]
    )
    client.set_input_settings.side_effect = lambda name, patch, overlay: settings[name].update(
        patch
    )
    client.get_stream_status.return_value.output_active = False
    obs = OBSRecorderClient(OBSConfig())
    obs._client = client
    try:
        obs.prepare_capture()
        obs.prepare_capture()
        assert settings["CS2"]["capture_cursor"] is False
        assert "capture_cursor" not in settings["Other"]
    finally:
        obs.close()
    assert settings["CS2"]["capture_cursor"] is False
    client.set_input_settings.assert_called_once_with("CS2", {"capture_cursor": False}, True)


def test_busy_obs_leaves_cs2_alone(tmp_path: Path) -> None:
    plan = detect_highlights(build_sample_match(), players_filter=["Fxci"])
    demo = tmp_path / "demo.dem"
    demo.touch()
    plan.demo_path = str(demo)
    netcon = Mock(spec=CS2NetconClient)
    obs = MockOBSClient(tmp_path)
    obs.recording = True
    recorder = CS2OBSRecorder(
        CS2Config(), OBSConfig(), netcon_factory=lambda: netcon, obs_factory=lambda: obs
    )
    with pytest.raises(RuntimeError, match="OBS 正在录制"):
        recorder.record_plan(plan, tmp_path)
    netcon.connect.assert_not_called()
    netcon.send.assert_not_called()
    netcon.query.assert_not_called()
    assert obs.recording


def test_open_obs_file_retries_lock_and_falls_back_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "timestamp.mp4"
    source.write_bytes(b"in progress")
    recorder = CS2OBSRecorder(CS2Config(), OBSConfig())

    # Persistent lock eventually falls back to the original OBS path without losing the file
    with monkeypatch.context() as mp:
        mp.setattr(Path, "replace", Mock(side_effect=PermissionError("locked")))
        assert (
            recorder._relocate_recording(
                str(source), tmp_path, "clip01", timeout_sec=0.04, poll_interval_sec=0.01
            )
            == str(source)
        )
    assert not (tmp_path / "clip01.mp4").exists()

    # Transient OBS finalization lock succeeds once the handle closes, overwriting old clip01.mp4
    existing = tmp_path / "clip01.mp4"
    existing.write_bytes(b"old")
    real_replace = Path.replace
    attempts = {"n": 0}

    def flaky_replace(self: Path, target: Path) -> Path:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError("WinError 32")
        return real_replace(self, target)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "replace", flaky_replace)
        assert (
            recorder._relocate_recording(
                str(source), tmp_path, "clip01", timeout_sec=1.0, poll_interval_sec=0.01
            )
            == str(existing)
        )
    assert attempts["n"] == 3
    assert existing.read_bytes() == b"in progress"
    assert not source.exists()


def test_obs_stop_record_waits_for_output_inactive(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    client.stop_record.return_value = SimpleNamespace(output_path="D:/video/2026-12-25.mp4")
    client.get_record_status.side_effect = [
        SimpleNamespace(output_active=True),
        SimpleNamespace(output_active=True),
        SimpleNamespace(output_active=False),
    ]
    obs = OBSRecorderClient(OBSConfig(post_stop_settle_sec=0.0))
    obs._client = client
    monkeypatch.setattr("cutcut.recorder.obs.time.sleep", lambda _: None)

    assert obs.stop_record() == "D:/video/2026-12-25.mp4"
    assert client.get_record_status.call_count == 3


def test_wait_for_seek_and_tick_forward_demo_name() -> None:
    recorder = CS2OBSRecorder(CS2Config(demo_ready_timeout_sec=1), OBSConfig())
    mock_netcon = Mock(spec=CS2NetconClient)
    mock_netcon.get_current_tick.return_value = 500
    recorder._wait_for_seek(mock_netcon, 500, demo_name="active.dem")
    mock_netcon.get_current_tick.assert_called_once_with(demo_name="active.dem")

    real_client = CS2NetconClient()
    real_client.get_current_tick = Mock(return_value=1200)
    assert (
        real_client.wait_for_tick(
            1000, fallback_duration_sec=1.0, poll_interval_sec=0.1, demo_name="active.dem"
        )
        == 1200
    )
    real_client.get_current_tick.assert_called_once_with(wait_sec=0.1, demo_name="active.dem")


def test_launch_command_injects_region_without_duplicates() -> None:
    rec_pw = CS2OBSRecorder(CS2Config(region="perfectworld"), OBSConfig())
    cmd_pw = rec_pw.build_launch_command("cs2.exe")
    assert "-perfectworld" in cmd_pw
    assert "-worldwide" not in cmd_pw
    assert "-netconport" in cmd_pw

    rec_ww = CS2OBSRecorder(CS2Config(region="worldwide"), OBSConfig())
    cmd_ww = rec_ww.build_launch_command("cs2.exe")
    assert "-worldwide" in cmd_ww
    assert "-perfectworld" not in cmd_ww

    rec_none = CS2OBSRecorder(CS2Config(region=""), OBSConfig())
    cmd_none = rec_none.build_launch_command("cs2.exe")
    assert "-perfectworld" not in cmd_none
    assert "-worldwide" not in cmd_none

    # Avoid duplicating region flag if already explicitly placed in launch_args
    rec_dup = CS2OBSRecorder(
        CS2Config(region="perfectworld", launch_args=["-insecure", "-worldwide"]),
        OBSConfig(),
    )
    cmd_dup = rec_dup.build_launch_command("cs2.exe")
    assert cmd_dup.count("-worldwide") == 1
    assert "-perfectworld" not in cmd_dup


def test_pov_commands_support_slot_and_accountid_templates() -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])
    clip = plan.clips[0]

    rec_slot = CS2OBSRecorder(
        CS2Config(spec_command_template="spec_player {player_slot}"),
        OBSConfig(),
    )
    cmds_slot = rec_slot.build_pov_commands(clip)
    assert cmds_slot == ["spec_autodirector 0", "spec_mode 1", "spec_player 1", "spec_mode 1"]

    rec_acc = CS2OBSRecorder(
        CS2Config(spec_command_template="spec_lock_to_accountid {player_accountid}"),
        OBSConfig(),
    )
    cmds_acc = rec_acc.build_pov_commands(clip)
    # 76561198000000001 - 76561197960265728 = 39734273
    assert "spec_lock_to_accountid 39734273" in cmds_acc


def test_cs2_obs_recorder_end_to_end_with_mock_netcon(tmp_path: Path) -> None:
    # Create a fake demo file + fake csgo directory to also test demo staging & cleanup
    csgo_dir = tmp_path / "csgo"
    csgo_dir.mkdir()
    demo_file = tmp_path / "external_demos" / "测试 录像.dem"
    demo_file.parent.mkdir()
    demo_file.write_bytes(b"HL2DEMO")

    match = build_sample_match()
    match.demo_path = str(demo_file)
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips = plan.clips[:2]

    fake_sock = FakeNetconSocket(load_polls_before_ready=2)
    obs_mock = MockOBSClient(tmp_path / "obs_raw")

    cs2_cfg = CS2Config(
        csgo_dir=str(csgo_dir),
        auto_launch=False,
        demo_load_wait_sec=0.0,
        demo_ready_timeout_sec=2.0,
        seek_wait_sec=0.0,
        seek_buffer_sec=2.0,
        tick_poll_interval_sec=0.05,
    )
    obs_cfg = OBSConfig(post_stop_settle_sec=0.0)

    recorder = CS2OBSRecorder(
        cs2_cfg,
        obs_cfg,
        netcon_factory=lambda: InMemoryCS2NetconClient(fake_sock),
        obs_factory=lambda: obs_mock,
    )

    out_dir = tmp_path / "recorded"
    updated = recorder.record_plan(plan, out_dir)

    # Staged demo file should have been cleaned up automatically
    assert not (csgo_dir / "_cutcut_active.dem").exists()
    assert fake_sock.closed is True

    # Verify both clips recorded and relocated as clip01.mp4, clip02.mp4
    for idx, clip in enumerate(updated.clips, start=1):
        assert clip.recorded_path is not None
        assert Path(clip.recorded_path).exists()
        assert Path(clip.recorded_path).name == f"clip{idx:02d}.mp4"
        assert clip.trim_start_sec >= 0.0

    # Verify CS2 setup & Source 2 POV lock command sequence
    assert any(c.startswith('playdemo "_cutcut_active.dem"') for c in fake_sock.commands)
    assert "spec_autodirector 0" in fake_sock.commands
    assert "spec_show_xray 0" in fake_sock.commands
    assert fake_sock.commands[:2] == ["demo_ui_mode 0", 'playdemo "_cutcut_active.dem"']
    assert not any(cmd.startswith("demoui") for cmd in fake_sock.commands)
    assert "cl_spec_show_bindings 0" in fake_sock.commands
    assert "crosshair 1" in fake_sock.commands
    assert obs_mock.events.index("prepare") < obs_mock.events.index("start:1")
    assert "spec_mode 1" in fake_sock.commands
    assert "spec_mode 4" not in fake_sock.commands
    assert sum(1 for c in fake_sock.commands if c.startswith("demo_gototick ")) == 2
    assert sum(1 for c in fake_sock.commands if c == 'spec_player "Fxci"') == 2
    # Ensure demo_resume happens BEFORE spec_player for first clip
    first_goto = fake_sock.commands.index(
        next(c for c in fake_sock.commands if c.startswith("demo_gototick "))
    )
    first_resume = fake_sock.commands.index("demo_resume", first_goto)
    first_spec_mode = fake_sock.commands.index("spec_mode 1", first_resume)
    first_spec_player = fake_sock.commands.index('spec_player "Fxci"', first_spec_mode)
    assert first_goto < first_resume < first_spec_mode < first_spec_player
    assert "demo_marktick" in fake_sock.commands[first_goto:first_resume]

    assert obs_mock.events.count("start:1") == 1
    assert obs_mock.events.count("stop:2") == 1
    assert fake_sock.commands.count("quit") == 1
    assert fake_sock.commands[-1] == "quit"


def test_recording_error_stops_obs_before_quit(tmp_path: Path) -> None:
    plan = detect_highlights(build_sample_match(), players_filter=["Fxci"])
    demo = tmp_path / "demo.dem"
    demo.touch()
    plan.demo_path = str(demo)
    obs = MockOBSClient(tmp_path)
    netcon = Mock(spec=CS2NetconClient)
    seek = plan.selected_clips[0].start_tick
    netcon.get_current_tick.side_effect = [1, 2, seek, seek + 10]
    netcon.wait_for_tick.side_effect = RuntimeError("interrupted")
    netcon.query.side_effect = lambda cmd, wait_sec: obs.events.append(cmd)
    recorder = CS2OBSRecorder(
        CS2Config(
            csgo_dir=str(tmp_path),
            auto_launch=False,
            hide_demoui=False,
            demo_load_wait_sec=0,
            seek_wait_sec=0,
            seek_buffer_sec=0,
        ),
        OBSConfig(),
        netcon_factory=lambda: netcon,
        obs_factory=lambda: obs,
    )
    with pytest.raises(RuntimeError, match="interrupted"):
        recorder.record_plan(plan, tmp_path)
    assert obs.events.index("prepare") < obs.events.index("start:1")
    assert obs.events.index("stop:1") < obs.events.index("quit")
    assert not obs.recording


def test_cs2_obs_recorder_dry_run_creates_script(tmp_path: Path) -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])

    recorder = CS2OBSRecorder(CS2Config(region="perfectworld"), OBSConfig())
    out_dir = tmp_path / "dry_raw"
    updated = recorder.record_plan(plan, out_dir, dry_run=True)

    script = out_dir / "recording_dry_run.txt"
    assert script.exists()
    content = script.read_text(encoding="utf-8")
    assert "-perfectworld" in content
    assert "CS2> spec_mode 1" in content
    assert "CS2> demo_gototick" in content
    assert "OBS> StartRecord" in content
    assert content.rstrip().endswith("CS2> quit")
    recorder.cs2_config.quit_after_record = False
    recorder.record_plan(plan, out_dir, dry_run=True)
    assert "CS2> quit" not in script.read_text(encoding="utf-8")
    assert all(c.recorded_path is not None for c in updated.selected_clips)
    assert [Path(c.recorded_path or "").name for c in updated.selected_clips] == [
        f"clip{i:02d}.mp4" for i in range(1, len(updated.selected_clips) + 1)
    ]

    # Partial re-record keeps the clip's 1-based slot name so clip01.mp4 is never overwritten
    plan_partial = detect_highlights(match, players_filter=["Fxci"])
    plan_partial.clips = plan_partial.clips[:2]
    plan_partial.clips[0].selected = False
    plan_partial.clips[1].selected = True
    partial_updated = recorder.record_plan(plan_partial, out_dir, dry_run=True)
    assert partial_updated.clips[0].recorded_path is None
    assert Path(partial_updated.clips[1].recorded_path or "").name == "clip02.mp4"
