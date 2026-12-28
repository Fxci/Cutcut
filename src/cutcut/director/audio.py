"""Audio beat/drop analysis, FFmpeg scene-cut detection, and visual contact-sheet generation."""

from __future__ import annotations

import re
import subprocess
import tempfile
import threading
import wave
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from cutcut.director.models import AudioAnalysis, ShotCutSummary
from cutcut.models import HighlightClip

CONTACT_SHEET_THUMB_WIDTH = 320
CONTACT_SHEET_THUMB_HEIGHT = 180
CONTACT_SHEET_LABEL_HEIGHT = 26
CONTACT_SHEET_PAD = 8
CONTACT_SHEET_CLIPS_PER_SHEET = 8

_PTS_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_STFT_CHUNK_FRAMES = 2048
_AUDIO_CACHE_MAXSIZE = 8
_AUDIO_CACHE: OrderedDict[tuple[str, int, int, int], AudioAnalysis] = OrderedDict()
_AUDIO_CACHE_LOCK = threading.Lock()

BytesRunner = Callable[[list[str]], subprocess.CompletedProcess[bytes]]
TextRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def _run_bytes(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(cmd, capture_output=True, check=False)


def _run_text(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _track_beats_dp(onset: np.ndarray, period: float, frame_rate: float) -> list[int]:
    """Ellis-style dynamic programming beat tracker for drift-free pulse locking."""
    n = int(onset.size)
    if period < 4.0 or n <= int(period):
        return []

    tau_min = max(2, round(period * 0.5))
    tau_max = min(n - 1, round(period * 1.5))
    if tau_max <= tau_min:
        return []

    taus = np.arange(tau_min, tau_max + 1, dtype=np.int32)
    # Tight quadratic tempo penalty resists vocal off-beats while allowing micro-drift
    penalty = 18.0 * (np.log(taus.astype(np.float64) / period) ** 2)

    score = onset.astype(np.float64).copy()
    back = np.full(n, -1, dtype=np.int32)

    for t in range(tau_min, n):
        hi_len = min(t, tau_max) - tau_min + 1
        prev_idx = t - taus[:hi_len]
        cand = score[prev_idx] - penalty[:hi_len]
        best_rel = int(np.argmax(cand))
        best_val = float(cand[best_rel])
        if best_val > 0.0:
            score[t] += best_val
            back[t] = int(prev_idx[best_rel])

    tail_start = max(0, n - round(period * 1.5))
    best_end = tail_start + int(np.argmax(score[tail_start:]))

    frames: list[int] = []
    cur = best_end
    while cur >= 0:
        frames.append(cur)
        cur = int(back[cur])
    frames.reverse()

    # Refine each DP frame onto its immediate local peak (±2 frames ≈ ±23ms)
    refined: list[int] = []
    min_gap = max(1, round(period * 0.5))
    for f in frames:
        lo = max(0, f - 2)
        hi = min(n, f + 3)
        peak = lo + int(np.argmax(onset[lo:hi]))
        if not refined or peak - refined[-1] >= min_gap:
            refined.append(peak)
    return refined


def _select_strong_beats(
    beat_frames: list[int],
    onset: np.ndarray,
    bass_onset: np.ndarray,
    frame_rate: float,
) -> list[float]:
    """Identify 4/4 downbeats and punchy kick accents for priority kill/cut alignment."""
    if not beat_frames:
        return []

    n = int(onset.size)
    strengths = np.empty(len(beat_frames), dtype=np.float64)
    for i, f in enumerate(beat_frames):
        lo = max(0, f - 2)
        hi = min(n, f + 3)
        strengths[i] = 0.65 * float(bass_onset[lo:hi].max()) + 0.35 * float(onset[lo:hi].max())

    if len(beat_frames) < 4:
        return [round(f / frame_rate, 3) for f in beat_frames]

    phase_scores = [float(strengths[p::4].mean()) for p in range(4)]
    downbeat_phase = int(np.argmax(phase_scores))
    accent_thresh = float(np.percentile(strengths, 78))

    strong: list[float] = []
    for idx, f in enumerate(beat_frames):
        if idx % 4 == downbeat_phase or strengths[idx] >= accent_thresh:
            strong.append(round(f / frame_rate, 3))
    return strong


def analyze_waveform(
    samples: np.ndarray,
    sample_rate: int = 22050,
    *,
    audio_path: str = "",
) -> AudioAnalysis:
    """Compute BPM, DP beat grid, strong beats, and Drop using bass-weighted NumPy STFT."""
    if samples.size == 0 or sample_rate <= 0:
        return AudioAnalysis(audio_path=audio_path, duration_sec=0.0, bpm=120.0)

    x = np.ascontiguousarray(samples, dtype=np.float32)
    duration_sec = round(float(x.size) / float(sample_rate), 3)

    win_size = 1024
    hop_size = 256
    if x.size < win_size * 2:
        return AudioAnalysis(audio_path=audio_path, duration_sec=duration_sec, bpm=120.0)

    num_frames = 1 + (x.size - win_size) // hop_size
    frame_rate = sample_rate / hop_size

    # Strided view + chunked Hann-windowed STFT to cap peak RAM while preserving parity
    stride = x.strides[0]
    frames = np.lib.stride_tricks.as_strided(
        x,
        shape=(num_frames, win_size),
        strides=(hop_size * stride, stride),
    )
    window = np.hanning(win_size).astype(np.float32)
    freqs = np.fft.rfftfreq(win_size, d=1.0 / sample_rate)

    # Log-compressed spectral flux weighted toward kick (40-180Hz) & snare (180-2500Hz)
    # so vocals and hi-hats do not pull beats off the real drum groove.
    band_weights = np.zeros_like(freqs, dtype=np.float32)
    bass_mask = (freqs >= 40.0) & (freqs < 180.0)
    mid_mask = (freqs >= 180.0) & (freqs < 2500.0)
    high_mask = (freqs >= 2500.0) & (freqs <= 8000.0)
    band_weights[bass_mask] = 3.0
    band_weights[mid_mask] = 1.2
    band_weights[high_mask] = 0.4
    has_bass = bool(bass_mask.any())

    flux = np.empty(num_frames, dtype=np.float32)
    bass_flux = np.empty(num_frames, dtype=np.float32) if has_bass else flux
    rms = np.empty(num_frames, dtype=np.float32)
    bass_rms = np.empty(num_frames, dtype=np.float32) if has_bass else rms

    prev_log: np.ndarray | None = None
    for start in range(0, num_frames, _STFT_CHUNK_FRAMES):
        end = min(start + _STFT_CHUNK_FRAMES, num_frames)
        chunk = frames[start:end]
        spec_chunk = np.abs(np.fft.rfft(chunk * window, axis=1))
        log_chunk = np.log1p(10.0 * spec_chunk)
        prepend = log_chunk[:1] if prev_log is None else prev_log
        diff_chunk = np.maximum(0.0, np.diff(log_chunk, axis=0, prepend=prepend))
        prev_log = log_chunk[-1:].copy()

        flux[start:end] = diff_chunk @ band_weights
        rms[start:end] = np.sqrt(np.mean(chunk**2, axis=1) + 1e-12)
        if has_bass:
            bass_flux[start:end] = diff_chunk[:, bass_mask].sum(axis=1)
            bass_rms[start:end] = np.sqrt(np.mean(spec_chunk[:, bass_mask] ** 2, axis=1) + 1e-12)

    smooth_len = max(3, round(frame_rate * 0.4))
    kernel = np.ones(smooth_len, dtype=np.float32) / smooth_len

    onset = np.maximum(0.0, flux - np.convolve(flux, kernel, mode="same"))
    max_onset = float(onset.max())
    if max_onset > 1e-8:
        onset = onset / max_onset

    bass_onset = np.maximum(0.0, bass_flux - np.convolve(bass_flux, kernel, mode="same"))
    max_bass = float(bass_onset.max())
    if max_bass > 1e-8:
        bass_onset = bass_onset / max_bass

    # Tempo estimation via harmonic-reinforced autocorrelation + parabolic peak refinement
    bpm = 120.0
    min_lag = max(2, round(frame_rate * 60.0 / 185.0))
    max_lag = min(num_frames // 2, round(frame_rate * 60.0 / 70.0))

    if max_lag > min_lag and max_onset > 1e-8:
        centered = onset - float(onset.mean())
        n_fft = 1 << (2 * num_frames - 1).bit_length()
        ac = np.fft.irfft(np.abs(np.fft.rfft(centered, n=n_fft)) ** 2, n=n_fft)
        lags = np.arange(min_lag, max_lag + 1, dtype=np.float64)
        base_ac = np.maximum(0.0, ac[min_lag : max_lag + 1])
        # Reinforce lag with its 2x bar-multiple to suppress off-beat sub-peaks
        harm_ac = np.zeros_like(base_ac)
        for i, lag in enumerate(range(min_lag, max_lag + 1)):
            if lag * 2 < num_frames:
                harm_ac[i] = max(0.0, float(ac[lag * 2]))
        cand_bpms = (frame_rate * 60.0) / lags
        prior = np.exp(-0.5 * ((np.log2(cand_bpms / 120.0)) / 0.60) ** 2)
        scores = (base_ac + 0.35 * harm_ac) * prior
        if float(scores.max()) > 0.0:
            best_rel = int(np.argmax(scores))
            refined_lag = float(min_lag + best_rel)
            if 0 < best_rel < len(scores) - 1:
                y_l = float(scores[best_rel - 1])
                y_c = float(scores[best_rel])
                y_r = float(scores[best_rel + 1])
                denom = y_l - 2.0 * y_c + y_r
                if abs(denom) > 1e-12:
                    delta = max(-0.5, min(0.5, 0.5 * (y_l - y_r) / denom))
                    refined_lag += delta
            bpm = round(float((frame_rate * 60.0) / refined_lag), 1)

    period = (frame_rate * 60.0) / max(bpm, 40.0)
    beat_frames = _track_beats_dp(onset, period, frame_rate)
    beats_sec = [round(f / frame_rate, 3) for f in beat_frames]
    strong_beats_sec = _select_strong_beats(beat_frames, onset, bass_onset, frame_rate)

    # Combined full-band + low-end RMS energy curve for Drop & high-energy windows
    rms_norm = rms / max(float(rms.max()), 1e-8)
    bass_norm = bass_rms / max(float(bass_rms.max()), 1e-8)
    energy = 0.55 * rms_norm + 0.45 * bass_norm

    win_2s = max(3, round(frame_rate * 2.0))
    rms_smooth = np.convolve(energy, np.ones(win_2s, dtype=np.float32) / win_2s, mode="same")

    # Causal pre/post window contrast pins the exact Drop onset instead of a centered-window lag
    drop_sec: float | None = None
    pre_len = min(max(3, round(frame_rate * 2.5)), max(3, num_frames // 4))
    post_len = min(max(3, round(frame_rate * 1.5)), max(3, num_frames // 5))
    if num_frames > pre_len + post_len + 4:
        start_idx = max(pre_len, int(num_frames * 0.1))
        end_idx = min(num_frames - post_len, int(num_frames * 0.85))
        if end_idx > start_idx:
            cs = np.concatenate(([0.0], np.cumsum(energy, dtype=np.float64)))
            idx = np.arange(start_idx, end_idx)
            before = (cs[idx] - cs[idx - pre_len]) / pre_len
            after = (cs[idx + post_len] - cs[idx]) / post_len
            delta = after - before
            drop_score = np.maximum(0.0, delta) * after
            if float(drop_score.max()) > 1e-8:
                drop_frame = start_idx + int(np.argmax(drop_score))
                raw_drop = round(drop_frame / frame_rate, 3)
                snapped = None
                if strong_beats_sec:
                    nearest_strong = min(strong_beats_sec, key=lambda b: abs(b - raw_drop))
                    if abs(nearest_strong - raw_drop) <= 0.40:
                        snapped = round(nearest_strong, 3)
                if snapped is None and beats_sec:
                    nearest = min(beats_sec, key=lambda b: abs(b - raw_drop))
                    if abs(nearest - raw_drop) <= 0.35:
                        snapped = round(nearest, 3)
                drop_sec = snapped if snapped is not None else raw_drop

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
        strong_beats_sec=strong_beats_sec,
        drop_sec=drop_sec,
        high_energy_windows=high_energy_windows,
    )


def synthesize_click_track_wav(
    output_wav: str | Path,
    *,
    duration_sec: float,
    beats_sec: list[float],
    strong_beats_sec: list[float] | None = None,
    offset_sec: float = 0.0,
    sample_rate: int = 48000,
) -> Path:
    """Synthesize a crisp stereo click track WAV for audible beat-sync verification."""
    total_samples = max(1, round(duration_sec * sample_rate))
    mono = np.zeros(total_samples, dtype=np.float32)

    click_len = round(0.025 * sample_rate)
    t_click = np.arange(click_len, dtype=np.float32) / sample_rate
    env = np.exp(-t_click / 0.0055).astype(np.float32)
    reg_click = (0.45 * np.sin(2.0 * np.pi * 1000.0 * t_click) * env).astype(np.float32)
    strong_click = (0.75 * np.sin(2.0 * np.pi * 1650.0 * t_click) * env).astype(np.float32)

    strong_set = {round(b, 3) for b in (strong_beats_sec or ())}
    for beat in beats_sec:
        rel = beat - offset_sec
        if rel < 0.0 or rel >= duration_sec:
            continue
        start = round(rel * sample_rate)
        end = min(total_samples, start + click_len)
        if end <= start:
            continue
        pulse = strong_click if round(beat, 3) in strong_set else reg_click
        mono[start:end] += pulse[: end - start]

    pcm = np.clip(mono, -1.0, 1.0)
    int16 = (pcm * 32767.0).astype("<i2")
    stereo = np.repeat(int16[:, None], 2, axis=1)

    out = Path(output_wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(stereo.tobytes())
    return out


def analyze_audio(
    audio_path: str | Path,
    *,
    ffmpeg_path: str = "ffmpeg",
    sample_rate: int = 22050,
    runner: BytesRunner | None = None,
) -> AudioAnalysis:
    """Decode any audio/video file via FFmpeg PCM pipe and extract beats/BPM/drop."""
    path = Path(audio_path)
    if not path.exists():
        raise FileNotFoundError(f"Audio file not found: {path}")

    resolved = path.resolve()
    use_cache = runner is None or runner is _run_bytes
    active_runner = _run_bytes if runner is None else runner

    cache_key: tuple[str, int, int, int] | None = None
    if use_cache:
        st = resolved.stat()
        cache_key = (str(resolved), st.st_size, st.st_mtime_ns, sample_rate)
        with _AUDIO_CACHE_LOCK:
            cached = _AUDIO_CACHE.get(cache_key)
            if cached is not None:
                _AUDIO_CACHE.move_to_end(cache_key)
                return cached.model_copy(deep=True)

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
    proc = active_runner(cmd)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg audio decode failed for {path}: {err}")

    raw = proc.stdout or b""
    samples = np.frombuffer(raw[: len(raw) - (len(raw) % 4)], dtype=np.float32)
    result = analyze_waveform(samples, sample_rate=sample_rate, audio_path=str(resolved))

    if cache_key is not None:
        with _AUDIO_CACHE_LOCK:
            _AUDIO_CACHE[cache_key] = result.model_copy(deep=True)
            _AUDIO_CACHE.move_to_end(cache_key)
            while len(_AUDIO_CACHE) > _AUDIO_CACHE_MAXSIZE:
                _AUDIO_CACHE.popitem(last=False)

    return result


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
    bytes_runner: BytesRunner | None = None,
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
    thumb_width: int = CONTACT_SHEET_THUMB_WIDTH,
    thumb_height: int = CONTACT_SHEET_THUMB_HEIGHT,
    max_clips: int = CONTACT_SHEET_CLIPS_PER_SHEET,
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
    label_h = CONTACT_SHEET_LABEL_HEIGHT
    pad = CONTACT_SHEET_PAD
    sheet_w = cols * thumb_width + (cols + 1) * pad
    sheet_h = rows * (thumb_height + label_h) + (rows + 1) * pad

    sheet = Image.new("RGB", (sheet_w, sheet_h), color=(14, 18, 26))
    draw = ImageDraw.Draw(sheet)

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        tasks: list[tuple[int, int, Path, list[str]]] = []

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
                tasks.append((row_idx, col_idx, frame_file, cmd))

        with ThreadPoolExecutor(max_workers=min(6, len(tasks))) as pool:
            procs = list(pool.map(lambda t: runner(t[3]), tasks))

        extracted_any = False
        for (row_idx, col_idx, frame_file, _), proc in zip(tasks, procs, strict=True):
            y_top = pad + row_idx * (thumb_height + label_h + pad)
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
    thumb_width: int = CONTACT_SHEET_THUMB_WIDTH,
    thumb_height: int = CONTACT_SHEET_THUMB_HEIGHT,
    clips_per_sheet: int = CONTACT_SHEET_CLIPS_PER_SHEET,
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
