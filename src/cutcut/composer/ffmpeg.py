"""FFmpeg + NVIDIA NVENC highlight trimmer and native compilation exporter."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from cutcut.config import RenderConfig
from cutcut.models import HighlightClip, TimelinePlan

RunnerFn = Callable[[list[str]], subprocess.CompletedProcess[str]]
AspectTarget = Literal["16:9", "9:16"]
AspectChoice = Literal["16:9", "9:16", "both"]
VerticalLayout = Literal["blur_pad", "crop"]


def resolve_aspect_targets(aspect_ratio: str) -> list[AspectTarget]:
    """Expand `"16:9" | "9:16" | "both"` into concrete render targets."""
    cleaned = aspect_ratio.strip().lower()
    if cleaned == "16:9":
        return ["16:9"]
    if cleaned == "9:16":
        return ["9:16"]
    if cleaned == "both":
        return ["16:9", "9:16"]
    raise ValueError(f"不支持的画面比例 `{aspect_ratio}`，仅支持 16:9 / 9:16 / both。")


def resolve_aspect_dimensions(
    aspect: AspectTarget,
    *,
    base_width: int = 1920,
    base_height: int = 1080,
) -> tuple[int, int]:
    """Return `(width, height)` for landscape 16:9 or portrait 9:16."""
    long_side = max(base_width, base_height)
    short_side = min(base_width, base_height)
    if aspect == "9:16":
        return short_side, long_side
    return long_side, short_side


def aspect_output_path(base_output: Path, aspect: AspectTarget) -> Path:
    """Keep 16:9 output path unchanged and append `_9x16` stem suffix for vertical exports."""
    if aspect == "16:9":
        return base_output
    if base_output.stem.endswith("_9x16"):
        return base_output
    return base_output.with_stem(f"{base_output.stem}_9x16")


def build_framing_filter(
    *,
    width: int,
    height: int,
    aspect_ratio: AspectTarget = "16:9",
    vertical_layout: VerticalLayout = "blur_pad",
    in_label: str = "0:v",
    out_label: str = "vframe",
) -> tuple[str, bool]:
    """Return `(filter_expr, is_complex)` for landscape or vertical CS2 framing.

    - `16:9`: standard aspect-preserving scale + letterbox pad.
    - `9:16` + `crop`: center-crop full-bleed keeping crosshair centered.
    - `9:16` + `blur_pad`: full 16:9 frame centered over blurred dimmed background,
      preserving top-right killfeed and top-left radar.
    """
    if aspect_ratio == "16:9":
        return (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
            False,
        )
    if vertical_layout == "crop":
        return (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}:(iw-{width})/2:(ih-{height})/2",
            False,
        )
    complex_expr = (
        f"[{in_label}]split=2[_bg][_fg];"
        f"[_bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height}:(iw-{width})/2:(ih-{height})/2,"
        f"gblur=sigma=24,eq=brightness=-0.16:saturation=0.85[_bg_b];"
        f"[_fg]scale={width}:{height}:force_original_aspect_ratio=decrease[_fg_s];"
        f"[_bg_b][_fg_s]overlay=(W-w)/2:(H-h)/2:shortest=1[{out_label}]"
    )
    return complex_expr, True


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
        *,
        aspect_ratio: AspectTarget = "16:9",
        vertical_layout: VerticalLayout | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> list[str]:
        """Build the FFmpeg command to trim (and optionally reframe to 9:16) a single clip."""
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

        eff_encoder = encoder
        if aspect_ratio == "9:16":
            if eff_encoder == "copy":
                diag = inspect_ffmpeg(self.config.ffmpeg_path, runner=self._runner)
                eff_encoder = "h264_nvenc" if "h264_nvenc" in diag.encoders else "libx264"
            out_w, out_h = (
                (width, height)
                if width is not None and height is not None
                else resolve_aspect_dimensions("9:16")
            )
            layout = vertical_layout or self.config.vertical_layout
            expr, is_complex = build_framing_filter(
                width=out_w,
                height=out_h,
                aspect_ratio="9:16",
                vertical_layout=layout,
                in_label="0:v",
                out_label="vframe",
            )
            if is_complex:
                cmd.extend(
                    [
                        "-filter_complex",
                        f"{expr};[vframe]format=yuv420p[vout]",
                        "-map",
                        "[vout]",
                        "-map",
                        "0:a?",
                    ]
                )
            else:
                cmd.extend(["-vf", f"{expr},format=yuv420p"])

        cmd.extend(self._video_codec_args(eff_encoder))
        cmd.extend(self._audio_codec_args(eff_encoder))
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
        aspect_ratio: AspectTarget = "16:9",
        vertical_layout: VerticalLayout | None = None,
        width: int | None = None,
        height: int | None = None,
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
            trim_cmd = self.build_trim_command(
                clip,
                raw_path,
                trimmed_path,
                encoder,
                aspect_ratio=aspect_ratio,
                vertical_layout=vertical_layout,
                width=width,
                height=height,
            )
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
