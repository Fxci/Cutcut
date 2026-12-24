"""Audio beat/drop analysis, FFmpeg scene-cut detection, and visual contact-sheet generation."""

from __future__ import annotations

import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

import numpy as np

from cutcut.director.models import AudioAnalysis, ShotCutSummary
from cutcut.models import HighlightClip

_PTS_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")

BytesRunner = Callable[[list[str]], subprocess.CompletedProcess[bytes]]
TextRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def _run_bytes(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(cmd, capture_output=True, check=False)


def _run_text(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def analyze_waveform(
    samples: np.ndarray,
    sample_rate: int = 22050,
    *,
    audio_path: str = "",
) -> AudioAnalysis:
    """Compute BPM, beat grid, energy drop, and high-energy sections using pure NumPy STFT."""
    if samples.size == 0 or sample_rate <= 0:
        return AudioAnalysis(audio_path=audio_path, duration_sec=0.0, bpm=120.0)

    x = np.asarray(samples, dtype=np.float32)
    duration_sec = round(float(x.size) / float(sample_rate), 3)

    win_size = 1024
    hop_size = 512
    if x.size < win_size * 2:
        return AudioAnalysis(audio_path=audio_path, duration_sec=duration_sec, bpm=120.0)

    num_frames = 1 + (x.size - win_size) // hop_size
    frame_rate = sample_rate / hop_size

    # Vectorized strided framing + Hann-windowed STFT magnitude
    stride = x.strides[0]
    frames = np.lib.stride_tricks.as_strided(
        x,
        shape=(num_frames, win_size),
        strides=(hop_size * stride, stride),
    )
    window = np.hanning(win_size).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames * window, axis=1))

    # Positive spectral flux onset envelope
    diff = np.diff(spec, axis=0, prepend=spec[:1])
    flux = np.maximum(0.0, diff).sum(axis=1)

    # Subtract local mean to isolate transient attacks (kicks/snares)
    smooth_len = max(3, round(frame_rate * 0.4))
    kernel = np.ones(smooth_len, dtype=np.float32) / smooth_len
    local_mean = np.convolve(flux, kernel, mode="same")
    onset = np.maximum(0.0, flux - local_mean)
    max_onset = float(onset.max())
    if max_onset > 1e-8:
        onset = onset / max_onset

    # Tempo estimation via weighted autocorrelation in [70, 185] BPM
    bpm = 120.0
    min_lag = max(1, round(frame_rate * 60.0 / 185.0))
    max_lag = min(num_frames // 2, round(frame_rate * 60.0 / 70.0))

    if max_lag > min_lag and max_onset > 1e-8:
        centered = onset - float(onset.mean())
        n_fft = 1 << (2 * num_frames - 1).bit_length()
        ac = np.fft.irfft(np.abs(np.fft.rfft(centered, n=n_fft)) ** 2, n=n_fft)[: max_lag + 1]
        lags = np.arange(min_lag, max_lag + 1, dtype=np.float64)
        cand_bpms = (frame_rate * 60.0) / lags
        # Gentle Gaussian prior around 125 BPM to resist half/double-time octave ambiguity
        prior = np.exp(-0.5 * ((np.log2(cand_bpms / 125.0)) / 0.55) ** 2)
        scores = np.maximum(0.0, ac[min_lag : max_lag + 1]) * prior
        if float(scores.max()) > 0.0:
            best_idx = int(np.argmax(scores))
            bpm = round(float(cand_bpms[best_idx]), 1)

    # Beat grid alignment snapped to local onset peaks
    period = (frame_rate * 60.0) / max(bpm, 40.0)
    beats_sec: list[float] = []
    if period >= 2.0 and num_frames > int(period):
        step_int = max(1, round(period))
        best_phase = 0
        best_phase_score = -1.0
        for phase in range(step_int):
            phase_score = float(onset[phase::step_int].sum())
            if phase_score > best_phase_score:
                best_phase_score = phase_score
                best_phase = phase

        search_rad = max(1, round(period * 0.16))
        pos = float(best_phase)
        while pos < num_frames:
            center = round(pos)
            lo = max(0, center - search_rad)
            hi = min(num_frames, center + search_rad + 1)
            local_peak = lo + int(np.argmax(onset[lo:hi]))
            beat_t = round(local_peak / frame_rate, 3)
            if not beats_sec or beat_t - beats_sec[-1] >= (60.0 / bpm) * 0.5:
                beats_sec.append(beat_t)
            pos = local_peak + period

    # RMS energy curve for Drop & high-energy window detection
    rms = np.sqrt(np.mean(frames**2, axis=1) + 1e-12)
    win_2s = max(3, round(frame_rate * 2.0))
    rms_smooth = np.convolve(rms, np.ones(win_2s, dtype=np.float32) / win_2s, mode="same")

    drop_sec: float | None = None
    if num_frames > win_2s * 2:
        start_idx = int(num_frames * 0.1)
        end_idx = int(num_frames * 0.85)
        if end_idx > start_idx + win_2s:
            after = rms_smooth[start_idx + win_2s : end_idx]
            before = rms_smooth[start_idx : end_idx - win_2s]
            delta = after - before
            drop_score = np.maximum(0.0, delta) * after
            if float(drop_score.max()) > 1e-8:
                drop_frame = start_idx + win_2s + int(np.argmax(drop_score))
                drop_sec = round(drop_frame / frame_rate, 2)

    high_energy_windows: list[tuple[float, float]] = []
    threshold = float(np.percentile(rms_smooth, 70))
    if threshold > 1e-6:
        in_win = False
        win_start = 0
        for idx, val in enumerate(rms_smooth):
            if val >= threshold and not in_win:
                in_win = True
                win_start = idx
            elif val < threshold and in_win:
                in_win = False
                if (idx - win_start) / frame_rate >= 3.0:
                    high_energy_windows.append(
                        (round(win_start / frame_rate, 2), round(idx / frame_rate, 2))
                    )
        if in_win and (num_frames - win_start) / frame_rate >= 3.0:
            high_energy_windows.append(
                (round(win_start / frame_rate, 2), round(num_frames / frame_rate, 2))
            )

    return AudioAnalysis(
        audio_path=audio_path,
        duration_sec=duration_sec,
        bpm=bpm,
        beats_sec=beats_sec,
        drop_sec=drop_sec,
        high_energy_windows=high_energy_windows,
    )


def analyze_audio(
    audio_path: str | Path,
    *,
    ffmpeg_path: str = "ffmpeg",
    sample_rate: int = 22050,
    runner: BytesRunner = _run_bytes,
) -> AudioAnalysis:
    """Decode any audio/video file via FFmpeg PCM pipe and extract beats/BPM/drop."""
    path = Path(audio_path)
    if not path.exists():
        raise FileNotFoundError(f"Audio file not found: {path}")

    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "f32le",
        "pipe:1",
    ]
    proc = runner(cmd)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg audio decode failed for {path}: {err}")

    samples = np.frombuffer(proc.stdout, dtype=np.float32)
    return analyze_waveform(samples, sample_rate=sample_rate, audio_path=str(path.resolve()))


def _parse_duration_from_ffmpeg(stderr: str) -> float:
    match = _DURATION_RE.search(stderr)
    if not match:
        return 0.0
    hours, mins, secs = int(match.group(1)), int(match.group(2)), float(match.group(3))
    return round(hours * 3600 + mins * 60 + secs, 2)


def detect_scene_cuts(
    video_path: str | Path,
    *,
    threshold: float = 0.35,
    ffmpeg_path: str = "ffmpeg",
    text_runner: TextRunner = _run_text,
    bytes_runner: BytesRunner = _run_bytes,
) -> ShotCutSummary:
    """Detect editorial shot boundaries and BGM tempo of a reference fragmovie via FFmpeg."""
    path = Path(video_path)
    if not path.exists():
        raise FileNotFoundError(f"Reference video not found: {path}")

    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-i",
        str(path),
        "-vf",
        f"select='gt(scene,{threshold:.2f})',showinfo",
        "-f",
        "null",
        "-",
    ]
    proc = text_runner(cmd)
    stderr = proc.stderr or ""
    duration_sec = _parse_duration_from_ffmpeg(stderr)
    cuts = [round(float(m), 3) for m in _PTS_RE.findall(stderr)]

    # Deduplicate cuts closer than 0.25s (flashes often trigger two adjacent frames)
    deduped: list[float] = []
    for t in sorted(cuts):
        if not deduped or t - deduped[-1] >= 0.25:
            deduped.append(t)

    shot_count = len(deduped) + 1
    avg_shot = round(duration_sec / shot_count, 2) if duration_sec > 0 else 0.0

    bpm: float | None = None
    drop_sec: float | None = None
    try:
        audio = analyze_audio(path, ffmpeg_path=ffmpeg_path, runner=bytes_runner)
        bpm = audio.bpm
        drop_sec = audio.drop_sec
        if duration_sec <= 0:
            duration_sec = audio.duration_sec
    except Exception:
        pass

    return ShotCutSummary(
        video_path=str(path.resolve()),
        duration_sec=duration_sec,
        cuts_sec=deduped,
        avg_shot_sec=avg_shot,
        bpm=bpm,
        drop_sec=drop_sec,
    )


def build_contact_sheet(
    clips: list[HighlightClip],
    output_image: str | Path,
    *,
    ffmpeg_path: str = "ffmpeg",
    thumb_width: int = 320,
    thumb_height: int = 180,
    max_clips: int = 8,
    runner: BytesRunner = _run_bytes,
) -> Path | None:
    """Extract 3 representative keyframes per clip and stitch a labeled grid for AI Director."""
    from PIL import Image, ImageDraw

    candidates = [
        c for c in clips if c.selected and c.recorded_path and Path(c.recorded_path).exists()
    ][:max_clips]
    if not candidates:
        return None

    cols = 3
    rows = len(candidates)
    label_h = 26
    pad = 8
    sheet_w = cols * thumb_width + (cols + 1) * pad
    sheet_h = rows * (thumb_height + label_h) + (rows + 1) * pad

    sheet = Image.new("RGB", (sheet_w, sheet_h), color=(14, 18, 26))
    draw = ImageDraw.Draw(sheet)

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        extracted_any = False

        for row_idx, clip in enumerate(candidates):
            assert clip.recorded_path is not None
            trim_in = max(0.0, clip.trim_start_sec)
            mid_off = (
                clip.kill_markers[0].offset_sec
                if clip.kill_markers
                else clip.duration_sec * 0.5
            )
            sample_times = [
                trim_in + min(0.5, clip.duration_sec * 0.15),
                trim_in + max(0.0, min(clip.duration_sec - 0.2, mid_off)),
                trim_in + max(0.0, clip.duration_sec - 0.5),
            ]

            y_top = pad + row_idx * (thumb_height + label_h + pad)
            header = f"{clip.clip_id} | {clip.title} ({clip.duration_sec:.1f}s)"
            draw.text((pad + 4, y_top + 4), header[:90], fill=(226, 232, 240))

            for col_idx, ts in enumerate(sample_times):
                frame_file = tmp_root / f"r{row_idx}_c{col_idx}.jpg"
                cmd = [
                    ffmpeg_path,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{ts:.3f}",
                    "-i",
                    str(clip.recorded_path),
                    "-vframes",
                    "1",
                    "-vf",
                    f"scale={thumb_width}:{thumb_height}:force_original_aspect_ratio=decrease,"
                    f"pad={thumb_width}:{thumb_height}:(ow-iw)/2:(oh-ih)/2",
                    str(frame_file),
                ]
                proc = runner(cmd)
                x_left = pad + col_idx * (thumb_width + pad)
                if proc.returncode == 0 and frame_file.exists():
                    with Image.open(frame_file) as img:
                        sheet.paste(img.convert("RGB"), (x_left, y_top + label_h))
                        extracted_any = True
                else:
                    box = [
                        x_left,
                        y_top + label_h,
                        x_left + thumb_width,
                        y_top + label_h + thumb_height,
                    ]
                    draw.rectangle(box, outline=(56, 70, 96), fill=(24, 30, 42))

        if not extracted_any:
            return None

    out_path = Path(output_image)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="JPEG", quality=85)
    return out_path


def build_contact_sheets(
    clips: list[HighlightClip],
    output_image: str | Path,
    *,
    ffmpeg_path: str = "ffmpeg",
    thumb_width: int = 320,
    thumb_height: int = 180,
    clips_per_sheet: int = 8,
    runner: BytesRunner = _run_bytes,
) -> list[Path]:
    """Generate one or more paginated contact sheets covering all recorded selected clips."""
    candidates = [
        c for c in clips if c.selected and c.recorded_path and Path(c.recorded_path).exists()
    ]
    if not candidates:
        return []

    per_sheet = max(1, clips_per_sheet)
    base = Path(output_image)
    if len(candidates) <= per_sheet:
        single = build_contact_sheet(
            candidates,
            base,
            ffmpeg_path=ffmpeg_path,
            thumb_width=thumb_width,
            thumb_height=thumb_height,
            max_clips=per_sheet,
            runner=runner,
        )
        return [single] if single is not None else []

    sheets: list[Path] = []
    for page_idx, start in enumerate(range(0, len(candidates), per_sheet), start=1):
        chunk = candidates[start : start + per_sheet]
        page_path = base.with_name(f"{base.stem}_p{page_idx}{base.suffix}")
        built = build_contact_sheet(
            chunk,
            page_path,
            ffmpeg_path=ffmpeg_path,
            thumb_width=thumb_width,
            thumb_height=thumb_height,
            max_clips=per_sheet,
            runner=runner,
        )
        if built is not None:
            sheets.append(built)
    return sheets
