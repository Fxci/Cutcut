"""CS2 (-netconport) + OBS Studio (obs-websocket v5) automated clip recorder."""

from __future__ import annotations

import contextlib
import logging
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from cutcut.config import CS2Config, OBSConfig
from cutcut.models import HighlightClip, TimelinePlan
from cutcut.recorder.base import CaptureClientProtocol, RecorderBackend
from cutcut.recorder.netcon import CS2NetconClient
from cutcut.recorder.obs import OBSRecorderClient

logger = logging.getLogger(__name__)

STAGED_DEMO_NAME = "_cutcut_active.dem"
STEAMID64_BASE = 76561197960265728
DEFAULT_RELOCATE_TIMEOUT_SEC = 10.0
DEFAULT_RELOCATE_POLL_SEC = 0.2
# CS2 Source 2 `demo_gototick` can land a few ticks off the requested tick (packet alignment).
DEFAULT_SEEK_TOLERANCE_TICKS = 32
# Third-party platform demos (e.g. 5E) can embed replicated grenade preview/trail convars.
_GRENADE_CLEANUP_COMMANDS = (
    "sv_grenade_trajectory_time_spectator 0",
    "sv_grenade_trajectory_prac_pipreview 0",
    "sv_grenade_trajectory_prac_trailtime 0",
)


def _clip_filename_stem(index: int) -> str:
    return f"clip{index:02d}"


def _clip_is_already_recorded(clip: HighlightClip) -> bool:
    """Return True if clip already has a non-empty recorded file for its current tick range."""
    if not clip.recorded_path:
        return False
    rec_path = Path(clip.recorded_path)
    try:
        if not rec_path.is_file() or rec_path.stat().st_size <= 0:
            return False
    except OSError:
        return False
    if clip.recorded_tick_range is not None:
        return tuple(clip.recorded_tick_range) == (clip.start_tick, clip.end_tick)
    return True


def _is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def _sanitize_console_arg(value: str) -> str:
    return value.replace('"', "").replace(";", "").replace("\n", "").replace("\r", "").strip()


def _same_drive(src: Path, dest: Path) -> bool:
    return src.resolve().anchor == dest.resolve().anchor


def _steamid64_to_accountid(steamid: str) -> str:
    try:
        sid = int(steamid)
        if sid > STEAMID64_BASE:
            return str(sid - STEAMID64_BASE)
    except (TypeError, ValueError):
        pass
    return steamid


class CS2OBSRecorder(RecorderBackend):
    """Controls CS2 demo playback via TCP netcon and records clips with a capture backend."""

    def __init__(
        self,
        cs2_config: CS2Config,
        obs_config: OBSConfig,
        *,
        netcon_factory: Callable[[], CS2NetconClient] | None = None,
        obs_factory: Callable[[], CaptureClientProtocol] | None = None,
        on_clip_progress: Callable[[int, int, HighlightClip, str], None] | None = None,
        backend_label: str | None = None,
        use_obs_recording_dir: bool = True,
    ) -> None:
        self.cs2_config = cs2_config
        self.obs_config = obs_config
        self._netcon_factory = netcon_factory or (
            lambda: CS2NetconClient(
                host=cs2_config.netcon_host,
                port=cs2_config.netcon_port,
            )
        )
        self._obs_factory = obs_factory or (lambda: OBSRecorderClient(obs_config))
        self._on_clip_progress = on_clip_progress
        self._backend_label = backend_label
        self._use_obs_recording_dir = use_obs_recording_dir
        self._cs2_proc: subprocess.Popen[bytes] | None = None

    def build_launch_command(self, exe_path: str | Path | None = None) -> list[str]:
        """Build full `cs2.exe` launch arguments including region flag and `-netconport`."""
        exe = str(exe_path if exe_path is not None else self.cs2_config.exe_path)
        args = list(self.cs2_config.launch_args)

        lower_args = {a.lower() for a in args}
        if self.cs2_config.region == "perfectworld":
            if "-perfectworld" not in lower_args and "-worldwide" not in lower_args:
                args.append("-perfectworld")
        elif (
            self.cs2_config.region == "worldwide"
            and "-worldwide" not in lower_args
            and "-perfectworld" not in lower_args
        ):
            args.append("-worldwide")

        if "-netconport" not in lower_args:
            args.extend(["-netconport", str(self.cs2_config.netcon_port)])

        return [exe, *args]

    def build_setup_commands(self, demo_play_arg: str) -> list[str]:
        """Return console commands executed to load a demo and configure clean playback."""
        # The UI reads its initial mode on playdemo. "demoui false" cycles modes.
        cmds = ["demo_ui_mode 0"] if self.cs2_config.hide_demoui else []
        cmds.append(f'playdemo "{demo_play_arg}"')
        cmds.append("snd_mute_losefocus 0")
        cmds.append("gameinstructor_enable 0")
        cmds.append("cl_autohelp 0")
        cmds.extend(_GRENADE_CLEANUP_COMMANDS)
        if self.cs2_config.hide_demoui:
            cmds.append("cl_spec_show_bindings 0")
        if self.cs2_config.disable_autodirector:
            cmds.append("spec_autodirector 0")
        if self.cs2_config.disable_xray:
            cmds.append("spec_show_xray 0")
        if self.cs2_config.hide_hud:
            cmds.append("cl_draw_only_deathnotices 1")
        else:
            cmds.append("cl_draw_only_deathnotices 0")
        if self.cs2_config.mute_chat:
            cmds.append("tv_nochat 1")
        if self.cs2_config.spec_mode == 1:
            cmds.append("crosshair 1")
        cmds.extend(self.cs2_config.extra_console_commands)
        return cmds

    def build_pov_commands(self, clip: HighlightClip) -> list[str]:
        """Build CS2 Source 2 spectator commands that reliably lock first-person POV.

        In CS2, `spec_mode 1` (In-Eye / First-Person) must be issued BEFORE `spec_player`
        so the camera exits free-roam/fixed mode and focuses on the target player.
        """
        safe_name = _sanitize_console_arg(clip.player_name)
        account_id = _steamid64_to_accountid(clip.player_steamid)
        slot_val = clip.player_slot if clip.player_slot is not None else 1

        spec_cmd = self.cs2_config.spec_command_template.format(
            player_name=safe_name,
            player_steamid=clip.player_steamid,
            player_accountid=account_id,
            player_slot=slot_val,
        )
        cmds: list[str] = []
        if self.cs2_config.disable_autodirector:
            cmds.append("spec_autodirector 0")
        cmds.append(f"spec_mode {self.cs2_config.spec_mode}")
        cmds.append(spec_cmd)
        cmds.append(f"spec_mode {self.cs2_config.spec_mode}")
        return cmds

    def build_clip_commands(self, clip: HighlightClip, tickrate: float) -> tuple[int, list[str]]:
        """Compute seek tick and CS2 commands needed to frame a single highlight clip."""
        buffer_ticks = round(self.cs2_config.seek_buffer_sec * tickrate)
        seek_tick = max(0, clip.start_tick - buffer_ticks)
        commands = [
            "demo_pause",
            f"demo_gototick {seek_tick}",
            "demo_resume",
            *self.build_pov_commands(clip),
        ]
        return seek_tick, commands

    def _stage_demo_if_needed(self, demo_path: Path) -> tuple[str, Path | None]:
        """Stage external `.dem` files into CS2's `game/csgo/` dir for reliable `playdemo`."""
        csgo_dir = Path(self.cs2_config.csgo_dir)
        if not csgo_dir.exists():
            return str(demo_path), None

        resolved_demo = demo_path.resolve()
        resolved_csgo = csgo_dir.resolve()
        try:
            rel = resolved_demo.relative_to(resolved_csgo)
            if rel.as_posix().isascii() and " " not in rel.as_posix():
                return rel.as_posix(), None
        except ValueError:
            pass

        staged_path = resolved_csgo / STAGED_DEMO_NAME
        shutil.copy2(resolved_demo, staged_path)
        return STAGED_DEMO_NAME, staged_path

    def _ensure_cs2_running(self) -> None:
        self._cs2_proc = None
        if not self.cs2_config.auto_launch:
            return

        if _is_port_open(self.cs2_config.netcon_host, self.cs2_config.netcon_port):
            logger.info(
                "Attached to existing CS2 netcon on %s:%s",
                self.cs2_config.netcon_host,
                self.cs2_config.netcon_port,
            )
            return

        exe = Path(self.cs2_config.exe_path)
        if not exe.exists():
            raise FileNotFoundError(
                f"CS2 executable not found at: {exe}\n"
                "Please update [cs2].exe_path in cutcut.toml."
            )

        cmd = self.build_launch_command(exe)
        logger.info("Launching CS2: %s", " ".join(cmd))
        self._cs2_proc = subprocess.Popen(cmd)

    def _terminate_cs2_proc(self) -> None:
        proc = self._cs2_proc
        if proc is None:
            return
        if proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except Exception:
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=5.0)

    def _record_single_clip(
        self,
        *,
        plan: TimelinePlan,
        clip: HighlightClip,
        idx: int,
        total: int,
        clip_pos: int,
        demo_play_arg: str,
        out_dir: Path,
        netcon: CS2NetconClient,
        obs: CaptureClientProtocol,
        on_clip_saved: Callable[[TimelinePlan, HighlightClip], None] | None,
    ) -> bool:
        """Seek, lock POV, record, and relocate a single clip. Return if demo stays active."""
        self._notify(idx, total, clip, "seeking")
        seek_tick, _ = self.build_clip_commands(clip, plan.tickrate)
        pov_cmds = self.build_pov_commands(clip)

        netcon.send("demo_pause")
        time.sleep(0.1)
        netcon.send(f"demo_gototick {seek_tick}")
        if self.cs2_config.seek_wait_sec > 0:
            time.sleep(self.cs2_config.seek_wait_sec)
        seek_tol = min(
            max(DEFAULT_SEEK_TOLERANCE_TICKS, round(0.5 * plan.tickrate)),
            max(0, clip.end_tick - seek_tick - 2),
        )
        landed_tick = self._wait_for_seek(
            netcon,
            seek_tick,
            demo_name=demo_play_arg,
            tolerance_ticks=seek_tol,
        )

        # Resume briefly so Source 2 ticks a few frames before locking POV
        netcon.send("demo_resume")
        if self.cs2_config.seek_wait_sec > 0:
            time.sleep(0.25)

        for cmd in pov_cmds:
            netcon.send(cmd)
            time.sleep(0.08)

        # Re-disable replicated grenade preview/trail convars in case seek reloaded them.
        for cmd in _GRENADE_CLEANUP_COMMANDS:
            netcon.send(cmd)

        if self.cs2_config.seek_wait_sec > 0:
            time.sleep(0.2)

        actual_start_tick = None
        for attempt in range(4):
            actual_start_tick = netcon.get_current_tick(demo_name=demo_play_arg)
            if actual_start_tick is not None and landed_tick < actual_start_tick:
                break
            if attempt < 3:
                time.sleep(self.cs2_config.tick_poll_interval_sec)
        if actual_start_tick is None or not landed_tick < actual_start_tick < clip.end_tick:
            raise RuntimeError(
                f"CS2 恢复播放失败，取消录制 {clip.clip_id}，tick={actual_start_tick}"
            )

        clip_stem = _clip_filename_stem(clip_pos)
        set_stem = getattr(obs, "set_next_output_stem", None)
        if callable(set_stem):
            set_stem(clip_stem)

        self._notify(idx, total, clip, "recording")
        obs.start_record()

        expected_sec = max(
            0.5,
            (clip.end_tick - actual_start_tick) / max(plan.tickrate, 1.0),
        )
        demo_active = True
        primary_exc: BaseException | None = None
        raw_path = ""
        try:
            reached_tick = netcon.wait_for_tick(
                clip.end_tick,
                fallback_duration_sec=expected_sec,
                poll_interval_sec=self.cs2_config.tick_poll_interval_sec,
                demo_name=demo_play_arg,
            )
            if reached_tick is not None and reached_tick < clip.end_tick:
                # Final-round guard: demo may have already finished back to lobby.
                if netcon.get_current_tick(demo_name=demo_play_arg) is None:
                    demo_active = False
                else:
                    netcon.send("demo_pause")
            else:
                netcon.send("demo_pause")
        except BaseException as exc:
            primary_exc = exc
            raise
        finally:
            if primary_exc is not None:
                try:
                    obs.stop_record()
                except Exception as stop_exc:
                    logger.warning("录制异常收尾时停录失败（已保留主异常）: %s", stop_exc)
            else:
                raw_path = obs.stop_record()

        clip.recorded_path = self._relocate_recording(raw_path, out_dir, clip_stem)
        clip.trim_start_sec = round(
            max(0.0, (clip.start_tick - actual_start_tick) / max(plan.tickrate, 1.0)),
            3,
        )
        clip.recorded_tick_range = (clip.start_tick, clip.end_tick)
        if on_clip_saved is not None:
            on_clip_saved(plan, clip)
        self._notify(idx, total, clip, "done")
        return demo_active

    def _wait_for_demo_loaded(self, netcon: CS2NetconClient, demo_name: str) -> None:
        """Require advancing ticks from this demo, even after a slow cold launch."""
        cfg = self.cs2_config
        deadline = time.monotonic() + cfg.demo_ready_timeout_sec
        previous = 0
        while time.monotonic() < deadline:
            tick = netcon.get_current_tick(demo_name=demo_name)
            if tick is not None:
                # The loading screen can persist after the first positive tick.
                if 0 < previous < tick:
                    time.sleep(min(3.0, cfg.demo_load_wait_sec))
                    return
                previous = tick
            time.sleep(cfg.tick_poll_interval_sec)
        raise TimeoutError(f"CS2 demo 未就绪，未检测到连续推进的 tick: {demo_name}")

    def _wait_for_seek(
        self,
        netcon: CS2NetconClient,
        seek_tick: int,
        *,
        demo_name: str | None = None,
        tolerance_ticks: int = DEFAULT_SEEK_TOLERANCE_TICKS,
    ) -> int:
        """A paused seek may span several full-packet updates and land a few ticks off target."""
        deadline = time.monotonic() + self.cs2_config.demo_ready_timeout_sec
        tol = max(0, tolerance_ticks)
        tick = None
        while time.monotonic() < deadline:
            tick = netcon.get_current_tick(demo_name=demo_name)
            if tick is not None and abs(tick - seek_tick) <= tol:
                return tick
            time.sleep(self.cs2_config.tick_poll_interval_sec)
        raise TimeoutError(f"CS2 跳转未完成，目标 tick {seek_tick}，实际 {tick}")

    def record_plan(
        self,
        plan: TimelinePlan,
        output_dir: str | Path,
        *,
        dry_run: bool = False,
        force: bool = False,
        on_clip_saved: Callable[[TimelinePlan, HighlightClip], None] | None = None,
    ) -> TimelinePlan:
        indexed_selected = [
            (pos, clip) for pos, clip in enumerate(plan.clips, start=1) if clip.selected
        ]
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        if not indexed_selected:
            return plan

        if dry_run:
            return self._dry_run(plan, indexed_selected, out_dir)

        total = len(indexed_selected)
        pending: list[tuple[int, int, HighlightClip]] = []
        for idx, (clip_pos, clip) in enumerate(indexed_selected, start=1):
            if not force and _clip_is_already_recorded(clip):
                self._notify(idx, total, clip, "skipped")
                continue
            pending.append((idx, clip_pos, clip))

        # Incremental skip: if every selected clip is already recorded, skip launching CS2.
        if not pending:
            return plan

        demo_path = Path(plan.demo_path)
        if not demo_path.exists():
            raise FileNotFoundError(f"Demo file not found: {demo_path}")

        staged_cleanup: Path | None = None
        demo_requested = False
        netcon_connected = False
        self._cs2_proc = None
        netcon = self._netcon_factory()
        obs = self._obs_factory()

        try:
            obs.connect()
            label = self._backend_label or getattr(obs, "backend_label", "OBS")
            if obs.is_recording():
                busy_name = "OBS" if label == "OBS" else "原生录屏"
                raise RuntimeError(f"{busy_name} 正在录制，请先结束当前录制。")
            obs.prepare_capture()

            target_rec_dir = (
                Path(self.obs_config.recording_dir)
                if self._use_obs_recording_dir and self.obs_config.recording_dir
                else out_dir
            )
            obs.set_record_directory(target_rec_dir)

            demo_play_arg, staged_cleanup = self._stage_demo_if_needed(demo_path)
            self._ensure_cs2_running()
            set_target = getattr(obs, "set_target_process", None)
            if callable(set_target):
                set_target(
                    pid=self._cs2_proc.pid if self._cs2_proc is not None else None,
                    process_name="cs2.exe",
                )
            netcon.connect(retry_timeout_sec=self.cs2_config.netcon_connect_timeout_sec)
            netcon_connected = True

            def _load_demo() -> None:
                nonlocal demo_requested
                for cmd in self.build_setup_commands(demo_play_arg):
                    netcon.send(cmd)
                    if cmd.startswith("playdemo "):
                        demo_requested = True
                        self._wait_for_demo_loaded(netcon, demo_play_arg)
                    time.sleep(0.05)

            _load_demo()
            demo_active = True

            for idx, clip_pos, clip in pending:
                if not demo_active:
                    _load_demo()
                    demo_active = True
                demo_active = self._record_single_clip(
                    plan=plan,
                    clip=clip,
                    idx=idx,
                    total=total,
                    clip_pos=clip_pos,
                    demo_play_arg=demo_play_arg,
                    out_dir=out_dir,
                    netcon=netcon,
                    obs=obs,
                    on_clip_saved=on_clip_saved,
                )

        finally:
            with contextlib.suppress(Exception):
                obs.close()
            if self.cs2_config.quit_after_record and (
                demo_requested or self._cs2_proc is not None
            ):
                cs2_exited = False
                if netcon_connected:
                    try:
                        # Closing immediately after send can discard quit on a busy netcon.
                        netcon.query("quit", wait_sec=1.0)
                        if self._cs2_proc is not None:
                            self._cs2_proc.wait(timeout=10)
                            cs2_exited = True
                    except subprocess.TimeoutExpired:
                        logger.warning("已发送退出命令，CS2 在 10 秒后仍在运行，强制结束进程")
                    except (OSError, RuntimeError) as exc:
                        logger.warning("CS2 退出命令发送失败: %s", exc)
                if not cs2_exited:
                    self._terminate_cs2_proc()
            self._cs2_proc = None
            with contextlib.suppress(Exception):
                netcon.close()
            if staged_cleanup is not None and staged_cleanup.exists():
                with contextlib.suppress(OSError):
                    staged_cleanup.unlink()

        return plan

    def _dry_run(
        self,
        plan: TimelinePlan,
        indexed_selected: list[tuple[int, HighlightClip]],
        out_dir: Path,
    ) -> TimelinePlan:
        """Simulate recording without CS2/OBS, writing a human-readable script."""
        launch_preview = " ".join(self.build_launch_command())
        lines: list[str] = [
            "# Cutcut Dry-Run Recording Script",
            f"# Demo: {plan.demo_path} (map={plan.map_name}, tickrate={plan.tickrate})",
            f"# Launch: {launch_preview}",
            "",
            "## Setup Commands",
        ]
        for cmd in self.build_setup_commands(Path(plan.demo_path).name):
            lines.append(f"CS2> {cmd}")
        lines.append("")

        label = self._backend_label or "OBS"
        total = len(indexed_selected)
        for idx, (clip_pos, clip) in enumerate(indexed_selected, start=1):
            seek_tick, clip_cmds = self.build_clip_commands(clip, plan.tickrate)
            trim_sec = round(max(0.0, (clip.start_tick - seek_tick) / max(plan.tickrate, 1.0)), 3)
            lines.append(
                f"## Clip {idx}/{total}: {clip.title} "
                f"(ticks {clip.start_tick}..{clip.end_tick}, {clip.duration_sec}s)"
            )
            for cmd in clip_cmds:
                lines.append(f"CS2> {cmd}")
            lines.append(f"{label}> StartRecord")
            est_sec = clip.duration_sec + trim_sec
            lines.append(f"WAIT> until tick >= {clip.end_tick} (~{est_sec:.2f}s)")
            lines.append("CS2> demo_pause")
            lines.append(f"{label}> StopRecord")
            lines.append("")

            clip.recorded_path = str(out_dir / f"{_clip_filename_stem(clip_pos)}.mp4")
            clip.trim_start_sec = trim_sec
            self._notify(idx, total, clip, "dry-run")

        if self.cs2_config.quit_after_record:
            lines.append("CS2> quit")
        script_path = out_dir / "recording_dry_run.txt"
        script_path.write_text("\n".join(lines), encoding="utf-8")
        return plan

    def _relocate_recording(
        self,
        raw_path: str,
        out_dir: Path,
        target_stem: str,
        *,
        timeout_sec: float = DEFAULT_RELOCATE_TIMEOUT_SEC,
        poll_interval_sec: float = DEFAULT_RELOCATE_POLL_SEC,
    ) -> str:
        if not raw_path:
            return str(out_dir / f"{target_stem}.mp4")
        src = Path(raw_path)
        if not src.exists():
            return raw_path
        dest = out_dir / f"{target_stem}{src.suffix or '.mp4'}"
        if src.resolve() == dest.resolve():
            return str(dest)

        # OBS hybrid MP4 finalization often keeps the file locked briefly after StopRecord.
        # Retry until the handle closes so re-records reliably overwrite clipNN.mp4.
        same_anchor = _same_drive(src, dest)
        deadline = time.monotonic() + max(0.0, timeout_sec)
        last_err: OSError | None = None
        while True:
            try:
                if same_anchor:
                    src.replace(dest)
                else:
                    # Atomic same-drive rename verifies OBS closed src before copying across drives.
                    staged = src.with_name(f".{src.name}.cutcut_moving")
                    src.replace(staged)
                    tmp_dest = dest.with_name(f".{dest.name}.part")
                    try:
                        shutil.copy2(staged, tmp_dest)
                        tmp_dest.replace(dest)
                    except OSError:
                        with contextlib.suppress(OSError):
                            tmp_dest.unlink()
                        with contextlib.suppress(OSError):
                            staged.replace(src)
                        raise
                    staged.unlink()
                return str(dest)
            except OSError as exc:
                last_err = exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(max(poll_interval_sec, 0.01), remaining))

        logger.warning(
            "无法将录屏重命名为 %s（%s），保留原路径: %s",
            dest,
            last_err,
            src,
        )
        return str(src)

    def _notify(self, index: int, total: int, clip: HighlightClip, stage: str) -> None:
        if self._on_clip_progress is not None:
            self._on_clip_progress(index, total, clip, stage)
