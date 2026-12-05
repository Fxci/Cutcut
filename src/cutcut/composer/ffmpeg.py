"""FFmpeg + NVIDIA NVENC highlight trimmer and native compilation exporter."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from cutcut.config import RenderConfig
from cutcut.models import HighlightClip, TimelinePlan

RunnerFn = Callable[[list[str]], subprocess.CompletedProcess[str]]


@dataclass
class FFmpegDiagnostics:
    """Result of probing the local FFmpeg installation and GPU encoders."""

    available: bool
    ffmpeg_path: str | None = None
    version_line: str = ""
    encoders: list[str] = field(default_factory=list)

    @property
    def has_nvenc(self) -> bool:
        return any(enc.endswith("_nvenc") for enc in self.encoders)


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def inspect_ffmpeg(
    ffmpeg_path: str = "ffmpeg",
    *,
    runner: RunnerFn = _default_runner,
) -> FFmpegDiagnostics:
    """Check whether FFmpeg is reachable and which GPU encoders it supports."""
    resolved = shutil.which(ffmpeg_path)
    if resolved is None and Path(ffmpeg_path).exists():
        resolved = str(Path(ffmpeg_path).resolve())
    if resolved is None:
        return FFmpegDiagnostics(available=False)

    ver_proc = runner([resolved, "-version"])
    version_line = (ver_proc.stdout or "").splitlines()[0] if ver_proc.stdout else ""

    enc_proc = runner([resolved, "-hide_banner", "-encoders"])
    enc_text = enc_proc.stdout or ""
    supported = [
        enc
        for enc in ("h264_nvenc", "hevc_nvenc", "av1_nvenc", "libx264")
        if enc in enc_text
    ]

    return FFmpegDiagnostics(
        available=ver_proc.returncode == 0,
        ffmpeg_path=resolved,
        version_line=version_line,
        encoders=supported,
    )


class FFmpegComposer:
    """Trims raw OBS clip captures and compiles them into a native highlight reel."""

    def __init__(
        self,
        config: RenderConfig,
        *,
        runner: RunnerFn = _default_runner,
    ) -> None:
        self.config = config
        self._runner = runner

    def resolve_encoder(self) -> str:
        """Resolve `"auto"` to `h264_nvenc` when available, else `libx264`."""
        if self.config.encoder != "auto":
            return self.config.encoder
        diag = inspect_ffmpeg(self.config.ffmpeg_path, runner=self._runner)
        if "h264_nvenc" in diag.encoders:
            return "h264_nvenc"
        return "libx264"

    def _video_codec_args(self, encoder: str) -> list[str]:
        if encoder == "copy":
            return ["-c:v", "copy"]
        if encoder.endswith("_nvenc"):
            args = [
                "-c:v",
                encoder,
                "-preset",
                self.config.nvenc_preset,
                "-rc",
                "vbr",
                "-cq",
                str(self.config.cq),
                "-b:v",
                "0",
                "-pix_fmt",
                "yuv420p",
            ]
        else:
            args = [
                "-c:v",
                encoder,
                "-preset",
                "medium",
                "-crf",
                str(self.config.crf),
                "-pix_fmt",
                "yuv420p",
            ]
        if self.config.fps is not None:
            args.extend(["-r", str(self.config.fps)])
        return args

    def _audio_codec_args(self, encoder: str) -> list[str]:
        if encoder == "copy" and not self.config.normalize_audio:
            return ["-c:a", "copy"]
        args: list[str] = []
        if self.config.normalize_audio:
            args.extend(["-af", "loudnorm=I=-14:TP=-1.5:LRA=11"])
        args.extend(
            [
                "-c:a",
                self.config.audio_codec,
                "-b:a",
                self.config.audio_bitrate,
                "-ar",
                "48000",
                "-ac",
                "2",
            ]
        )
        return args

    def build_trim_command(
        self,
        clip: HighlightClip,
        input_path: str | Path,
        output_path: str | Path,
        encoder: str,
    ) -> list[str]:
        """Build the FFmpeg command to trim a single raw capture cleanly."""
        trim_start = round(max(0.0, clip.trim_start_sec + self.config.trim_head_sec), 3)
        cmd = [
            self.config.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(input_path),
        ]
        if trim_start > 0:
            cmd.extend(["-ss", f"{trim_start:.3f}"])
        if clip.duration_sec > 0:
            cmd.extend(["-t", f"{clip.duration_sec:.3f}"])

        cmd.extend(self._video_codec_args(encoder))
        cmd.extend(self._audio_codec_args(encoder))
        cmd.extend(["-movflags", "+faststart", str(output_path)])
        return cmd

    def build_concat_command(
        self,
        concat_list_path: str | Path,
        output_path: str | Path,
    ) -> list[str]:
        """Losslessly concatenate uniformly encoded trimmed clips."""
        return [
            self.config.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(output_path),
        ]

    def build_crossfade_command(
        self,
        trimmed_clips: list[tuple[Path, float]],
        output_path: str | Path,
        encoder: str,
    ) -> list[str]:
        """Build a filter_complex xfade + acrossfade merge command for N >= 2 clips."""
        fade = self.config.crossfade_sec
        cmd = [
            self.config.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        for clip_path, _ in trimmed_clips:
            cmd.extend(["-i", str(clip_path)])

        filters: list[str] = []
        v_prev = "0:v"
        a_prev = "0:a"
        running_duration = trimmed_clips[0][1]

        for idx in range(1, len(trimmed_clips)):
            next_dur = trimmed_clips[idx][1]
            eff_fade = min(fade, max(0.05, running_duration * 0.4), max(0.05, next_dur * 0.4))
            offset = max(0.0, running_duration - eff_fade)

            v_out = f"v{idx}"
            a_out = f"a{idx}"
            filters.append(
                f"[{v_prev}][{idx}:v]xfade=transition=fade:"
                f"duration={eff_fade:.3f}:offset={offset:.3f}[{v_out}]"
            )
            filters.append(
                f"[{a_prev}][{idx}:a]acrossfade=d={eff_fade:.3f}:c1=tri:c2=tri[{a_out}]"
            )
            v_prev = v_out
            a_prev = a_out
            running_duration = offset + next_dur

        cmd.extend(
            [
                "-filter_complex",
                ";".join(filters),
                "-map",
                f"[{v_prev}]",
                "-map",
                f"[{a_prev}]",
            ]
        )
        effective_enc = "libx264" if encoder == "copy" else encoder
        cmd.extend(self._video_codec_args(effective_enc))
        cmd.extend(self._audio_codec_args(effective_enc))
        cmd.extend(["-movflags", "+faststart", str(output_path)])
        return cmd

    def _run_checked(self, cmd: list[str]) -> None:
        proc = self._runner(cmd)
        if proc.returncode != 0:
            raise RuntimeError(
                f"FFmpeg command failed (exit {proc.returncode}):\n"
                f"CMD: {' '.join(cmd)}\n"
                f"STDERR: {proc.stderr.strip()}"
            )

    def compose(
        self,
        plan: TimelinePlan,
        output_path: str | Path,
        work_dir: str | Path | None = None,
        *,
        dry_run: bool = False,
    ) -> tuple[Path, list[list[str]]]:
        """Trim each selected clip and stitch them into the final highlight MP4.

        Returns:
            (final_output_path, list_of_ffmpeg_commands)
        """
        selected = [c for c in plan.selected_clips if c.recorded_path]
        if not selected:
            raise ValueError(
                "No recorded clips available in TimelinePlan. Run `cutcut record` first."
            )

        final_path = Path(output_path)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(work_dir) if work_dir is not None else final_path.parent / "trimmed"
        staging_dir.mkdir(parents=True, exist_ok=True)

        encoder = self.resolve_encoder()
        commands: list[list[str]] = []
        trimmed_entries: list[tuple[Path, float]] = []

        for clip in selected:
            assert clip.recorded_path is not None
            raw_path = Path(clip.recorded_path)
            if not dry_run and not raw_path.exists():
                raise FileNotFoundError(f"Recorded clip not found: {raw_path}")

            trimmed_path = staging_dir / f"{clip.clip_id}_trimmed.mp4"
            trim_cmd = self.build_trim_command(clip, raw_path, trimmed_path, encoder)
            commands.append(trim_cmd)
            if not dry_run:
                self._run_checked(trim_cmd)

            clip.trimmed_path = str(trimmed_path)
            trimmed_entries.append((trimmed_path, max(clip.duration_sec, 0.5)))

        if len(trimmed_entries) == 1:
            single_path = trimmed_entries[0][0]
            if not dry_run:
                shutil.copy2(single_path, final_path)
        elif self.config.crossfade_sec > 0.0:
            merge_cmd = self.build_crossfade_command(trimmed_entries, final_path, encoder)
            commands.append(merge_cmd)
            if not dry_run:
                self._run_checked(merge_cmd)
        else:
            concat_file = staging_dir / "concat_list.txt"
            concat_lines = [
                "file '" + path.resolve().as_posix().replace("'", "'\\''") + "'"
                for path, _ in trimmed_entries
            ]
            concat_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
            merge_cmd = self.build_concat_command(concat_file, final_path)
            commands.append(merge_cmd)
            if not dry_run:
                self._run_checked(merge_cmd)

        if not dry_run and not self.config.keep_raw_clips:
            for clip in selected:
                if clip.recorded_path and Path(clip.recorded_path).exists():
                    with contextlib.suppress(OSError):
                        Path(clip.recorded_path).unlink()

        plan.final_output_path = str(final_path)
        return final_path, commands
