"""Integration tests for CS2NetconClient and CS2OBSRecorder using an in-memory socket double."""

from __future__ import annotations

import io
import json
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cutcut.composer.ffmpeg import FFmpegDiagnostics
from cutcut.config import CS2Config, CutcutConfig, OBSConfig, RecorderConfig, RenderConfig
from cutcut.demo.detector import detect_highlights
from cutcut.recorder import (
    NativeCaptureClient,
    create_recorder,
    inspect_native_capture,
)
from cutcut.recorder.base import CaptureClientProtocol
from cutcut.recorder.cs2_obs import CS2OBSRecorder
from cutcut.recorder.netcon import CS2NetconClient, parse_tick_from_console
from cutcut.recorder.obs import OBSClientProtocol, OBSRecorderClient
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

    backend_label: str = "OBS"

    def __init__(self, work_dir: Path) -> None:
        self.work_dir = work_dir
        self.record_dir = work_dir
        self.connected = False
        self.recording = False
        self.events: list[str] = []
        self.target_process: tuple[int | None, str] | None = None
        self.next_output_stem: str | None = None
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

    def set_target_process(
        self,
        pid: int | None = None,
        process_name: str = "cs2.exe",
    ) -> None:
        self.target_process = (pid, process_name)

    def set_next_output_stem(self, stem: str | None) -> None:
        self.next_output_stem = stem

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


def test_seek_accepts_small_source2_tick_quantization_offset() -> None:
    recorder = CS2OBSRecorder(CS2Config(demo_ready_timeout_sec=1), OBSConfig())
    client = Mock(spec=CS2NetconClient)
    client.get_current_tick.return_value = 94113
    assert recorder._wait_for_seek(client, 94111, demo_name="active.dem") == 94113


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


def test_create_recorder_selects_native_by_default_and_obs_fallback(tmp_path: Path) -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])

    cfg_default = CutcutConfig()
    assert cfg_default.recorder.backend == "native"
    rec_native = create_recorder(cfg_default)
    rec_native.record_plan(plan, tmp_path / "native_dry", dry_run=True)
    native_script = (tmp_path / "native_dry" / "recording_dry_run.txt").read_text(encoding="utf-8")
    assert "NATIVE> StartRecord" in native_script
    assert "OBS> StartRecord" not in native_script

    cfg_obs = CutcutConfig(recorder=RecorderConfig(backend="obs"))
    rec_obs = create_recorder(cfg_obs)
    rec_obs.record_plan(plan, tmp_path / "obs_dry", dry_run=True)
    obs_script = (tmp_path / "obs_dry" / "recording_dry_run.txt").read_text(encoding="utf-8")
    assert "OBS> StartRecord" in obs_script


def test_native_capture_preflight_and_command_building(tmp_path: Path) -> None:
    fake_exe = tmp_path / "cutcut-capture.exe"
    fake_exe.write_bytes(b"MZ")
    ff_nvenc = FFmpegDiagnostics(
        available=True, ffmpeg_path="C:/ffmpeg/bin/ffmpeg.exe", encoders=["h264_nvenc", "libx264"]
    )
    ff_cpu = FFmpegDiagnostics(
        available=True, ffmpeg_path="C:/ffmpeg/bin/ffmpeg.exe", encoders=["libx264"]
    )

    # Reject unsupported Windows build (<20348) when process_loopback audio is enabled
    old_win = NativeCaptureClient(
        RecorderConfig(capture_exe_path=str(fake_exe), audio_mode="process_loopback"),
        RenderConfig(),
        inspect_ffmpeg_fn=lambda _: ff_nvenc,
        windows_build=19045,
    )
    with pytest.raises(RuntimeError, match="20348"):
        old_win.connect()

    # Copy/auto encoder resolves to h264_nvenc when available, else libx264
    client = NativeCaptureClient(
        RecorderConfig(
            capture_exe_path=str(fake_exe),
            capture_cursor=False,
            hide_border=True,
            crop_client_area=True,
            audio_mode="process_loopback",
        ),
        RenderConfig(encoder="copy", fps=60, nvenc_preset="p6", cq=19, audio_bitrate="256k"),
        inspect_ffmpeg_fn=lambda _: ff_nvenc,
        windows_build=26300,
    )
    client.connect()
    client.set_target_process(pid=4242, process_name="cs2.exe")
    cmd = client.build_record_command(tmp_path / "clip01.mp4")
    assert cmd[0] == str(fake_exe.resolve())
    assert cmd[1] == "record"
    assert "--encoder" in cmd and cmd[cmd.index("--encoder") + 1] == "h264_nvenc"
    assert "--pid" in cmd and cmd[cmd.index("--pid") + 1] == "4242"
    assert "--cursor" in cmd and cmd[cmd.index("--cursor") + 1] == "false"
    assert "--audio-mode" in cmd and cmd[cmd.index("--audio-mode") + 1] == "process_loopback"

    client_cpu = NativeCaptureClient(
        RecorderConfig(capture_exe_path=str(fake_exe)),
        RenderConfig(encoder="auto"),
        inspect_ffmpeg_fn=lambda _: ff_cpu,
        windows_build=22631,
    )
    client_cpu.connect()
    client_cpu.set_target_process(pid=None, process_name="cs2.exe")
    cmd_cpu = client_cpu.build_record_command(tmp_path / "clip02.mp4")
    assert cmd_cpu[cmd_cpu.index("--encoder") + 1] == "libx264"
    assert "--process-name" in cmd_cpu and cmd_cpu[cmd_cpu.index("--process-name") + 1] == "cs2.exe"


def test_native_capture_start_stop_json_protocol(tmp_path: Path) -> None:
    fake_exe = tmp_path / "cutcut-capture.exe"
    fake_exe.write_bytes(b"MZ")
    out_dir = tmp_path / "video"
    ff_ok = FFmpegDiagnostics(
        available=True, ffmpeg_path="ffmpeg.exe", encoders=["h264_nvenc"]
    )

    class FakeCaptureProc:
        def __init__(self, cmd: list[str], **_: object) -> None:
            self.cmd = cmd
            self.output_path = Path(cmd[cmd.index("--output") + 1])
            self.returncode: int | None = None
            self.received_stop = False
            self._r_out, self._w_out = io.StringIO(), None
            # Use an in-memory blocking queue iterator for realistic ready -> stop -> stopped flow
            import queue as _q

            self._lines: _q.Queue[str | None] = _q.Queue()
            self._lines.put(
                json.dumps(
                    {
                        "event": "ready",
                        "pid": 999,
                        "hwnd": 1234,
                        "width": 1920,
                        "height": 1080,
                        "audio": "process_loopback",
                    }
                )
                + "\n"
            )
            self.stdout = self._iter_lines()
            self.stderr = io.StringIO("")
            self.stdin = self._FakeStdin(self)

        def _iter_lines(self):
            while True:
                item = self._lines.get()
                if item is None:
                    return
                yield item

        class _FakeStdin:
            def __init__(self, owner: FakeCaptureProc) -> None:
                self._owner = owner

            def write(self, text: str) -> int:
                if "stop" in text:
                    self._owner.received_stop = True
                    self._owner.output_path.parent.mkdir(parents=True, exist_ok=True)
                    self._owner.output_path.write_bytes(b"mp4-bytes")
                    self._owner.returncode = 0
                    self._owner._lines.put(
                        json.dumps(
                            {
                                "event": "stopped",
                                "output": str(self._owner.output_path),
                                "frames": 120,
                                "audio_bytes": 384000,
                                "duration_sec": 2.0,
                            }
                        )
                        + "\n"
                    )
                    self._owner._lines.put(None)
                return len(text)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                pass

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            return 0 if self.returncode is None else self.returncode

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

    spawned: list[FakeCaptureProc] = []

    def _fake_popen(cmd: list[str], **kwargs: object) -> FakeCaptureProc:
        proc = FakeCaptureProc(cmd, **kwargs)
        spawned.append(proc)
        return proc

    client = NativeCaptureClient(
        RecorderConfig(capture_exe_path=str(fake_exe)),
        RenderConfig(),
        popen_factory=_fake_popen,
        inspect_ffmpeg_fn=lambda _: ff_ok,
        windows_build=26300,
    )
    client.connect()
    client.set_record_directory(out_dir)
    client.set_next_output_stem("clip03")
    client.start_record()
    assert client.is_recording() is True

    result_path = client.stop_record()
    assert client.is_recording() is False
    assert spawned[0].received_stop is True
    assert Path(result_path) == (out_dir / "clip03.mp4").resolve()
    assert Path(result_path).read_bytes() == b"mp4-bytes"


def test_inspect_native_capture_parses_check_json(tmp_path: Path) -> None:
    fake_exe = tmp_path / "cutcut-capture.exe"
    fake_exe.write_bytes(b"MZ")

    ok_proc = SimpleNamespace(
        returncode=0,
        stdout=json.dumps(
            {
                "ok": True,
                "windows_build": 26300,
                "wgc_supported": True,
                "cursor_toggle_supported": True,
                "border_toggle_supported": True,
                "process_loopback_supported": True,
            }
        ),
        stderr="",
    )
    diag = inspect_native_capture(
        RecorderConfig(capture_exe_path=str(fake_exe)),
        runner=lambda _: ok_proc,  # type: ignore[arg-type, return-value]
        windows_build=26300,
    )
    assert diag.available is True
    assert diag.process_loopback_supported is True
    assert "26300" in diag.detail

    old_proc = SimpleNamespace(
        returncode=1,
        stdout=json.dumps(
            {
                "ok": False,
                "windows_build": 19045,
                "wgc_supported": True,
                "process_loopback_supported": False,
            }
        ),
        stderr="",
    )
    diag_old = inspect_native_capture(
        RecorderConfig(capture_exe_path=str(fake_exe)),
        runner=lambda _: old_proc,  # type: ignore[arg-type, return-value]
        windows_build=19045,
    )
    assert diag_old.available is False
    assert diag_old.process_loopback_supported is False


def test_wait_for_tick_exits_early_on_final_round_demo_end_and_stall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Demo exits back to lobby (valid ticks followed by None beyond demo_end_grace_sec)
    client = CS2NetconClient()
    ticks = iter([1000, 1064, None, None, None, None])
    client.get_current_tick = Mock(side_effect=lambda **_: next(ticks, None))
    now = {"t": 0.0}

    def fake_monotonic() -> float:
        return now["t"]

    def fake_sleep(sec: float) -> None:
        now["t"] += sec

    monkeypatch.setattr("cutcut.recorder.netcon.time.monotonic", fake_monotonic)
    monkeypatch.setattr("cutcut.recorder.netcon.time.sleep", fake_sleep)

    reached = client.wait_for_tick(
        5000,
        fallback_duration_sec=20.0,
        poll_interval_sec=0.3,
        demo_end_grace_sec=0.5,
        demo_name="active.dem",
    )
    assert reached == 1064
    assert now["t"] < 5.0  # Stopped promptly instead of hanging for 30s hard_deadline

    # 2. Demo stalls on the same final tick for stall_timeout_sec
    client2 = CS2NetconClient()
    stall_ticks = iter([2000, 2064, 2064, 2064, 2064, 2064, 2064])
    client2.get_current_tick = Mock(side_effect=lambda **_: next(stall_ticks, 2064))
    now["t"] = 0.0
    reached2 = client2.wait_for_tick(
        5000,
        fallback_duration_sec=20.0,
        poll_interval_sec=0.5,
        stall_timeout_sec=1.0,
        demo_name="active.dem",
    )
    assert reached2 == 2064
    assert now["t"] < 5.0


def test_final_round_demo_exit_reloads_demo_before_next_clip(tmp_path: Path) -> None:
    demo = tmp_path / "demo.dem"
    demo.write_bytes(b"HL2DEMO")
    match = build_sample_match()
    match.demo_path = str(demo)
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips = plan.clips[:2]

    obs = MockOBSClient(tmp_path / "out")
    c1, c2 = plan.clips[0], plan.clips[1]
    seek1 = c1.start_tick
    seek2 = c2.start_tick

    netcon = Mock(spec=CS2NetconClient)
    # Clip 1: load -> seek1 -> resume -> wait returns early -> tick None (demo exited)
    # Clip 2: reload demo -> seek2 -> resume -> wait reaches end_tick
    netcon.get_current_tick.side_effect = [
        1,
        2,
        seek1,
        seek1 + 10,
        None,  # demo ended right after clip 1
        1,
        2,
        seek2,
        seek2 + 10,
    ]
    netcon.wait_for_tick.side_effect = [c1.end_tick - 20, c2.end_tick]

    recorder = CS2OBSRecorder(
        CS2Config(
            csgo_dir=str(tmp_path),
            auto_launch=False,
            hide_demoui=False,
            demo_load_wait_sec=0,
            seek_wait_sec=0,
            seek_buffer_sec=0,
        ),
        OBSConfig(post_stop_settle_sec=0.0),
        netcon_factory=lambda: netcon,
        obs_factory=lambda: obs,
    )

    updated = recorder.record_plan(plan, tmp_path / "recorded")
    playdemo_calls = [
        call.args[0] for call in netcon.send.call_args_list if call.args[0].startswith("playdemo ")
    ]
    assert len(playdemo_calls) == 2
    assert all(c.recorded_path and Path(c.recorded_path).exists() for c in updated.clips)


def test_incremental_record_skips_existing_re_records_changed_range_and_force(
    tmp_path: Path,
) -> None:
    csgo_dir = tmp_path / "csgo"
    csgo_dir.mkdir()
    demo = tmp_path / "external" / "demo.dem"
    demo.parent.mkdir()
    demo.write_bytes(b"HL2DEMO")
    match = build_sample_match()
    match.demo_path = str(demo)
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips = plan.clips[:2]

    out_dir = tmp_path / "recorded"
    out_dir.mkdir()
    existing_clip1 = out_dir / "clip01.mp4"
    existing_clip1.write_bytes(b"already-recorded")
    plan.clips[0].recorded_path = str(existing_clip1)
    plan.clips[0].recorded_tick_range = (plan.clips[0].start_tick, plan.clips[0].end_tick)

    # 1. Incremental run skips clip 1, records only clip 2, and invokes per-clip save callback
    saved_ids: list[str] = []
    stages: list[tuple[str, str]] = []
    fake_sock = FakeNetconSocket()
    obs = MockOBSClient(tmp_path / "obs_raw")
    recorder = CS2OBSRecorder(
        CS2Config(
            csgo_dir=str(csgo_dir),
            auto_launch=False,
            demo_load_wait_sec=0.0,
            demo_ready_timeout_sec=2.0,
            seek_wait_sec=0.0,
            seek_buffer_sec=2.0,
            tick_poll_interval_sec=0.05,
        ),
        OBSConfig(post_stop_settle_sec=0.0),
        netcon_factory=lambda: InMemoryCS2NetconClient(fake_sock),
        obs_factory=lambda: obs,
        on_clip_progress=lambda _i, _t, c, s: stages.append((c.clip_id, s)),
    )
    updated = recorder.record_plan(
        plan,
        out_dir,
        on_clip_saved=lambda _p, c: saved_ids.append(c.clip_id),
    )
    assert (plan.clips[0].clip_id, "skipped") in stages
    assert saved_ids == [plan.clips[1].clip_id]
    assert existing_clip1.read_bytes() == b"already-recorded"
    assert updated.clips[1].recorded_tick_range == (
        updated.clips[1].start_tick,
        updated.clips[1].end_tick,
    )
    assert obs.events.count("start:1") == 1
    assert obs.events.count("start:2") == 0

    # 2. When ALL selected clips are already recorded, CS2/capture are never touched at all
    netcon_unused = Mock(spec=CS2NetconClient)
    obs_unused = MockOBSClient(tmp_path / "unused")
    rec_skip_all = CS2OBSRecorder(
        CS2Config(csgo_dir=str(csgo_dir), auto_launch=False),
        OBSConfig(),
        netcon_factory=lambda: netcon_unused,
        obs_factory=lambda: obs_unused,
    )
    rec_skip_all.record_plan(updated, out_dir)
    netcon_unused.connect.assert_not_called()
    assert obs_unused.events == []

    # 3. Editing clip 1's tick range invalidates skip even without force=True
    updated.clips[0].end_tick += 64
    fake_sock2 = FakeNetconSocket()
    obs2 = MockOBSClient(tmp_path / "obs_raw2")
    rec_changed = CS2OBSRecorder(
        CS2Config(
            csgo_dir=str(csgo_dir),
            auto_launch=False,
            demo_load_wait_sec=0.0,
            demo_ready_timeout_sec=2.0,
            seek_wait_sec=0.0,
            seek_buffer_sec=2.0,
            tick_poll_interval_sec=0.05,
        ),
        OBSConfig(post_stop_settle_sec=0.0),
        netcon_factory=lambda: InMemoryCS2NetconClient(fake_sock2),
        obs_factory=lambda: obs2,
    )
    rec_changed.record_plan(updated, out_dir)
    assert obs2.events.count("start:1") == 1
    assert obs2.events.count("start:2") == 0
    assert updated.clips[0].recorded_tick_range == (
        updated.clips[0].start_tick,
        updated.clips[0].end_tick,
    )

    # 4. force=True re-records all clips even when already present
    fake_sock3 = FakeNetconSocket()
    obs3 = MockOBSClient(tmp_path / "obs_raw3")
    rec_force = CS2OBSRecorder(
        CS2Config(
            csgo_dir=str(csgo_dir),
            auto_launch=False,
            demo_load_wait_sec=0.0,
            demo_ready_timeout_sec=2.0,
            seek_wait_sec=0.0,
            seek_buffer_sec=2.0,
            tick_poll_interval_sec=0.05,
        ),
        OBSConfig(post_stop_settle_sec=0.0),
        netcon_factory=lambda: InMemoryCS2NetconClient(fake_sock3),
        obs_factory=lambda: obs3,
    )
    rec_force.record_plan(updated, out_dir, force=True)
    assert obs3.events.count("start:1") == 1
    assert obs3.events.count("start:2") == 1


def test_native_capture_fast_exit_preserves_error_event(tmp_path: Path) -> None:
    fake_exe = tmp_path / "cutcut-capture.exe"
    fake_exe.write_bytes(b"MZ")
    ff_ok = FFmpegDiagnostics(available=True, ffmpeg_path="ffmpeg.exe", encoders=["libx264"])

    # 1. Fast-exit race during start_record: poll() returns 1 before delayed stdout error arrives.
    class FastExitStartProc:
        def __init__(self, cmd: list[str], **_: object) -> None:
            self.cmd = cmd
            self.returncode: int | None = 1
            self.stdin = io.StringIO()
            self.stdout = self._delayed_stdout()
            self.stderr = self._delayed_stderr()

        def _delayed_stdout(self):
            time.sleep(0.3)
            yield json.dumps({"event": "error", "message": "boom"}) + "\n"

        def _delayed_stderr(self):
            time.sleep(0.05)
            yield "fatal ffmpeg stderr\n"

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            return 1

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    client = NativeCaptureClient(
        RecorderConfig(capture_exe_path=str(fake_exe)),
        RenderConfig(),
        popen_factory=FastExitStartProc,
        inspect_ffmpeg_fn=lambda _: ff_ok,
        windows_build=26300,
    )
    client.connect()
    client.set_record_directory(tmp_path)
    with pytest.raises(RuntimeError, match="boom") as exc_info:
        client.start_record()
    assert "fatal ffmpeg stderr" in str(exc_info.value)

    # 2. Fast-exit race during stop_record: poll() returns 1 before delayed stop error arrives.
    class FastExitStopProc:
        def __init__(self, cmd: list[str], **_: object) -> None:
            self.cmd = cmd
            self.returncode: int | None = None
            self._stop_seen = threading.Event()
            self.stdin = self._StopStdin(self)
            self.stdout = self._iter_stdout()
            self.stderr = io.StringIO("")

        class _StopStdin:
            def __init__(self, owner: FastExitStopProc) -> None:
                self._owner = owner

            def write(self, text: str) -> int:
                if "stop" in text:
                    self._owner.returncode = 1
                    self._owner._stop_seen.set()
                return len(text)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                pass

        def _iter_stdout(self):
            yield json.dumps({"event": "ready", "width": 1920, "height": 1080}) + "\n"
            self._stop_seen.wait(timeout=2.0)
            time.sleep(0.3)
            yield json.dumps({"event": "error", "message": "stop-boom"}) + "\n"

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            return 1 if self.returncode is None else self.returncode

        def terminate(self) -> None:
            self.returncode = 1

        def kill(self) -> None:
            self.returncode = -9

    stop_client = NativeCaptureClient(
        RecorderConfig(capture_exe_path=str(fake_exe)),
        RenderConfig(),
        popen_factory=FastExitStopProc,
        inspect_ffmpeg_fn=lambda _: ff_ok,
        windows_build=26300,
    )
    stop_client.connect()
    stop_client.set_record_directory(tmp_path)
    stop_client.start_record()
    with pytest.raises(RuntimeError, match="stop-boom"):
        stop_client.stop_record()


def test_native_capture_timeout_teardown_kills_process_tree_and_closes_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = tmp_path / "cutcut-capture.exe"
    fake_exe.write_bytes(b"MZ")
    ff_ok = FFmpegDiagnostics(available=True, ffmpeg_path="ffmpeg.exe", encoders=["libx264"])

    class TrackablePipe:
        def __init__(self) -> None:
            self.closed = False
            self._unblock = threading.Event()

        def unblock(self) -> None:
            self._unblock.set()

        def __iter__(self):
            self._unblock.wait(timeout=2.0)
            return iter(())

        def close(self) -> None:
            self.closed = True
            self._unblock.set()

    class HangingProc:
        def __init__(self, pid: int, *, fail_first_wait: bool = False) -> None:
            self.pid = pid
            self.returncode: int | None = None
            self.stdin = TrackablePipe()
            self.stdout = TrackablePipe()
            self.stderr = TrackablePipe()
            self.terminated = False
            self.killed = False
            self.wait_calls = 0
            self._fail_first_wait = fail_first_wait

        def unblock_pipes(self) -> None:
            self.stdout.unblock()
            self.stderr.unblock()

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            self.wait_calls += 1
            if self._fail_first_wait and self.wait_calls == 1:
                raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 1.0)
            return 0 if self.returncode is None else self.returncode

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            self.unblock_pipes()

    # 1. Windows taskkill path kills the process tree and closes all three pipes.
    proc1 = HangingProc(pid=54321)
    taskkill_cmds: list[list[str]] = []

    def fake_taskkill_ok(cmd: list[str], **_: object) -> SimpleNamespace:
        taskkill_cmds.append(cmd)
        proc1.returncode = 1
        proc1.unblock_pipes()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("cutcut.recorder.native.os.name", "nt")
    monkeypatch.setattr("cutcut.recorder.native.subprocess.run", fake_taskkill_ok)

    client1 = NativeCaptureClient(
        RecorderConfig(capture_exe_path=str(fake_exe)),
        RenderConfig(),
        popen_factory=lambda *_, **__: proc1,
        inspect_ffmpeg_fn=lambda _: ff_ok,
        windows_build=26300,
        startup_timeout_sec=0.05,
    )
    client1.connect()
    client1.set_record_directory(tmp_path)
    with pytest.raises(TimeoutError):
        client1.start_record()

    assert taskkill_cmds == [["taskkill", "/PID", "54321", "/T", "/F"]]
    assert proc1.wait_calls >= 1
    assert proc1.stdin.closed and proc1.stdout.closed and proc1.stderr.closed

    # 2. If taskkill fails, fallback calls terminate() -> kill() and still closes pipes.
    proc2 = HangingProc(pid=65432, fail_first_wait=True)
    monkeypatch.setattr(
        "cutcut.recorder.native.subprocess.run",
        lambda *_, **__: SimpleNamespace(returncode=128),
    )
    client2 = NativeCaptureClient(
        RecorderConfig(capture_exe_path=str(fake_exe)),
        RenderConfig(),
        popen_factory=lambda *_, **__: proc2,
        inspect_ffmpeg_fn=lambda _: ff_ok,
        windows_build=26300,
        startup_timeout_sec=0.05,
    )
    client2.connect()
    client2.set_record_directory(tmp_path)
    with pytest.raises(TimeoutError):
        client2.start_record()

    assert proc2.terminated is True
    assert proc2.killed is True
    assert proc2.stdin.closed and proc2.stdout.closed and proc2.stderr.closed


def test_cs2_spawned_proc_terminated_when_netcon_connect_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = detect_highlights(build_sample_match(), players_filter=["Fxci"])
    demo = tmp_path / "demo.dem"
    demo.touch()
    plan.demo_path = str(demo)
    fake_cs2 = tmp_path / "cs2.exe"
    fake_cs2.write_bytes(b"MZ")

    spawned_proc = Mock()
    spawned_proc.pid = 7777
    spawned_proc.poll.return_value = None

    monkeypatch.setattr("cutcut.recorder.cs2_obs._is_port_open", lambda *_, **__: False)
    monkeypatch.setattr("cutcut.recorder.cs2_obs.subprocess.Popen", lambda _: spawned_proc)

    netcon = Mock(spec=CS2NetconClient)
    netcon.connect.side_effect = TimeoutError("netcon timed out")
    obs = MockOBSClient(tmp_path)

    recorder = CS2OBSRecorder(
        CS2Config(
            exe_path=str(fake_cs2),
            csgo_dir=str(tmp_path),
            auto_launch=True,
            quit_after_record=True,
        ),
        OBSConfig(),
        netcon_factory=lambda: netcon,
        obs_factory=lambda: obs,
    )

    with pytest.raises(TimeoutError, match="netcon timed out"):
        recorder.record_plan(plan, tmp_path / "out")

    netcon.query.assert_not_called()
    spawned_proc.terminate.assert_called_once()
    spawned_proc.wait.assert_called()
    assert obs.target_process == (7777, "cs2.exe")
    assert obs.events[-1] == "close"
    netcon.close.assert_called_once()


def test_recording_primary_exception_not_masked_by_stop_record_error(tmp_path: Path) -> None:
    plan = detect_highlights(build_sample_match(), players_filter=["Fxci"])
    demo = tmp_path / "demo.dem"
    demo.touch()
    plan.demo_path = str(demo)
    seek = plan.selected_clips[0].start_tick

    # 1. Primary wait_for_tick failure propagates even when obs.stop_record() also fails.
    obs = MockOBSClient(tmp_path)
    obs.stop_record = Mock(side_effect=RuntimeError("OBS stop failed"))  # type: ignore[method-assign]
    netcon = Mock(spec=CS2NetconClient)
    netcon.get_current_tick.side_effect = [1, 2, seek, seek + 10]
    netcon.wait_for_tick.side_effect = ConnectionResetError("CS2 netcon dropped")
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
    with pytest.raises(ConnectionResetError, match="CS2 netcon dropped"):
        recorder.record_plan(plan, tmp_path)
    obs.stop_record.assert_called_once()

    # 2. When no primary exception occurred, obs.stop_record() errors still propagate.
    obs2 = MockOBSClient(tmp_path)
    obs2.stop_record = Mock(side_effect=RuntimeError("OBS stop failed"))  # type: ignore[method-assign]
    netcon2 = Mock(spec=CS2NetconClient)
    netcon2.get_current_tick.side_effect = [1, 2, seek, seek + 10]
    netcon2.wait_for_tick.return_value = plan.selected_clips[0].end_tick
    recorder2 = CS2OBSRecorder(
        CS2Config(
            csgo_dir=str(tmp_path),
            auto_launch=False,
            hide_demoui=False,
            demo_load_wait_sec=0,
            seek_wait_sec=0,
            seek_buffer_sec=0,
        ),
        OBSConfig(),
        netcon_factory=lambda: netcon2,
        obs_factory=lambda: obs2,
    )
    with pytest.raises(RuntimeError, match="OBS stop failed"):
        recorder2.record_plan(plan, tmp_path)


def test_relocate_recording_cross_drive_copy_and_rollback_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "src_drive"
    dst_dir = tmp_path / "dst_drive"
    src_dir.mkdir()
    dst_dir.mkdir()
    source = src_dir / "obs_raw.mp4"
    source.write_bytes(b"mp4-content")

    recorder = CS2OBSRecorder(CS2Config(), OBSConfig())
    monkeypatch.setattr("cutcut.recorder.cs2_obs._same_drive", lambda _s, _d: False)

    # 1. Copy failure cleans up partial temp file and restores source from staged name.
    def fail_copy(_src: Path, dst: Path) -> None:
        Path(dst).write_bytes(b"partial")
        raise OSError("No space left on device")

    with monkeypatch.context() as mp:
        mp.setattr("cutcut.recorder.cs2_obs.shutil.copy2", fail_copy)
        result_fail = recorder._relocate_recording(
            str(source), dst_dir, "clip01", timeout_sec=0.0, poll_interval_sec=0.01
        )
    assert result_fail == str(source)
    assert source.exists() and source.read_bytes() == b"mp4-content"
    assert not (src_dir / ".obs_raw.mp4.cutcut_moving").exists()
    assert not (dst_dir / ".clip01.mp4.part").exists()
    assert not (dst_dir / "clip01.mp4").exists()

    # 2. Successful cross-drive copy atomically lands destination and removes source.
    result_ok = recorder._relocate_recording(
        str(source), dst_dir, "clip01", timeout_sec=1.0, poll_interval_sec=0.01
    )
    expected_dest = dst_dir / "clip01.mp4"
    assert result_ok == str(expected_dest)
    assert expected_dest.read_bytes() == b"mp4-content"
    assert not source.exists()
    assert not (src_dir / ".obs_raw.mp4.cutcut_moving").exists()
    assert not (dst_dir / ".clip01.mp4.part").exists()


def test_native_capture_terminate_skips_closing_pipe_when_reader_still_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = tmp_path / "cutcut-capture.exe"
    fake_exe.write_bytes(b"MZ")
    ff_ok = FFmpegDiagnostics(available=True, ffmpeg_path="ffmpeg.exe", encoders=["libx264"])

    release = threading.Event()

    class StuckPipe:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.close_calls = 0
            self.closed_while_blocked = False
            self._blocked = False

        def __iter__(self):
            self._blocked = True
            self.started.set()
            release.wait(timeout=5.0)
            self._blocked = False
            return iter(())

        def close(self) -> None:
            self.close_calls += 1
            if self._blocked:
                self.closed_while_blocked = True

    class StdinPipe:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class StuckPipesProc:
        def __init__(self) -> None:
            self.pid = True  # bool must not be treated as an int PID for taskkill
            self.returncode: int | None = None
            self.stdin = StdinPipe()
            self.stdout = StuckPipe()
            self.stderr = StuckPipe()

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.returncode = 1

        def kill(self) -> None:
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            return 1

    taskkill_calls: list[list[str]] = []
    monkeypatch.setattr("cutcut.recorder.native.os.name", "nt")
    monkeypatch.setattr(
        "cutcut.recorder.native.subprocess.run",
        lambda cmd, **_: (taskkill_calls.append(cmd), SimpleNamespace(returncode=0))[1],
    )

    client = NativeCaptureClient(
        RecorderConfig(capture_exe_path=str(fake_exe)),
        RenderConfig(),
        inspect_ffmpeg_fn=lambda _: ff_ok,
        windows_build=26300,
    )
    proc = StuckPipesProc()
    client._proc = proc
    client._start_pipe_readers(proc)
    assert proc.stdout.started.wait(timeout=1.0)
    assert proc.stderr.started.wait(timeout=1.0)

    try:
        started_at = time.monotonic()
        client._terminate_proc()
        elapsed = time.monotonic() - started_at

        assert elapsed < 3.0
        assert taskkill_calls == []
        assert proc.stdin.closed is True
        assert proc.stdout.close_calls == 0
        assert proc.stderr.close_calls == 0
        assert proc.stdout.closed_while_blocked is False
        assert proc.stderr.closed_while_blocked is False
    finally:
        release.set()


def test_obs_set_record_directory_and_backward_compat(tmp_path: Path) -> None:
    assert OBSRecorderClient.backend_label == "OBS"
    assert NativeCaptureClient.backend_label == "NATIVE"
    assert OBSClientProtocol is CaptureClientProtocol
    assert CS2NetconClient().connected is False

    custom_dir = tmp_path / "obs_configured"
    explicit_dir = tmp_path / "explicit_out"

    # OBSRecorderClient.set_record_directory always honors its explicit directory argument.
    raw_client = Mock()
    obs_client = OBSRecorderClient(OBSConfig(recording_dir=str(custom_dir)))
    obs_client._client = raw_client
    obs_client.set_record_directory(explicit_dir)
    raw_client.set_record_directory.assert_called_once_with(str(explicit_dir.resolve()))
    assert explicit_dir.is_dir()

    # CS2OBSRecorder respects use_obs_recording_dir=True vs False and supports legacy 7-method OBS.
    csgo_dir = tmp_path / "csgo"
    csgo_dir.mkdir()
    demo = tmp_path / "external" / "demo.dem"
    demo.parent.mkdir()
    demo.write_bytes(b"HL2DEMO")
    match = build_sample_match()
    match.demo_path = str(demo)
    plan = detect_highlights(match, players_filter=["Fxci"])
    plan.clips = plan.clips[:1]

    class LegacySevenMethodClient:
        def __init__(self) -> None:
            self.dirs: list[Path] = []

        def connect(self) -> None:
            pass

        def close(self) -> None:
            pass

        def prepare_capture(self) -> None:
            pass

        def set_record_directory(self, directory: str | Path) -> None:
            self.dirs.append(Path(directory))

        def is_recording(self) -> bool:
            return False

        def start_record(self) -> None:
            pass

        def stop_record(self) -> str:
            out = self.dirs[-1] / "raw.mp4"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"mp4")
            return str(out)

    for use_obs_dir, expected_dir in ((True, custom_dir), (False, explicit_dir)):
        legacy = LegacySevenMethodClient()
        fake_sock = FakeNetconSocket()
        rec = CS2OBSRecorder(
            CS2Config(
                csgo_dir=str(csgo_dir),
                auto_launch=False,
                demo_load_wait_sec=0.0,
                demo_ready_timeout_sec=2.0,
                seek_wait_sec=0.0,
                seek_buffer_sec=2.0,
                tick_poll_interval_sec=0.05,
            ),
            OBSConfig(recording_dir=str(custom_dir)),
            netcon_factory=lambda sock=fake_sock: InMemoryCS2NetconClient(sock),
            obs_factory=lambda client=legacy: client,  # type: ignore[arg-type, return-value]
            use_obs_recording_dir=use_obs_dir,
        )
        rec.record_plan(plan, explicit_dir, force=True)
        assert legacy.dirs == [expected_dir]

    # Dry-run never instantiates obs_factory.
    factory_called = False

    def exploding_factory() -> CaptureClientProtocol:
        nonlocal factory_called
        factory_called = True
        raise AssertionError("obs_factory must not be called during dry_run")

    dry_rec = CS2OBSRecorder(
        CS2Config(),
        OBSConfig(),
        obs_factory=exploding_factory,
    )
    dry_rec.record_plan(plan, tmp_path / "dry_no_factory", dry_run=True)
    assert factory_called is False
