"""Audio mixing, automatic speech ducking, ending music elevation, manual keyframes, and waveform peaks."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Optional

import numpy as np
import soundfile as sf

from clipify.platform.ffmpeg_env import get_ffmpeg_bin, get_ffprobe_bin

ALLOWED_AUDIO_EXTENSIONS = {".mp3", ".wav", ".aac", ".m4a", ".flac", ".ogg", ".opus", ".webm", ".wma", ".mp4"}
SAMPLE_RATE = 48000


def default_editor_settings(subtitle_enabled: bool = True, subtitle_style: str = "gold_pop", clip_duration: float = 15.0) -> dict[str, Any]:
    return {
        "subtitles_enabled": bool(subtitle_enabled),
        "subtitle_style": str(subtitle_style or "gold_pop"),
        "original_volume": 100,
        "music_file": None,
        "music_filename": None,
        "music_duration": 0.0,
        "music_volume": 35,
        "music_muted": False,
        "music_trim_start": 0.0,
        "music_trim_end": 0.0,
        "music_start_offset": 0.0,
        "music_loop": True,
        "music_fade_in": 0.5,
        "music_fade_out": 1.0,
        "ducking_enabled": True,
        "ducking_volume": 12,
        "ending_elevation_enabled": False,
        "ending_elevation_start": round(max(0.0, clip_duration - 4.0), 2),
        "ending_elevation_target": 75,
        "keyframes": [],
        "audio_segments": [],
    }


def probe_audio_duration(audio_path: str | Path) -> float:
    ffprobe = get_ffprobe_bin()
    cmd = [
        ffprobe, "-v", "quiet",
        "-show_entries", "format=duration",
        "-of", "csv=p=0",
        str(audio_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    try:
        return max(0.0, float((res.stdout or "0").strip()))
    except ValueError:
        return 0.0


def decode_audio_to_stereo_f32(
    input_path: str | Path,
    out_wav: str | Path,
    start_s: Optional[float] = None,
    duration_s: Optional[float] = None,
) -> tuple[np.ndarray, int]:
    """Decode any media file's audio stream to 48 kHz stereo float32 numpy array."""
    ffmpeg = get_ffmpeg_bin()
    out = Path(out_wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    if start_s is not None and start_s > 0:
        cmd += ["-ss", f"{float(start_s):.3f}"]
    if duration_s is not None and duration_s > 0:
        cmd += ["-t", f"{float(duration_s):.3f}"]
    cmd += [
        "-i", str(input_path),
        "-vn", "-acodec", "pcm_f32le", "-ar", str(SAMPLE_RATE), "-ac", "2",
        str(out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
    if res.returncode != 0 or not out.is_file():
        # Return silence if input has no audio stream
        n = int(round(max(0.2, float(duration_s or 1.0)) * SAMPLE_RATE))
        return np.zeros((n, 2), dtype=np.float32), SAMPLE_RATE
    data, sr = sf.read(str(out), dtype="float32", always_2d=True)
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    return data, sr


def compute_waveform_peaks(audio_data: np.ndarray, bins: int = 180) -> list[float]:
    """Downsample stereo/mono audio into normalized [0..1] peak bins for UI visualization."""
    if audio_data.size == 0 or bins <= 0:
        return [0.0] * max(1, bins)
    mono = np.mean(np.abs(audio_data), axis=1) if audio_data.ndim == 2 else np.abs(audio_data)
    n = len(mono)
    if n < bins:
        vals = np.interp(np.linspace(0, max(0, n - 1), bins), np.arange(n), mono)
    else:
        edges = np.linspace(0, n, bins + 1, dtype=int)
        vals = np.array([float(np.max(mono[edges[i]:max(edges[i] + 1, edges[i + 1])])) for i in range(bins)], dtype=np.float32)
    peak = float(np.max(vals)) if vals.size else 0.0
    if peak > 1e-6:
        vals = vals / peak
    return [round(float(v), 3) for v in np.clip(vals, 0.0, 1.0)]


def extract_speech_intervals(
    words: list[dict[str, Any]],
    audio_data: Optional[np.ndarray] = None,
    sr: int = SAMPLE_RATE,
    merge_gap: float = 0.35,
    pad_s: float = 0.08,
) -> list[tuple[float, float]]:
    """Build merged (start, end) speech intervals from transcript words, with RMS audio fallback."""
    intervals: list[tuple[float, float]] = []
    if words:
        sorted_w = sorted(words, key=lambda w: float(w.get("start", 0.0)))
        for w in sorted_w:
            s = max(0.0, float(w.get("start", 0.0)) - pad_s)
            e = max(s + 0.05, float(w.get("end", s + 0.1)) + pad_s)
            if intervals and s <= intervals[-1][1] + merge_gap:
                intervals[-1] = (intervals[-1][0], max(intervals[-1][1], e))
            else:
                intervals.append((round(s, 3), round(e, 3)))
        if intervals:
            return intervals

    # Fallback: RMS energy speech activity detection on original clip audio
    if audio_data is None or audio_data.size == 0:
        return []
    mono = np.mean(audio_data, axis=1) if audio_data.ndim == 2 else audio_data
    hop = int(sr * 0.05)  # 50 ms frames
    if hop <= 0 or len(mono) < hop:
        return []
    n_frames = len(mono) // hop
    frames = mono[: n_frames * hop].reshape(n_frames, hop)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    thresh = max(0.015, float(np.percentile(rms, 35)) * 2.2)
    active = rms > thresh

    cur_start: Optional[float] = None
    for i, flag in enumerate(active):
        t = i * 0.05
        if flag and cur_start is None:
            cur_start = t
        elif not flag and cur_start is not None:
            if t - cur_start >= 0.15:
                s = max(0.0, cur_start - pad_s)
                e = t + pad_s
                if intervals and s <= intervals[-1][1] + merge_gap:
                    intervals[-1] = (intervals[-1][0], max(intervals[-1][1], e))
                else:
                    intervals.append((round(s, 3), round(e, 3)))
            cur_start = None
    if cur_start is not None:
        intervals.append((round(max(0.0, cur_start - pad_s), 3), round(n_frames * 0.05, 3)))
    return intervals


def _smooth_envelope(target: np.ndarray, attack_frames: int, release_frames: int) -> np.ndarray:
    """Apply smooth asymmetric attack/release low-pass filter to a 10ms control envelope."""
    out = np.empty_like(target, dtype=np.float32)
    if target.size == 0:
        return out
    atk = 1.0 - np.exp(-3.0 / max(1, attack_frames))
    rel = 1.0 - np.exp(-3.0 / max(1, release_frames))
    cur = float(target[0])
    out[0] = cur
    for i in range(1, len(target)):
        val = float(target[i])
        coeff = atk if val < cur else rel
        cur += (val - cur) * coeff
        out[i] = cur
    return out


def build_music_gain_curve(
    duration_s: float,
    settings: dict[str, Any],
    speech_intervals: list[tuple[float, float]],
    step_s: float = 0.01,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute time axis (10ms steps) and smooth linear music gain curve [0..1.5]."""
    n_frames = max(2, int(np.ceil(duration_s / step_s)) + 1)
    times = np.linspace(0.0, duration_s, n_frames, dtype=np.float32)

    if settings.get("music_muted") or not settings.get("music_file"):
        return times, np.zeros(n_frames, dtype=np.float32)

    base_vol = float(np.clip(float(settings.get("music_volume", 35)) / 100.0, 0.0, 1.0))
    duck_enabled = bool(settings.get("ducking_enabled", True))
    duck_vol = float(np.clip(float(settings.get("ducking_volume", 12)) / 100.0, 0.0, 1.0))
    duck_vol = min(duck_vol, base_vol)

    # 1. Base curve (manual keyframes override base music level if provided)
    raw_kfs = settings.get("keyframes") or []
    valid_kfs: list[tuple[float, float]] = []
    for kf in raw_kfs:
        try:
            kt = float(np.clip(float(kf["t"]), 0.0, duration_s))
            kv = float(np.clip(float(kf["vol"]) / 100.0, 0.0, 1.0))
            valid_kfs.append((kt, kv))
        except (KeyError, TypeError, ValueError):
            continue
    valid_kfs.sort(key=lambda x: x[0])

    if valid_kfs:
        kf_t = [p[0] for p in valid_kfs]
        kf_v = [p[1] for p in valid_kfs]
        curve = np.interp(times, kf_t, kf_v).astype(np.float32)
    else:
        curve = np.full(n_frames, base_vol, dtype=np.float32)

    # Build speech mask
    speech_mask = np.zeros(n_frames, dtype=bool)
    for s, e in speech_intervals:
        speech_mask |= (times >= s) & (times <= e)

    # 2. Automatic Audio Ducking during speech
    if duck_enabled and np.any(speech_mask):
        duck_target = np.where(speech_mask, np.minimum(curve, duck_vol), curve)
        curve = _smooth_envelope(duck_target, attack_frames=int(0.12 / step_s), release_frames=int(0.35 / step_s))

    # 3. Ending Music Elevation (gradual ramp up, capped during active speech for intelligibility)
    if bool(settings.get("ending_elevation_enabled", False)):
        elev_start = float(np.clip(float(settings.get("ending_elevation_start", max(0.0, duration_s - 4.0))), 0.0, max(0.0, duration_s - 0.1)))
        elev_target = float(np.clip(float(settings.get("ending_elevation_target", 75)) / 100.0, 0.0, 1.0))
        elev_span = max(0.2, duration_s - elev_start)
        elev_raw = curve.copy()
        idx_mask = times >= elev_start
        progress = np.clip((times[idx_mask] - elev_start) / elev_span, 0.0, 1.0)
        # Smooth ease-in-out curve
        smooth_prog = 0.5 - 0.5 * np.cos(progress * np.pi)
        elevated = curve[idx_mask] + (elev_target - curve[idx_mask]) * smooth_prog
        # Protect dialogue intelligibility if speech continues into the ending
        speech_cap = max(duck_vol + 0.10, 0.25)
        elevated = np.where(speech_mask[idx_mask], np.minimum(elevated, speech_cap), elevated)
        elev_raw[idx_mask] = np.maximum(curve[idx_mask], elevated)
        curve = _smooth_envelope(elev_raw, attack_frames=int(0.12 / step_s), release_frames=int(0.25 / step_s))

    # 4. Music Fade-In and Fade-Out
    fade_in = max(0.0, float(settings.get("music_fade_in", 0.5)))
    fade_out = max(0.0, float(settings.get("music_fade_out", 1.0)))
    offset = max(0.0, float(settings.get("music_start_offset", 0.0)))

    if offset > 0.0:
        curve = np.where(times < offset, 0.0, curve)
    if fade_in > 0.01:
        fi_prog = np.clip((times - offset) / fade_in, 0.0, 1.0)
        curve *= (0.5 - 0.5 * np.cos(fi_prog * np.pi)).astype(np.float32)
    if fade_out > 0.01:
        fo_start = max(offset, duration_s - fade_out)
        fo_prog = np.clip((duration_s - times) / max(0.01, duration_s - fo_start), 0.0, 1.0)
        curve *= (0.5 - 0.5 * np.cos(fo_prog * np.pi)).astype(np.float32)

    return times, np.clip(curve, 0.0, 1.0).astype(np.float32)


def _prepare_music_buffer(
    music_path: str | Path,
    work_dir: Path,
    clip_samples: int,
    settings: dict[str, Any],
) -> np.ndarray:
    """Decode, trim, offset, and optionally loop background music into an exact-length stereo buffer."""
    trim_start = max(0.0, float(settings.get("music_trim_start", 0.0)))
    trim_end = max(0.0, float(settings.get("music_trim_end", 0.0)))
    trim_dur = (trim_end - trim_start) if trim_end > trim_start + 0.1 else None
    offset_s = max(0.0, float(settings.get("music_start_offset", 0.0)))
    loop = bool(settings.get("music_loop", True))

    music_wav = work_dir / "music_decoded.wav"
    raw, _ = decode_audio_to_stereo_f32(music_path, music_wav, start_s=trim_start, duration_s=trim_dur)
    if raw.shape[0] == 0:
        return np.zeros((clip_samples, 2), dtype=np.float32)

    buf = np.zeros((clip_samples, 2), dtype=np.float32)
    offset_samples = int(round(offset_s * SAMPLE_RATE))
    if offset_samples >= clip_samples:
        return buf

    remaining = clip_samples - offset_samples
    if loop:
        reps = int(np.ceil(remaining / raw.shape[0]))
        tiled = np.tile(raw, (reps, 1))[:remaining]
        buf[offset_samples:] = tiled
    else:
        copy_n = min(remaining, raw.shape[0])
        buf[offset_samples : offset_samples + copy_n] = raw[:copy_n]
    return buf


def soft_limit_audio(samples: np.ndarray, threshold: float = 0.90, ceiling: float = 0.97) -> np.ndarray:
    """Transparent soft-knee peak limiter to prevent digital clipping and distortion."""
    out = samples.astype(np.float32, copy=True)
    mag = np.abs(out)
    over = mag > threshold
    if np.any(over):
        headroom = max(0.01, ceiling - threshold)
        excess = (mag[over] - threshold) / headroom
        limited = threshold + headroom * np.tanh(excess)
        out[over] = np.sign(out[over]) * limited
    peak = float(np.max(np.abs(out))) if out.size else 0.0
    if peak > ceiling:
        out *= (ceiling / peak)
    return np.clip(out, -ceiling, ceiling)


def extract_trimmed_audio_preview(
    source_audio: str | Path,
    out_wav: str | Path,
    trim_start: float,
    trim_end: float,
) -> dict[str, Any]:
    """Extract an exact [trim_start, trim_end] portion (e.g. 00:35 to 00:45 = 10.0s) for instant preview."""
    st = max(0.0, float(trim_start))
    en = max(st + 0.1, float(trim_end))
    dur = round(en - st, 3)
    data, sr = decode_audio_to_stereo_f32(source_audio, out_wav, start_s=st, duration_s=dur)
    sf.write(str(out_wav), data, sr, subtype="PCM_16")
    actual_dur = round(data.shape[0] / float(sr), 3)
    return {"output_path": str(out_wav), "trim_start": st, "trim_end": en, "duration": actual_dur}


def _prepare_multi_segment_music_buffer(
    segments: list[dict[str, Any]],
    work_dir: Path,
    clip_samples: int,
) -> np.ndarray:
    """Combine multiple trimmed audio segments from different songs/BGM tracks placed at arbitrary timeline positions."""
    buf = np.zeros((clip_samples, 2), dtype=np.float32)
    for idx, seg in enumerate(segments):
        src = seg.get("source_path")
        if not src or not Path(src).is_file():
            continue
        st = max(0.0, float(seg.get("trim_start", 0.0)))
        en = max(st + 0.1, float(seg.get("trim_end", st + 5.0)))
        seg_dur = en - st
        insert_at = max(0.0, float(seg.get("insert_at", 0.0)))
        vol = float(np.clip(float(seg.get("volume", 100)) / 100.0, 0.0, 1.5))
        loop = bool(seg.get("loop", False))
        fi = max(0.0, float(seg.get("fade_in", 0.15)))
        fo = max(0.0, float(seg.get("fade_out", 0.25)))

        raw, sr = decode_audio_to_stereo_f32(src, work_dir / f"seg_track_{idx:02d}.wav", start_s=st, duration_s=seg_dur)
        if raw.shape[0] == 0:
            continue

        start_idx = int(round(insert_at * sr))
        if start_idx >= clip_samples:
            continue
        remaining = clip_samples - start_idx
        piece = np.tile(raw, (int(np.ceil(remaining / raw.shape[0])), 1))[:remaining] if loop else raw[:remaining]
        n = piece.shape[0]
        if n == 0:
            continue

        # Smooth per-segment fade-in & fade-out
        env = np.full(n, vol, dtype=np.float32)
        fi_n = min(n, int(round(fi * sr)))
        if fi_n > 1:
            env[:fi_n] *= (0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, fi_n, dtype=np.float32)))
        fo_n = min(n, int(round(fo * sr)))
        if fo_n > 1:
            env[-fo_n:] *= (0.5 - 0.5 * np.cos(np.linspace(np.pi, 0.0, fo_n, dtype=np.float32)))

        buf[start_idx : start_idx + n] += piece * env[:, None]
    return buf


def mix_clip_audio(
    orig_audio_source: str | Path,
    output_audio_path: str | Path,
    work_dir: str | Path,
    settings: dict[str, Any],
    speech_intervals: list[tuple[float, float]],
    source_start_s: Optional[float] = None,
    source_duration_s: Optional[float] = None,
) -> dict[str, Any]:
    """Render mixed stereo audio with independent volumes, multi-segment tracks, ducking, ending elevation, keyframes, and anti-clipping."""
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    orig_wav = work / "orig_clip_audio.wav"
    orig, sr = decode_audio_to_stereo_f32(orig_audio_source, orig_wav, start_s=source_start_s, duration_s=source_duration_s)

    n_samples = orig.shape[0]
    duration_s = n_samples / float(sr)
    orig_vol = float(np.clip(float(settings.get("original_volume", 100)) / 100.0, 0.0, 1.0))

    audio_segments = [s for s in (settings.get("audio_segments") or []) if s.get("source_path") and Path(s["source_path"]).is_file()]
    music_file = settings.get("music_file")
    has_multi = bool(audio_segments) and not settings.get("music_muted")
    has_single = bool(music_file and Path(music_file).is_file() and not settings.get("music_muted"))
    has_music = has_multi or has_single

    # Ensure build_music_gain_curve treats multi-segment music as active
    curve_settings = {**settings, "music_file": music_file or (audio_segments[0]["source_path"] if has_multi else None)}
    times_ctrl, gain_ctrl = build_music_gain_curve(duration_s, curve_settings, speech_intervals, step_s=0.01)

    music_peak_rms_speech = 0.0
    music_peak_rms_nonspeech = 0.0
    music_end_gain = float(gain_ctrl[-1]) if gain_ctrl.size else 0.0

    if has_music:
        if has_multi:
            music_buf = _prepare_multi_segment_music_buffer(audio_segments, work, n_samples)
        else:
            music_buf = _prepare_music_buffer(music_file, work, n_samples, settings)
        sample_times = np.linspace(0.0, duration_s, n_samples, dtype=np.float32)
        sample_gain = np.interp(sample_times, times_ctrl, gain_ctrl).astype(np.float32)
        shaped_music = music_buf * sample_gain[:, None]
        mixed = orig * orig_vol + shaped_music

        speech_mask = np.zeros(n_samples, dtype=bool)
        for s, e in speech_intervals:
            i0 = max(0, int(s * sr))
            i1 = min(n_samples, int(e * sr))
            speech_mask[i0:i1] = True
        if np.any(speech_mask):
            music_peak_rms_speech = float(np.sqrt(np.mean(shaped_music[speech_mask] ** 2) + 1e-12))
        if np.any(~speech_mask):
            music_peak_rms_nonspeech = float(np.sqrt(np.mean(shaped_music[~speech_mask] ** 2) + 1e-12))
    else:
        mixed = orig * orig_vol

    mixed = soft_limit_audio(mixed, threshold=0.90, ceiling=0.97)
    peak_level = float(np.max(np.abs(mixed))) if mixed.size else 0.0

    out = Path(output_audio_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix.lower() == ".wav":
        sf.write(str(out), mixed, sr, subtype="PCM_16")
    else:
        tmp_wav = work / "mixed_master.wav"
        sf.write(str(tmp_wav), mixed, sr, subtype="PCM_16")
        ffmpeg = get_ffmpeg_bin()
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(tmp_wav),
            "-c:a", "aac" if out.suffix.lower() in {".m4a", ".aac"} else "libmp3lame",
            "-b:a", "192k", "-ar", str(sr),
            str(out),
        ]
        subprocess.run(cmd, check=True, timeout=180)

    return {
        "output_path": str(out),
        "duration": round(duration_s, 3),
        "peak_level": round(peak_level, 4),
        "clipped": peak_level > 0.99,
        "has_music": has_music,
        "music_rms_speech": round(music_peak_rms_speech, 5),
        "music_rms_nonspeech": round(music_peak_rms_nonspeech, 5),
        "music_end_gain": round(music_end_gain, 3),
        "speech_intervals_count": len(speech_intervals),
    }
