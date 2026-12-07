"""Integration tests for CS2NetconClient and CS2OBSRecorder using an in-memory socket double."""

from __future__ import annotations

from collections import deque
from pathlib import Path

from cutcut.config import CS2Config, OBSConfig
from cutcut.demo.detector import detect_highlights
from cutcut.recorder.cs2_obs import CS2OBSRecorder
from cutcut.recorder.netcon import CS2NetconClient, parse_tick_from_console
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
            elif cmd == "demo_info":
                if self._load_polls_remaining > 0:
                    self._load_polls_remaining -= 1
                    reply = "Loading demo...\n"
                else:
                    if self.playing:
                        self.current_tick = max(self.current_tick, 64) + 800
                    reply = f"Currently playing sample.dem at tick {self.current_tick} / 26880\n"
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

    # Verify both clips recorded and relocated
    for clip in updated.clips:
        assert clip.recorded_path is not None
        assert Path(clip.recorded_path).exists()
        assert Path(clip.recorded_path).name == f"{clip.clip_id}.mp4"
        assert clip.trim_start_sec >= 0.0

    # Verify CS2 setup & Source 2 POV lock command sequence
    assert any(c.startswith('playdemo "_cutcut_active.dem"') for c in fake_sock.commands)
    assert "spec_autodirector 0" in fake_sock.commands
    assert "spec_show_xray 0" in fake_sock.commands
    assert "demoui false" in fake_sock.commands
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

    assert obs_mock.events.count("start:1") == 1
    assert obs_mock.events.count("stop:2") == 1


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
    assert all(c.recorded_path is not None for c in updated.selected_clips)
