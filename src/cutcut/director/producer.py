"""FFmpeg NVENC fragmovie producer: Pillow title cards, transitions, speed, and BGM ducking."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from cutcut.composer.ffmpeg import FFmpegComposer, RunnerFn, _default_runner
from cutcut.config import RenderConfig
from cutcut.director.models import DirectorPlan, TransitionType

# Maps Cutcut editorial transitions to FFmpeg `xfade` transition primitives
_XFADE_MAP: dict[TransitionType, str] = {
    "hard_cut": "fade",
    "flash_black": "fadeblack",
    "flash_white": "fadewhite",
    "zoom_blur": "smoothup",
    "whip_left": "wipeleft",
    "crossfade": "fade",
}

_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\arial.ttf",
)


def _hex_to_rgb(
    color: str,
    fallback: tuple[int, int, int] = (56, 189, 248),
) -> tuple[int, int, int]:
    cleaned = color.strip().lstrip("#")
    if len(cleaned) == 6:
        try:
            return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
        except ValueError:
            pass
    return fallback


def _load_font(size: int):
    from PIL import ImageFont

    for candidate in _FONT_CANDIDATES:
        if Path(candidate).exists():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def render_title_card_png(
    title: str,
    subtitle: str,
    output_png: str | Path,
    *,
    accent_color: str = "#38bdf8",
    width: int = 1920,
    height: int = 1080,
) -> Path:
    """Render a clean, high-contrast esports intro/outro card PNG via Pillow."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height), color=(10, 14, 22))
    draw = ImageDraw.Draw(img)
    accent = _hex_to_rgb(accent_color)

    # Subtle geometric framing lines + accent bar
    margin = round(min(width, height) * 0.06)
    draw.rectangle(
        [margin, margin, width - margin, height - margin],
        outline=(34, 45, 68),
        width=2,
    )
    bar_w = round(width * 0.14)
    bar_h = 6
    cx, cy = width // 2, height // 2
    draw.rectangle(
        [cx - bar_w // 2, cy - 92, cx + bar_w // 2, cy - 92 + bar_h],
        fill=accent,
    )

    title_font = _load_font(max(36, round(height * 0.08)))
    sub_font = _load_font(max(20, round(height * 0.032)))

    t_box = draw.textbbox((0, 0), title, font=title_font)
    t_w, t_h = t_box[2] - t_box[0], t_box[3] - t_box[1]
    draw.text((cx - t_w // 2, cy - t_h // 2 - 16), title, font=title_font, fill=(241, 245, 249))

    if subtitle:
        s_box = draw.textbbox((0, 0), subtitle, font=sub_font)
        s_w = s_box[2] - s_box[0]
        draw.text((cx - s_w // 2, cy + t_h // 2 + 24), subtitle, font=sub_font, fill=accent)

    out = Path(output_png)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, format="PNG")
    return out


class DirectorProducer:
    """Executes a `DirectorPlan` into a polished fragmovie MP4 via FFmpeg + NVENC."""

    def __init__(
        self,
        render_config: RenderConfig,
        *,
        width: int = 1920,
        height: int = 1080,
        runner: RunnerFn = _default_runner,
    ) -> None:
        self.config = render_config
        self.width = width
        self.height = height
        self._runner = runner
        self._composer = FFmpegComposer(render_config, runner=runner)

    def _encode_args(self, encoder: str) -> list[str]:
        eff_enc = "libx264" if encoder == "copy" else encoder
        fps = self.config.fps or 60
        if eff_enc.endswith("_nvenc"):
            return [
                "-c:v",
                eff_enc,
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
                "-r",
                str(fps),
            ]
        return [
            "-c:v",
            eff_enc,
            "-preset",
            "medium",
            "-crf",
            str(self.config.crf),
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
        ]

    def _audio_args(self) -> list[str]:
        return [
            "-c:a",
            self.config.audio_codec,
            "-b:a",
            self.config.audio_bitrate,
            "-ar",
            "48000",
            "-ac",
            "2",
        ]

    def build_card_video_command(
        self,
        png_path: Path,
        output_mp4: Path,
        duration_sec: float,
        fade_sec: float,
        encoder: str,
    ) -> list[str]:
        fps = self.config.fps or 60
        eff_fade = min(fade_sec, max(0.05, duration_sec * 0.35))
        fade_out_start = max(0.0, duration_sec - eff_fade)
        vf = (
            f"scale={self.width}:{self.height}:force_original_aspect_ratio=decrease,"
            f"pad={self.width}:{self.height}:(ow-iw)/2:(oh-ih)/2,"
            f"fade=t=in:st=0:d={eff_fade:.3f},"
            f"fade=t=out:st={fade_out_start:.3f}:d={eff_fade:.3f},"
            f"fps={fps},format=yuv420p"
        )
        return [
            self.config.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-loop",
            "1",
            "-t",
            f"{duration_sec:.3f}",
            "-i",
            str(png_path),
            "-f",
            "lavfi",
            "-t",
            f"{duration_sec:.3f}",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=48000",
            "-vf",
            vf,
            "-shortest",
            *self._encode_args(encoder),
            *self._audio_args(),
            "-movflags",
            "+faststart",
            str(output_mp4),
        ]

    def build_prepare_clip_command(
        self,
        source_path: Path,
        output_mp4: Path,
        *,
        trim_start_sec: float,
        duration_sec: float,
        speed: float,
        encoder: str,
    ) -> list[str]:
        fps = self.config.fps or 60
        vf_parts = [
            f"scale={self.width}:{self.height}:force_original_aspect_ratio=decrease",
            f"pad={self.width}:{self.height}:(ow-iw)/2:(oh-ih)/2",
        ]
        af_parts: list[str] = []

        if abs(speed - 1.0) > 1e-4:
            vf_parts.extend(["settb=AVTB", f"setpts=(PTS-STARTPTS)/{speed}"])
            af_parts.append(f"atempo={speed}")

        vf_parts.extend([f"fps={fps}", "format=yuv420p"])

        cmd = [
            self.config.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        # The in-point belongs to the source. The output limit is in retimed frames.
        if trim_start_sec > 0:
            cmd.extend(["-ss", f"{trim_start_sec:.3f}"])
        cmd.extend(["-i", str(source_path)])
        if duration_sec > 0:
            frames = max(1, round(duration_sec / speed * fps))
            cmd.extend(["-t", f"{frames / fps:.6f}"])

        cmd.extend(["-vf", ",".join(vf_parts)])
        if af_parts:
            cmd.extend(["-af", ",".join(af_parts)])
        cmd.extend(self._encode_args(encoder))
        cmd.extend(self._audio_args())
        cmd.extend(["-movflags", "+faststart", str(output_mp4)])
        return cmd

    def build_transition_merge_command(
        self,
        segments: list[tuple[Path, float, TransitionType, float]],
        output_mp4: Path,
        encoder: str,
    ) -> list[str]:
        """Chain segments with per-boundary xfade & acrossfade transitions."""
        cmd = [
            self.config.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        for seg_path, _, _, _ in segments:
            cmd.extend(["-i", str(seg_path)])

        fps = self.config.fps or 60
        # Trim AAC packet padding before chaining. Each audio boundary must land
        # on the same frame as xfade, including fractional-frame overlaps.
        filters: list[str] = []
        for idx, (_, duration, _, _) in enumerate(segments):
            samples = round(duration * 48000)
            filters.append(
                f"[{idx}:a]atrim=end_sample={samples},apad=whole_len={samples}[audio{idx}]"
            )
        v_prev = "0:v"
        a_prev = "audio0"
        running_dur = segments[0][1]
        end_frame = round(running_dur * fps)

        for idx in range(1, len(segments)):
            _, next_dur, _, _ = segments[idx]
            prev_trans = segments[idx - 1][2]
            prev_trans_dur = segments[idx - 1][3]

            # Keep hard_cut ultra-crisp (0.04s) while honoring stylized transitions
            raw_dur = 0.04 if prev_trans == "hard_cut" else max(0.08, prev_trans_dur)
            eff_dur = min(raw_dur, max(0.04, running_dur * 0.35), max(0.04, next_dur * 0.35))
            # Round cumulative positions, not every cut, to avoid drifting off beat.
            running_dur -= eff_dur
            start_frame = max(0, min(end_frame - 1, round(running_dur * fps)))
            offset = start_frame / fps
            overlap = (end_frame - start_frame) / fps
            xfade_name = _XFADE_MAP.get(prev_trans, "fade")

            v_out = f"v{idx}"
            a_out = f"a{idx}"
            filters.append(
                f"[{v_prev}][{idx}:v]xfade=transition={xfade_name}:"
                f"duration={overlap:.6f}:offset={offset:.6f}[{v_out}]"
            )
            filters.append(
                f"[{a_prev}][audio{idx}]acrossfade=d={overlap:.6f}:c1=tri:c2=tri[{a_out}]"
            )
            v_prev = v_out
            a_prev = a_out
            running_dur += next_dur
            end_frame = start_frame + round(next_dur * fps)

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
        cmd.extend(self._encode_args(encoder))
        cmd.extend(self._audio_args())
        cmd.extend(["-movflags", "+faststart", str(output_mp4)])
        return cmd

    def build_bgm_mix_command(
        self,
        video_in: Path,
        bgm_path: Path,
        output_mp4: Path,
        *,
        total_duration_sec: float,
        bgm_offset_sec: float,
        bgm_volume: float,
        game_volume: float,
        duck_on_kills: bool,
    ) -> list[str]:
        """Mix BGM with native game audio, applying optional gunshot sidechain ducking."""
        fade_out_dur = min(2.0, max(0.5, total_duration_sec * 0.15))
        fade_out_start = max(0.0, total_duration_sec - fade_out_dur)

        bgm_chain = (
            f"[1:a]atrim=start={bgm_offset_sec:.3f}:duration={total_duration_sec:.3f},"
            f"asetpts=PTS-STARTPTS,"
            f"volume={bgm_volume:.3f},"
            f"afade=t=in:st=0:d=0.6,"
            f"afade=t=out:st={fade_out_start:.3f}:d={fade_out_dur:.3f}[bgm]"
        )
        if duck_on_kills:
            filter_complex = (
                f"{bgm_chain};"
                f"[0:a]volume={game_volume:.3f},asplit=2[g_sc][g_mix];"
                f"[bgm][g_sc]sidechaincompress=threshold=0.06:ratio=4:attack=15:release=260[bgm_duck];"
                f"[g_mix][bgm_duck]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
            )
        else:
            filter_complex = (
                f"{bgm_chain};"
                f"[0:a]volume={game_volume:.3f}[g_mix];"
                f"[g_mix][bgm]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
            )

        return [
            self.config.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_in),
            "-stream_loop",
            "-1",
            "-i",
            str(bgm_path),
            "-filter_complex",
            filter_complex,
            "-map",
            "0:v",
            "-map",
            "[aout]",
            "-c:v",
            "copy",
            *self._audio_args(),
            "-shortest",
            "-movflags",
            "+faststart",
            str(output_mp4),
        ]

    def _run_checked(self, cmd: list[str]) -> None:
        proc = self._runner(cmd)
        if proc.returncode != 0:
            raise RuntimeError(
                f"FFmpeg produce command failed (exit {proc.returncode}):\n"
                f"CMD: {' '.join(cmd)}\n"
                f"STDERR: {(proc.stderr or '').strip()}"
            )

    def _video_duration(self, path: Path, *, check_audio: bool = False) -> float:
        """Use the actual video stream, not the longest stream in the container."""
        probe = self._runner(
            [
                self.config.ffprobe_path,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,duration",
                "-of",
                "json",
                str(path),
            ]
        )
        if probe.returncode:
            raise RuntimeError(f"ffprobe 无法读取 {path}: {probe.stderr}")
        durations: dict[str, float] = {}
        for stream in json.loads(probe.stdout)["streams"]:
            if stream.get("duration") not in (None, "N/A"):
                durations.setdefault(stream["codec_type"], float(stream["duration"]))
        video = durations.get("video", 0.0)
        if video <= 0:
            raise RuntimeError(f"缺少有效视频轨: {path}")
        audio = durations.get("audio")
        if (
            check_audio
            and audio is not None
            and abs(video - audio) > max(0.1, 2 / (self.config.fps or 60))
        ):
            raise RuntimeError(f"合成音画时长异常: 视频 {video:.3f}s，音频 {audio:.3f}s ({path})")
        return video

    def produce(
        self,
        plan: DirectorPlan,
        output_path: str | Path,
        *,
        work_dir: str | Path | None = None,
        dry_run: bool = False,
    ) -> tuple[Path, list[list[str]]]:
        """Render the complete fragmovie (intro + clips + transitions + outro + BGM mix)."""
        active = plan.active_clips
        if not active:
            raise ValueError("DirectorPlan 中没有 `keep=True` 的片段可导出。")

        final_path = Path(output_path)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(work_dir) if work_dir is not None else final_path.parent / "director_stage"
        staging.mkdir(parents=True, exist_ok=True)

        encoder = self._composer.resolve_encoder()
        commands: list[list[str]] = []
        # (segment_path, effective_duration, transition_after, transition_duration)
        segments: list[tuple[Path, float, TransitionType, float]] = []

        # 1. Intro Card
        if plan.intro.enabled and plan.intro.duration_sec > 0:
            intro_png = staging / "intro_card.png"
            intro_mp4 = staging / "00_intro.mp4"
            render_title_card_png(
                plan.intro.title,
                plan.intro.subtitle,
                intro_png,
                accent_color=plan.intro.accent_color,
                width=self.width,
                height=self.height,
            )
            cmd = self.build_card_video_command(
                intro_png,
                intro_mp4,
                plan.intro.duration_sec,
                plan.intro.fade_sec,
                encoder,
            )
            commands.append(cmd)
            if not dry_run:
                self._run_checked(cmd)
            segments.append((intro_mp4, plan.intro.duration_sec, "flash_black", 0.25))

        # 2. Prepared Gameplay Clips
        for idx, clip in enumerate(active, start=1):
            src = Path(clip.source_path)
            if not dry_run and not src.exists():
                raise FileNotFoundError(f"未找到片段原片: {src}")
            prep_mp4 = staging / f"{idx:02d}_{clip.clip_id}.mp4"
            cmd = self.build_prepare_clip_command(
                src,
                prep_mp4,
                trim_start_sec=clip.trim_start_sec,
                duration_sec=clip.duration_sec,
                speed=clip.speed,
                encoder=encoder,
            )
            commands.append(cmd)
            if not dry_run:
                self._run_checked(cmd)
            eff_dur = clip.duration_sec / clip.speed
            segments.append(
                (prep_mp4, eff_dur, clip.transition_after, clip.transition_duration_sec)
            )

        # 3. Outro Card
        if plan.outro.enabled and plan.outro.duration_sec > 0:
            outro_png = staging / "outro_card.png"
            outro_mp4 = staging / "99_outro.mp4"
            render_title_card_png(
                plan.outro.title,
                plan.outro.subtitle,
                outro_png,
                accent_color=plan.outro.accent_color,
                width=self.width,
                height=self.height,
            )
            cmd = self.build_card_video_command(
                outro_png,
                outro_mp4,
                plan.outro.duration_sec,
                plan.outro.fade_sec,
                encoder,
            )
            commands.append(cmd)
            if not dry_run:
                self._run_checked(cmd)
            segments.append((outro_mp4, plan.outro.duration_sec, "hard_cut", 0.0))

        # 4. Merge Segments (lossless concat if all hard_cut, else xfade graph)
        needs_bgm = bool(plan.bgm_path) and plan.bgm_volume > 0.0
        merged_target = staging / "merged_no_bgm.mp4" if needs_bgm else final_path

        all_hard = all(trans == "hard_cut" for _, _, trans, _ in segments[:-1])
        total_est_dur = sum(dur for _, dur, _, _ in segments)

        if len(segments) == 1:
            if not dry_run:
                shutil.copy2(segments[0][0], merged_target)
        elif all_hard:
            concat_file = staging / "director_concat.txt"
            lines = [
                "file '" + seg_path.resolve().as_posix().replace("'", "'\\''") + "'"
                for seg_path, _, _, _ in segments
            ]
            concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            merge_cmd = self._composer.build_concat_command(concat_file, merged_target)
            commands.append(merge_cmd)
            if not dry_run:
                self._run_checked(merge_cmd)
        else:
            if not dry_run:
                segments = [
                    (path, self._video_duration(path), transition, duration)
                    for path, _, transition, duration in segments
                ]
            merge_cmd = self.build_transition_merge_command(segments, merged_target, encoder)
            commands.append(merge_cmd)
            if not dry_run:
                self._run_checked(merge_cmd)
                total_est_dur = self._video_duration(merged_target, check_audio=True)
            else:
                total_est_dur -= sum(
                    (0.04 if trans == "hard_cut" else max(0.08, tdur))
                    for _, _, trans, tdur in segments[:-1]
                )

        # 5. Optional BGM Mix + Sidechain Ducking
        if needs_bgm and plan.bgm_path:
            bgm = Path(plan.bgm_path)
            if not dry_run and not bgm.exists():
                raise FileNotFoundError(f"未找到 BGM 文件: {bgm}")
            bgm_cmd = self.build_bgm_mix_command(
                merged_target,
                bgm,
                final_path,
                total_duration_sec=total_est_dur,
                bgm_offset_sec=plan.bgm_start_offset_sec,
                bgm_volume=plan.bgm_volume,
                game_volume=plan.game_volume,
                duck_on_kills=plan.duck_on_kills,
            )
            commands.append(bgm_cmd)
            if not dry_run:
                self._run_checked(bgm_cmd)
                self._video_duration(final_path, check_audio=True)

        plan.final_output_path = str(final_path)
        return final_path, commands
