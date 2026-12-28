"""FFmpeg NVENC fragmovie producer: Pillow title cards, transitions, speed, and BGM ducking."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cutcut.composer.ffmpeg import (
    AspectTarget,
    FFmpegComposer,
    RunnerFn,
    VerticalLayout,
    audio_codec_args,
    build_framing_filter,
    default_ffmpeg_runner,
    probe_has_audio,
    resolve_aspect_dimensions,
    run_ffmpeg_checked,
    safe_staging_path,
    sanitize_filename_token,
    video_codec_args,
    write_concat_list,
)
from cutcut.config import RenderConfig
from cutcut.director.models import DirectedClipSpec, DirectorPlan, TransitionType


def _atempo_chain(speed: float) -> str:
    """Build an FFmpeg `atempo` chain supporting speeds outside [0.5, 2.0]."""
    rem = max(0.125, float(speed))
    stages: list[str] = []
    while rem < 0.5 - 1e-6:
        stages.append("atempo=0.5")
        rem /= 0.5
    while rem > 2.0 + 1e-6:
        stages.append("atempo=2.0")
        rem /= 2.0
    stages.append(f"atempo={rem:.6f}")
    return ",".join(stages)


def _has_tail_slowmo(duration_sec: float, tail_slowmo_sec: float, tail_slowmo_speed: float) -> bool:
    return (
        tail_slowmo_sec > 0.05
        and tail_slowmo_speed < 0.999
        and tail_slowmo_sec < duration_sec - 0.1
    )


def _clip_output_duration_sec(clip: DirectedClipSpec, *, fps: int = 60) -> float:
    """Frame-quantized output duration accounting for optional ending tail slow-motion."""
    if _has_tail_slowmo(clip.duration_sec, clip.tail_slowmo_sec, clip.tail_slowmo_speed):
        normal_src = clip.duration_sec - clip.tail_slowmo_sec
        raw_out = normal_src / clip.speed + clip.tail_slowmo_sec / clip.tail_slowmo_speed
    else:
        raw_out = clip.duration_sec / clip.speed
    return max(1, round(raw_out * fps)) / fps


@dataclass(frozen=True)
class ClipBeatAlignment:
    """Frame-accurate rendered timing and BGM beat alignment diagnostics for one clip."""

    clip_id: str
    order_index: int
    start_sec: float
    output_duration_sec: float
    kill_video_sec: float | None
    kill_bgm_sec: float | None
    target_beat_sec: float | None
    nearest_beat_sec: float | None
    error_ms: float | None
    applied_shift_sec: float = 0.0


def _plan_segment_specs(
    plan: DirectorPlan,
    *,
    fps: int = 60,
) -> list[tuple[str, float, TransitionType, float]]:
    """Mirror `DirectorProducer.produce` segment durations and transitions."""
    segs: list[tuple[str, float, TransitionType, float]] = []
    if plan.intro.enabled and plan.intro.duration_sec > 0:
        segs.append(("__intro__", plan.intro.duration_sec, "flash_black", 0.25))
    for clip in plan.active_clips:
        out_dur = _clip_output_duration_sec(clip, fps=fps)
        segs.append((clip.clip_id, out_dur, clip.transition_after, clip.transition_duration_sec))
    if plan.outro.enabled and plan.outro.duration_sec > 0:
        segs.append(("__outro__", plan.outro.duration_sec, "hard_cut", 0.0))
    return segs


def _select_anchor_kill_offset(
    clip: DirectedClipSpec,
    start_sec: float,
    bgm_offset_sec: float,
) -> float | None:
    """Pick the kill closest to `target_beat_sec` (supports first/mid/last-kill anchoring)."""
    if not clip.kill_offsets_sec:
        return None
    if clip.target_beat_sec is not None and len(clip.kill_offsets_sec) > 1:
        return min(
            clip.kill_offsets_sec,
            key=lambda off: abs(
                bgm_offset_sec + start_sec + off / clip.speed - clip.target_beat_sec
            ),
        )
    return clip.kill_offsets_sec[0]


def _iter_xfade_boundaries(
    timings: Sequence[tuple[float, TransitionType, float]],
    *,
    fps: int = 60,
    all_hard: bool = False,
) -> Iterator[tuple[int, int, int, TransitionType]]:
    """Yield `(idx, start_frame, overlap_frames, prev_transition)` for each segment.

    Shared by `compute_clip_beat_alignments` and `build_transition_merge_command` so
    reported beat timings and FFmpeg xfade offsets execute identical 60fps rounding math.
    """
    if not timings:
        return
    running_dur = timings[0][0]
    end_frame = round(running_dur * fps)
    yield (0, 0, 0, "hard_cut")

    for idx in range(1, len(timings)):
        seg_dur = timings[idx][0]
        prev_trans = timings[idx - 1][1]
        prev_trans_dur = timings[idx - 1][2]
        if all_hard:
            start_frame = end_frame
            overlap_frames = 0
            running_dur += seg_dur
            end_frame = start_frame + round(seg_dur * fps)
        else:
            # Keep hard_cut ultra-crisp (0.04s) while honoring stylized transitions
            raw_dur = 0.04 if prev_trans == "hard_cut" else max(0.08, prev_trans_dur)
            eff_dur = min(raw_dur, max(0.04, running_dur * 0.35), max(0.04, seg_dur * 0.35))
            # Round cumulative positions, not every cut, to avoid drifting off beat.
            running_dur -= eff_dur
            start_frame = max(0, min(end_frame - 1, round(running_dur * fps)))
            overlap_frames = end_frame - start_frame
            running_dur += seg_dur
            end_frame = start_frame + round(seg_dur * fps)
        yield (idx, start_frame, overlap_frames, prev_trans)


def compute_clip_beat_alignments(
    plan: DirectorPlan,
    *,
    fps: int = 60,
    beats_sec: list[float] | None = None,
    shifts_by_clip: dict[str, float] | None = None,
) -> list[ClipBeatAlignment]:
    """Compute exact 60fps rendered clip start times and kill-to-beat error (ms)."""
    segs = _plan_segment_specs(plan, fps=fps)
    if not segs:
        return []

    clips_by_id = {c.clip_id: c for c in plan.active_clips}
    timings = [(dur, trans, tdur) for _, dur, trans, tdur in segs]
    all_hard = all(trans == "hard_cut" for _, trans, _ in timings[:-1])
    shifts = shifts_by_clip or {}

    results: list[ClipBeatAlignment] = []
    for idx, start_frame, _, _ in _iter_xfade_boundaries(timings, fps=fps, all_hard=all_hard):
        seg_id, seg_dur, _, _ = segs[idx]
        clip = clips_by_id.get(seg_id)
        if clip is None:
            continue

        start_sec = round(start_frame / fps, 4)
        kill_video: float | None = None
        kill_bgm: float | None = None
        nearest_beat: float | None = None
        err_ms: float | None = None

        anchor_off = _select_anchor_kill_offset(clip, start_sec, plan.bgm_start_offset_sec)
        if anchor_off is not None:
            kill_video = round(start_sec + anchor_off / clip.speed, 4)
            kill_bgm = round(plan.bgm_start_offset_sec + kill_video, 4)
            if beats_sec:
                nearest_beat = round(min(beats_sec, key=lambda b: abs(b - kill_bgm)), 3)
            ref = clip.target_beat_sec if clip.target_beat_sec is not None else nearest_beat
            if ref is not None:
                err_ms = round((kill_bgm - ref) * 1000.0, 1)

        results.append(
            ClipBeatAlignment(
                clip_id=clip.clip_id,
                order_index=clip.order_index,
                start_sec=start_sec,
                output_duration_sec=round(seg_dur, 4),
                kill_video_sec=kill_video,
                kill_bgm_sec=kill_bgm,
                target_beat_sec=clip.target_beat_sec,
                nearest_beat_sec=nearest_beat,
                error_ms=err_ms,
                applied_shift_sec=shifts.get(clip.clip_id, 0.0),
            )
        )

    return results


def align_plan_to_beats(
    plan: DirectorPlan,
    beats_sec: list[float],
    *,
    fps: int = 60,
    max_shift_sec: float = 0.25,
    lead_bias_sec: float = 0.0,
    strong_beats_sec: list[float] | None = None,
) -> list[ClipBeatAlignment]:
    """Deterministically nudge each clip's `trim_start_sec` so anchor kills lock to BGM beats.

    Keeping `duration_sec` and `speed` unchanged guarantees zero cascade drift across later clips.
    """
    if not beats_sec or not plan.bgm_path or plan.bgm_volume <= 0.0:
        return compute_clip_beat_alignments(plan, fps=fps, beats_sec=beats_sec)

    before = compute_clip_beat_alignments(plan, fps=fps, beats_sec=beats_sec)
    clips_by_id = {c.clip_id: c for c in plan.active_clips}
    applied_shifts: dict[str, float] = {}

    for row in before:
        clip = clips_by_id.get(row.clip_id)
        if clip is None or not clip.kill_offsets_sec or row.kill_bgm_sec is None:
            continue

        target_beat: float | None = None
        if clip.target_beat_sec is not None:
            near_tgt = min(beats_sec, key=lambda b: abs(b - clip.target_beat_sec))
            if abs(near_tgt - row.kill_bgm_sec) <= max_shift_sec:
                target_beat = near_tgt
        if target_beat is None and strong_beats_sec:
            near_strong = min(strong_beats_sec, key=lambda b: abs(b - row.kill_bgm_sec))
            if abs(near_strong - row.kill_bgm_sec) <= max_shift_sec:
                target_beat = near_strong
        if target_beat is None:
            near_kill = min(beats_sec, key=lambda b: abs(b - row.kill_bgm_sec))
            if abs(near_kill - row.kill_bgm_sec) <= max_shift_sec:
                target_beat = near_kill
        if target_beat is None:
            continue

        desired_out_delta = row.kill_bgm_sec - (target_beat - lead_bias_sec)
        if abs(desired_out_delta) > max_shift_sec:
            continue

        desired_src_shift = desired_out_delta * clip.speed
        normal_limit = (
            clip.duration_sec - clip.tail_slowmo_sec
            if _has_tail_slowmo(clip.duration_sec, clip.tail_slowmo_sec, clip.tail_slowmo_speed)
            else clip.duration_sec
        )
        min_shift = max(
            -clip.trim_start_sec,
            clip.kill_offsets_sec[-1] - (normal_limit - 0.15),
        )
        max_shift = clip.kill_offsets_sec[0] - 0.20
        if min_shift > max_shift:
            continue

        clamped = max(min_shift, min(max_shift, desired_src_shift))
        actual_shift = round(clamped, 3)
        if abs(actual_shift) >= 0.002:
            clip.trim_start_sec = round(max(0.0, clip.trim_start_sec + actual_shift), 3)
            clip.kill_offsets_sec = [
                round(max(0.0, off - actual_shift), 3) for off in clip.kill_offsets_sec
            ]
            applied_shifts[clip.clip_id] = actual_shift
        clip.target_beat_sec = round(target_beat, 3)

    return compute_clip_beat_alignments(
        plan,
        fps=fps,
        beats_sec=beats_sec,
        shifts_by_clip=applied_shifts,
    )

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

    # Subtle geometric framing lines + accent bar (responsive to both 16:9 and 9:16)
    min_dim = min(width, height)
    margin = round(min_dim * 0.06)
    draw.rectangle(
        [margin, margin, width - margin, height - margin],
        outline=(34, 45, 68),
        width=2,
    )
    bar_w = round(width * (0.22 if height > width else 0.14))
    bar_h = 6
    cx, cy = width // 2, height // 2
    max_text_w = max(80, width - margin * 2 - 48)

    def _fit_font(text: str, start_size: int, min_size: int) -> Any:
        size = start_size
        font = _load_font(size)
        while size > min_size:
            box = draw.textbbox((0, 0), text, font=font)
            if (box[2] - box[0]) <= max_text_w:
                return font
            size = max(min_size, size - 4)
            font = _load_font(size)
        return font

    title_font = _fit_font(title, max(36, round(min_dim * 0.08)), 22)
    sub_font = _fit_font(subtitle, max(20, round(min_dim * 0.032)), 14)

    t_box = draw.textbbox((0, 0), title, font=title_font)
    t_w, t_h = t_box[2] - t_box[0], t_box[3] - t_box[1]
    bar_y = cy - t_h // 2 - 44
    draw.rectangle(
        [cx - bar_w // 2, bar_y, cx + bar_w // 2, bar_y + bar_h],
        fill=accent,
    )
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
        aspect_ratio: AspectTarget = "16:9",
        vertical_layout: VerticalLayout | None = None,
        runner: RunnerFn = default_ffmpeg_runner,
    ) -> None:
        self.config = render_config
        self.aspect_ratio: AspectTarget = aspect_ratio
        self.vertical_layout: VerticalLayout = vertical_layout or render_config.vertical_layout
        if aspect_ratio == "9:16" and width > height:
            self.width, self.height = resolve_aspect_dimensions(
                "9:16", base_width=width, base_height=height
            )
        else:
            self.width = width
            self.height = height
        self._runner = runner
        self._composer = FFmpegComposer(render_config, runner=runner)

    def _encode_args(self, encoder: str) -> list[str]:
        return video_codec_args(self.config, encoder, allow_copy=False, default_fps=60)

    def _audio_args(self) -> list[str]:
        return audio_codec_args(self.config, allow_copy=False, include_normalize=False)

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
        tail_slowmo_sec: float = 0.0,
        tail_slowmo_speed: float = 1.0,
        has_audio: bool = True,
    ) -> list[str]:
        fps = self.config.fps or 60
        frame_expr, is_complex_frame = build_framing_filter(
            width=self.width,
            height=self.height,
            aspect_ratio=self.aspect_ratio,
            vertical_layout=self.vertical_layout,
            in_label="vpre",
            out_label="vframe",
        )
        tail_slowmo = _has_tail_slowmo(duration_sec, tail_slowmo_sec, tail_slowmo_speed)
        audio_in = "0:a" if has_audio else "1:a"

        cmd = [
            self.config.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        if trim_start_sec > 0:
            cmd.extend(["-ss", f"{trim_start_sec:.3f}"])
        cmd.extend(["-i", str(source_path)])

        if not has_audio:
            if tail_slowmo:
                normal_src = duration_sec - tail_slowmo_sec
                raw_out = normal_src / speed + tail_slowmo_sec / tail_slowmo_speed
                out_dur = max(1, round(raw_out * fps)) / fps
                anull_dur = round(max(duration_sec, out_dur) + 0.05, 3)
            elif duration_sec > 0:
                out_dur = max(1, round(duration_sec / speed * fps)) / fps
                anull_dur = round(max(duration_sec, out_dur, out_dur * speed) + 0.05, 3)
            else:
                anull_dur = 1.0
            cmd.extend(
                [
                    "-f",
                    "lavfi",
                    "-t",
                    f"{anull_dur:.3f}",
                    "-i",
                    "anullsrc=channel_layout=stereo:sample_rate=48000",
                ]
            )

        if tail_slowmo:
            normal_src = duration_sec - tail_slowmo_sec
            raw_out = normal_src / speed + tail_slowmo_sec / tail_slowmo_speed
            frames = max(1, round(raw_out * fps))
            v1_pts = (
                f"settb=AVTB,setpts=(PTS-STARTPTS)/{speed}"
                if abs(speed - 1.0) > 1e-4
                else "setpts=PTS-STARTPTS"
            )
            a1_tempo = f",{_atempo_chain(speed)}" if abs(speed - 1.0) > 1e-4 else ""
            slow_atempo = _atempo_chain(tail_slowmo_speed)
            if is_complex_frame:
                v_tail = f"{frame_expr};[vframe]fps={fps},format=yuv420p[vout]"
                concat_v = "[vpre]"
            else:
                v_tail = f"[vpre]{frame_expr},fps={fps},format=yuv420p[vout]"
                concat_v = "[vpre]"
            filter_complex = (
                f"[0:v]split=2[vs1][vs2];"
                f"[{audio_in}]asplit=2[as1][as2];"
                f"[vs1]trim=start=0:end={normal_src:.6f},{v1_pts}[v1];"
                f"[as1]atrim=start=0:end={normal_src:.6f},asetpts=PTS-STARTPTS{a1_tempo}[a1];"
                f"[vs2]trim=start={normal_src:.6f}:end={duration_sec:.6f},"
                f"settb=AVTB,setpts=(PTS-STARTPTS)/{tail_slowmo_speed}[v2];"
                f"[as2]atrim=start={normal_src:.6f}:end={duration_sec:.6f},"
                f"asetpts=PTS-STARTPTS,{slow_atempo}[a2];"
                f"[v1][a1][v2][a2]concat=n=2:v=1:a=1{concat_v}[acat];"
                f"{v_tail}"
            )
            cmd.extend(
                [
                    "-filter_complex",
                    filter_complex,
                    "-map",
                    "[vout]",
                    "-map",
                    "[acat]",
                    "-t",
                    f"{frames / fps:.6f}",
                ]
            )
            cmd.extend(self._encode_args(encoder))
            cmd.extend(self._audio_args())
            cmd.extend(["-movflags", "+faststart", str(output_mp4)])
            return cmd

        if is_complex_frame:
            fc_parts: list[str] = []
            if abs(speed - 1.0) > 1e-4:
                fc_parts.append(f"[0:v]settb=AVTB,setpts=(PTS-STARTPTS)/{speed}[vpre]")
                fc_parts.append(frame_expr)
            else:
                # Feed [0:v] directly into the framing graph when speed == 1.0
                fc_parts.append(frame_expr.replace("[vpre]", "[0:v]", 1))
            fc_parts.append(f"[vframe]fps={fps},format=yuv420p[vout]")

            audio_map = audio_in
            if abs(speed - 1.0) > 1e-4:
                fc_parts.append(f"[{audio_in}]{_atempo_chain(speed)}[aout]")
                audio_map = "[aout]"

            if duration_sec > 0:
                frames = max(1, round(duration_sec / speed * fps))
                cmd.extend(["-t", f"{frames / fps:.6f}"])

            cmd.extend(
                [
                    "-filter_complex",
                    ";".join(fc_parts),
                    "-map",
                    "[vout]",
                    "-map",
                    audio_map,
                ]
            )
            cmd.extend(self._encode_args(encoder))
            cmd.extend(self._audio_args())
            cmd.extend(["-movflags", "+faststart", str(output_mp4)])
            return cmd

        vf_parts = [frame_expr]
        af_parts: list[str] = []

        if abs(speed - 1.0) > 1e-4:
            vf_parts.extend(["settb=AVTB", f"setpts=(PTS-STARTPTS)/{speed}"])
            af_parts.append(_atempo_chain(speed))

        vf_parts.extend([f"fps={fps}", "format=yuv420p"])

        # The in-point belongs to the source. The output limit is in retimed frames.
        if duration_sec > 0:
            frames = max(1, round(duration_sec / speed * fps))
            cmd.extend(["-t", f"{frames / fps:.6f}"])

        cmd.extend(["-vf", ",".join(vf_parts)])
        if af_parts:
            cmd.extend(["-af", ",".join(af_parts)])
        if not has_audio:
            cmd.extend(["-map", "0:v", "-map", "1:a"])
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
        timings = [(dur, trans, tdur) for _, dur, trans, tdur in segments]

        for idx, start_frame, overlap_frames, prev_trans in _iter_xfade_boundaries(
            timings, fps=fps, all_hard=False
        ):
            if idx == 0:
                continue
            offset = start_frame / fps
            overlap = overlap_frames / fps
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
        click_track_path: Path | None = None,
    ) -> list[str]:
        """Mix BGM with native game audio, optional gunshot ducking, and optional beat clicks."""
        fade_out_dur = min(2.0, max(0.5, total_duration_sec * 0.15))
        fade_out_start = max(0.0, total_duration_sec - fade_out_dur)

        bgm_chain = (
            f"[1:a]atrim=start={bgm_offset_sec:.3f}:duration={total_duration_sec:.3f},"
            f"asetpts=PTS-STARTPTS,"
            f"volume={bgm_volume:.3f},"
            f"afade=t=in:st=0:d=0.6,"
            f"afade=t=out:st={fade_out_start:.3f}:d={fade_out_dur:.3f}[bgm]"
        )
        click_chain = ";[2:a]volume=0.55[click]" if click_track_path is not None else ""
        mix_inputs = 3 if click_track_path is not None else 2
        click_ref = "[click]" if click_track_path is not None else ""

        if duck_on_kills:
            filter_complex = (
                f"{bgm_chain}{click_chain};"
                f"[0:a]volume={game_volume:.3f},asplit=2[g_sc][g_mix];"
                f"[bgm][g_sc]sidechaincompress=threshold=0.06:ratio=3.5:attack=10:release=220[bgm_duck];"
                f"[g_mix][bgm_duck]{click_ref}amix=inputs={mix_inputs}:"
                f"duration=first:dropout_transition=2:normalize=0,"
                f"alimiter=limit=0.95:attack=5:release=50[aout]"
            )
        else:
            filter_complex = (
                f"{bgm_chain}{click_chain};"
                f"[0:a]volume={game_volume:.3f}[g_mix];"
                f"[g_mix][bgm]{click_ref}amix=inputs={mix_inputs}:"
                f"duration=first:dropout_transition=2:normalize=0,"
                f"alimiter=limit=0.95:attack=5:release=50[aout]"
            )

        cmd = [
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
        ]
        if click_track_path is not None:
            cmd.extend(["-i", str(click_track_path)])
        cmd.extend(
            [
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
        )
        return cmd

    def _run_checked(self, cmd: list[str]) -> None:
        run_ffmpeg_checked(cmd, runner=self._runner, label="FFmpeg produce command")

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
        click_track_path: Path | None = None,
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
        fps = self.config.fps or 60
        for idx, clip in enumerate(active, start=1):
            src = Path(clip.source_path)
            if not dry_run and not src.exists():
                raise FileNotFoundError(f"未找到片段原片: {src}")
            safe_id = sanitize_filename_token(clip.clip_id)
            prep_mp4 = safe_staging_path(staging, f"{idx:02d}_{safe_id}.mp4")
            has_audio = (
                True
                if dry_run
                else probe_has_audio(src, ffprobe_bin=self.config.ffprobe_path)
            )
            cmd = self.build_prepare_clip_command(
                src,
                prep_mp4,
                trim_start_sec=clip.trim_start_sec,
                duration_sec=clip.duration_sec,
                speed=clip.speed,
                encoder=encoder,
                tail_slowmo_sec=clip.tail_slowmo_sec,
                tail_slowmo_speed=clip.tail_slowmo_speed,
                has_audio=has_audio,
            )
            commands.append(cmd)
            if not dry_run:
                self._run_checked(cmd)
            eff_dur = _clip_output_duration_sec(clip, fps=fps)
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
            concat_file = write_concat_list(
                staging / "director_concat.txt",
                [seg_path for seg_path, _, _, _ in segments],
            )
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
                click_track_path=click_track_path,
            )
            commands.append(bgm_cmd)
            if not dry_run:
                self._run_checked(bgm_cmd)
                self._video_duration(final_path, check_audio=True)

        plan.final_output_path = str(final_path)
        return final_path, commands
