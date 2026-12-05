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

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.current_tick: int = 0
        self.playing: bool = False
        self.closed: bool = False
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
            if cmd.startswith("demo_gototick "):
                self.current_tick = int(cmd.split()[1])
            elif cmd == "demo_resume":
                self.playing = True
            elif cmd == "demo_pause":
                self.playing = False
            elif cmd == "demo_info":
                if self.playing:
                    self.current_tick += 800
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

    fake_sock = FakeNetconSocket()
    obs_mock = MockOBSClient(tmp_path / "obs_raw")

    cs2_cfg = CS2Config(
        csgo_dir=str(csgo_dir),
        auto_launch=False,
        demo_load_wait_sec=0.0,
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

    # Verify both clips recorded, relocated, and have exact 2.0s seek buffer trim
    for clip in updated.clips:
        assert clip.recorded_path is not None
        assert Path(clip.recorded_path).exists()
        assert Path(clip.recorded_path).name == f"{clip.clip_id}.mp4"
        assert clip.trim_start_sec == 2.0

    # Verify CS2 netcon command sequence
    assert any(c.startswith('playdemo "_cutcut_active.dem"') for c in fake_sock.commands)
    assert "spec_show_xray 0" in fake_sock.commands
    assert sum(1 for c in fake_sock.commands if c.startswith("demo_gototick ")) == 2
    assert sum(1 for c in fake_sock.commands if c == 'spec_player "Fxci"') == 2
    assert obs_mock.events.count("start:1") == 1
    assert obs_mock.events.count("stop:2") == 1


def test_cs2_obs_recorder_dry_run_creates_script(tmp_path: Path) -> None:
    match = build_sample_match()
    plan = detect_highlights(match, players_filter=["Fxci"])

    recorder = CS2OBSRecorder(CS2Config(), OBSConfig())
    out_dir = tmp_path / "dry_raw"
    updated = recorder.record_plan(plan, out_dir, dry_run=True)

    script = out_dir / "recording_dry_run.txt"
    assert script.exists()
    content = script.read_text(encoding="utf-8")
    assert "CS2> demo_gototick" in content
    assert "OBS> StartRecord" in content
    assert all(c.recorded_path is not None for c in updated.selected_clips)
