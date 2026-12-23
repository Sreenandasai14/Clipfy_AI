"""FFmpeg clip renderer with NVIDIA NVENC acceleration and 720p/1080p/1440p/4K exports."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Optional

from clipify.pipeline.audio_mix import extract_speech_intervals, mix_clip_audio
from clipify.pipeline.silence import detect_keep_intervals, remap_words_for_intervals
from clipify.pipeline.subtitles import generate_animated_ass
from clipify.pipeline.tracker import analyze_face_track, build_crop_filter
from clipify.platform.ffmpeg_env import get_ffmpeg_bin, nvenc_available

RESOLUTION_PRESETS: dict[str, dict[str, Any]] = {
    "720p": {"w": 720, "h": 1280, "bitrate": "5M", "maxrate": "7M", "bufsize": "10M", "cq": "22"},
    "1080p": {"w": 1080, "h": 1920, "bitrate": "10M", "maxrate": "14M", "bufsize": "20M", "cq": "19"},
    "1440p": {"w": 1440, "h": 2560, "bitrate": "18M", "maxrate": "24M", "bufsize": "36M", "cq": "18"},
    "4k": {"w": 2160, "h": 3840, "bitrate": "35M", "maxrate": "48M", "bufsize": "70M", "cq": "17"},
}


def _escape_ass_path_for_ffmpeg(path: Path) -> str:
    """Escape a Windows path for FFmpeg's ass= filtergraph syntax."""
    s = str(path.resolve()).replace("\\", "/")
    s = s.replace(":", "\\:")
    s = s.replace("'", "\\'")
    return s


def _encode_args(resolution: str, use_nvenc: bool) -> list[str]:
    preset = RESOLUTION_PRESETS.get(resolution.lower(), RESOLUTION_PRESETS["1080p"])
    if use_nvenc:
        return [
            "-c:v", "h264_nvenc",
            "-preset", "p4",
            "-rc", "vbr",
            "-cq", preset["cq"],
            "-b:v", preset["bitrate"],
            "-maxrate", preset["maxrate"],
            "-bufsize", preset["bufsize"],
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
        ]
    return [
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", preset["cq"],
        "-maxrate", preset["maxrate"],
        "-bufsize", preset["bufsize"],
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
    ]


def _trim_and_remove_silence(
    source_video: str | Path,
    clip_start: float,
    clip_end: float,
    keep_intervals: list[tuple[float, float]],
    temp_path: Path,
    use_nvenc: bool,
) -> Path:
    """Cut the clip [clip_start, clip_end] and optionally remove silent intervals."""
    ffmpeg = get_ffmpeg_bin()
    clip_dur = max(0.2, clip_end - clip_start)

    if len(keep_intervals) <= 1:
        ks, ke = keep_intervals[0] if keep_intervals else (0.0, clip_dur)
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{clip_start + ks:.3f}",
            "-t", f"{max(0.2, ke - ks):.3f}",
            "-i", str(source_video),
            *_encode_args("1080p", use_nvenc),
            "-c:a", "aac", "-b:a", "192k",
            str(temp_path),
        ]
        subprocess.run(cmd, check=True, timeout=300)
        return temp_path

    # Multi-interval concat filtergraph for jump-cut silence removal
    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    for idx, (ks, ke) in enumerate(keep_intervals):
        filter_parts.append(f"[0:v]trim=start={ks:.3f}:end={ke:.3f},setpts=PTS-STARTPTS[v{idx}]")
        filter_parts.append(f"[0:a]atrim=start={ks:.3f}:end={ke:.3f},asetpts=PTS-STARTPTS[a{idx}]")
        concat_inputs.append(f"[v{idx}][a{idx}]")
    filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(keep_intervals)}:v=1:a=1[vout][aout]")

    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{clip_start:.3f}",
        "-t", f"{clip_dur:.3f}",
        "-i", str(source_video),
        "-filter_complex", ";".join(filter_parts),
        "-map", "[vout]", "-map", "[aout]",
        *_encode_args("1080p", use_nvenc),
        "-c:a", "aac", "-b:a", "192k",
        str(temp_path),
    ]
    subprocess.run(cmd, check=True, timeout=420)
    return temp_path


def render_clip(
    source_video: str | Path,
    output_path: str | Path,
    work_dir: str | Path,
    clip_start: float,
    clip_end: float,
    words: list[dict[str, Any]],
    resolution: str = "1080p",
    aspect: str = "9:16",
    remove_silence: bool = True,
    animated_subtitles: bool = True,
    subtitle_style: str = "gold_pop",
    face_tracking: bool = True,
    smart_zoom: bool = True,
    prefer_nvenc: bool = True,
    audio_settings: Optional[dict[str, Any]] = None,
    target_fps: Optional[int] = None,
) -> dict[str, Any]:
    """Render a finished short clip from clean source footage with optional audio mix, subtitles, and NVENC."""
    ffmpeg = get_ffmpeg_bin()
    res_key = resolution.lower()
    preset = RESOLUTION_PRESETS.get(res_key, RESOLUTION_PRESETS["1080p"])
    out_w, out_h = (preset["w"], preset["h"]) if aspect == "9:16" else (preset["h"], preset["w"])

    use_nvenc = bool(prefer_nvenc and nvenc_available())
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    # 1. Silence detection & jump-cut planning (cached per clip for fast re-edits)
    intervals_cache = work / "keep_intervals.json"
    if remove_silence:
        if intervals_cache.is_file():
            raw_iv = json.loads(intervals_cache.read_text(encoding="utf-8"))
            keep_intervals = [(float(a), float(b)) for a, b in raw_iv]
        else:
            keep_intervals = detect_keep_intervals(source_video, clip_start, clip_end)
            intervals_cache.write_text(json.dumps(keep_intervals), encoding="utf-8")
    else:
        keep_intervals = [(0.0, round(max(0.2, clip_end - clip_start), 3))]

    # 2. Cut clip (and strip dead air if multi-segment); always from clean source footage
    cut_video = work / "cut_clip.mp4"
    if len(keep_intervals) > 1:
        if not cut_video.is_file():
            _trim_and_remove_silence(source_video, clip_start, clip_end, keep_intervals, cut_video, use_nvenc)
        render_input = cut_video
        input_seek_args: list[str] = []
        track_start = 0.0
        track_end = sum(ke - ks for ks, ke in keep_intervals)
        audio_src_start = None
        audio_src_dur = None
    else:
        ks, ke = keep_intervals[0]
        render_input = Path(source_video)
        seg_dur = max(0.2, ke - ks)
        input_seek_args = ["-ss", f"{clip_start + ks:.3f}", "-t", f"{seg_dur:.3f}"]
        track_start = clip_start + ks
        track_end = clip_start + ke
        audio_src_start = clip_start + ks
        audio_src_dur = seg_dur

    # 3. Face tracking & smart zoom crop filter (cached per clip for fast re-edits)
    track_cache = work / "face_track.json"
    if face_tracking:
        if track_cache.is_file():
            track = json.loads(track_cache.read_text(encoding="utf-8"))
        else:
            track = analyze_face_track(render_input, track_start, track_end, sample_fps=2.0, smart_zoom=smart_zoom)
            track_cache.write_text(json.dumps(track), encoding="utf-8")
    else:
        track = {"src_w": 1920, "src_h": 1080, "faces_detected": 0, "samples_checked": 0, "keyframes": []}
    vf_chain = [build_crop_filter(track, out_w, out_h)]

    # 4. Animated word-by-word subtitles (omitted completely when animated_subtitles is False)
    ass_path: Optional[Path] = None
    remapped_words = remap_words_for_intervals(words, clip_start, keep_intervals)
    if animated_subtitles and remapped_words:
        ass_path = generate_animated_ass(
            remapped_words,
            work / f"subtitles_{subtitle_style}_{res_key}.ass",
            play_res_x=out_w,
            play_res_y=out_h,
            style_key=subtitle_style,
        )
        vf_chain.append(f"ass='{_escape_ass_path_for_ffmpeg(ass_path)}'")

    vf_str = ",".join(vf_chain)

    # 5. Optional custom audio mix (background music, ducking, ending elevation, keyframes, limiter)
    mixed_audio_wav: Optional[Path] = None
    audio_mix_info: Optional[dict[str, Any]] = None
    if audio_settings is not None:
        has_segs = bool(audio_settings.get("audio_segments")) and not audio_settings.get("music_muted")
        needs_mix = (
            has_segs
            or bool(audio_settings.get("music_file") and not audio_settings.get("music_muted"))
            or int(audio_settings.get("original_volume", 100)) != 100
        )
        if needs_mix:
            speech_iv = extract_speech_intervals(remapped_words)
            mixed_audio_wav = work / "mixed_export_audio.wav"
            audio_mix_info = mix_clip_audio(
                render_input,
                mixed_audio_wav,
                work / "audio_mix",
                audio_settings,
                speech_iv,
                source_start_s=audio_src_start,
                source_duration_s=audio_src_dur,
            )

    def _run_encode(nvenc_flag: bool) -> subprocess.CompletedProcess:
        fps_args = ["-r", str(int(target_fps))] if target_fps and int(target_fps) in {24, 30, 60} else []
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            *input_seek_args,
            "-i", str(render_input),
        ]
        if mixed_audio_wav is not None and mixed_audio_wav.is_file():
            cmd += [
                "-i", str(mixed_audio_wav),
                "-map", "0:v:0", "-map", "1:a:0",
                "-vf", vf_str,
                *fps_args,
                *_encode_args(res_key, nvenc_flag),
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                "-shortest",
                str(out),
            ]
        else:
            cmd += [
                "-vf", vf_str,
                *fps_args,
                *_encode_args(res_key, nvenc_flag),
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                str(out),
            ]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)

    proc = _run_encode(use_nvenc)
    actual_encoder = "h264_nvenc" if use_nvenc else "libx264"
    if proc.returncode != 0 and use_nvenc:
        proc = _run_encode(False)
        actual_encoder = "libx264"

    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg render failed ({actual_encoder}): {proc.stderr[-600:]}")

    final_dur = round(sum(ke - ks for ks, ke in keep_intervals), 2)
    return {
        "output_path": str(out),
        "resolution": res_key,
        "width": out_w,
        "height": out_h,
        "duration": final_dur,
        "encoder": actual_encoder,
        "silence_cuts": max(0, len(keep_intervals) - 1),
        "faces_detected": track.get("faces_detected", 0),
        "subtitles_applied": ass_path is not None,
        "audio_mix": audio_mix_info,
    }
