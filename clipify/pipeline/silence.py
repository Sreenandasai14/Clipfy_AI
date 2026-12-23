"""Automatic silence detection, jump-cut interval planning, and word timestamp remapping."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from clipify.platform.ffmpeg_env import get_ffmpeg_bin

_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9\.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9\.]+)")


def detect_keep_intervals(
    video_path: str | Path,
    clip_start: float,
    clip_end: float,
    noise_db: float = -34.0,
    min_silence_dur: float = 0.65,
    pad_s: float = 0.12,
) -> list[tuple[float, float]]:
    """Detect non-silent intervals relative to clip_start (0 .. clip_duration).

    Returns a list of (start, end) tuples in clip-local seconds to KEEP.
    """
    clip_dur = max(0.1, float(clip_end) - float(clip_start))
    ffmpeg = get_ffmpeg_bin()
    cmd = [
        ffmpeg, "-hide_banner", "-nostats",
        "-ss", f"{clip_start:.3f}",
        "-t", f"{clip_dur:.3f}",
        "-i", str(video_path),
        "-af", f"silencedetect=noise={noise_db}dB:d={min_silence_dur}",
        "-f", "null", "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    stderr = res.stderr or ""

    silences: list[tuple[float, float]] = []
    cur_start: float | None = None
    for line in stderr.splitlines():
        m_s = _SILENCE_START_RE.search(line)
        if m_s:
            cur_start = float(m_s.group(1))
            continue
        m_e = _SILENCE_END_RE.search(line)
        if m_e and cur_start is not None:
            end_val = float(m_e.group(1))
            if end_val > cur_start:
                silences.append((cur_start, end_val))
            cur_start = None
    if cur_start is not None and clip_dur > cur_start:
        silences.append((cur_start, clip_dur))

    if not silences:
        return [(0.0, round(clip_dur, 3))]

    # Invert silence intervals into speech intervals, leaving a small natural breath pad
    keeps: list[tuple[float, float]] = []
    pos = 0.0
    for s_start, s_end in silences:
        cut_start = min(clip_dur, s_start + pad_s)
        cut_end = max(0.0, s_end - pad_s)
        if cut_end <= cut_start + 0.15:
            # Too short after padding; keep it intact
            continue
        if cut_start > pos + 0.05:
            keeps.append((round(pos, 3), round(cut_start, 3)))
        pos = max(pos, cut_end)
    if clip_dur - pos > 0.05:
        keeps.append((round(pos, 3), round(clip_dur, 3)))

    if not keeps:
        return [(0.0, round(clip_dur, 3))]

    # Merge adjacent intervals closer than 0.12s
    merged: list[tuple[float, float]] = [keeps[0]]
    for ks, ke in keeps[1:]:
        prev_s, prev_e = merged[-1]
        if ks - prev_e < 0.12:
            merged[-1] = (prev_s, max(prev_e, ke))
        else:
            merged.append((ks, ke))

    # Safety check: never strip > 65% of a clip
    kept_total = sum(ke - ks for ks, ke in merged)
    if kept_total < clip_dur * 0.35:
        return [(0.0, round(clip_dur, 3))]
    return merged


def remap_words_for_intervals(
    words: list[dict[str, Any]],
    clip_start: float,
    keep_intervals: list[tuple[float, float]],
) -> list[dict[str, Any]]:
    """Remap global word timestamps into post-silence-removal clip-local timestamps."""
    remapped: list[dict[str, Any]] = []
    out_offset = 0.0
    for ks, ke in keep_intervals:
        seg_len = ke - ks
        for w in words:
            ws = float(w["start"]) - clip_start
            we = float(w["end"]) - clip_start
            mid = (ws + we) * 0.5
            if ks - 0.05 <= mid <= ke + 0.05:
                new_s = out_offset + max(0.0, ws - ks)
                new_e = out_offset + min(seg_len, max(ws - ks + 0.06, we - ks))
                remapped.append({
                    "word": w["word"],
                    "start": round(new_s, 3),
                    "end": round(max(new_s + 0.05, new_e), 3),
                })
        out_offset += seg_len
    return remapped
