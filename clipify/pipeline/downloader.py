"""YouTube (authorized URLs) and local video ingestion via yt-dlp + FFmpeg."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from clipify.platform.ffmpeg_env import bootstrap_ffmpeg_env, get_ffmpeg_bin, get_ffprobe_bin

YOUTUBE_RE = re.compile(
    r"^https?://(www\.|m\.)?(youtube\.com/(watch\?v=|shorts/|live/)|youtu\.be/)[\w\-]+",
    re.IGNORECASE,
)


def is_youtube_url(url: str) -> bool:
    return bool(YOUTUBE_RE.match((url or "").strip()))


def probe_video(video_path: str | Path) -> dict[str, Any]:
    """Return duration, width, height, fps, has_audio via ffprobe."""
    ffprobe = get_ffprobe_bin()
    cmd = [
        ffprobe, "-v", "quiet",
        "-print_format", "json",
        "-show_format", "-show_streams",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    fps = 30.0
    r_frame_rate = v_stream.get("r_frame_rate") or v_stream.get("avg_frame_rate") or "30/1"
    if "/" in str(r_frame_rate):
        num, den = str(r_frame_rate).split("/", 1)
        try:
            fps = float(num) / max(1.0, float(den))
        except ValueError:
            fps = 30.0

    duration = float(data.get("format", {}).get("duration") or v_stream.get("duration") or 0.0)
    return {
        "duration": duration,
        "width": int(v_stream.get("width") or 1920),
        "height": int(v_stream.get("height") or 1080),
        "fps": round(fps, 3),
        "has_audio": a_stream is not None,
    }


def download_youtube_video(
    url: str,
    output_dir: str | Path,
    max_height: int = 2160,
    progress_cb: Optional[Callable[[str, float], None]] = None,
) -> dict[str, Any]:
    """Download an authorized YouTube video using yt-dlp and merge via FFmpeg."""
    bootstrap_ffmpeg_env()
    import yt_dlp

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_dir = str(Path(get_ffmpeg_bin()).parent)

    def _hook(d: dict[str, Any]) -> None:
        if not progress_cb:
            return
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct = (downloaded / total * 100.0) if total else 0.0
            progress_cb(f"Downloading video ({pct:.0f}%)", pct)
        elif status == "finished":
            progress_cb("Merging audio & video streams", 98.0)

    outtmpl = str(out_dir / "source_%(id)s.%(ext)s")
    ydl_opts: dict[str, Any] = {
        "format": (
            f"bestvideo[height<={max_height}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={max_height}]+bestaudio/best[height<={max_height}]/best"
        ),
        "merge_output_format": "mp4",
        "outtmpl": outtmpl,
        "ffmpeg_location": ffmpeg_dir,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [_hook],
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url.strip(), download=True)
        vid_id = info.get("id", "video")
        title = info.get("title") or f"YouTube Video ({vid_id})"
        candidate = out_dir / f"source_{vid_id}.mp4"
        if not candidate.is_file():
            # Fallback to whatever yt-dlp wrote
            matches = sorted(out_dir.glob(f"source_{vid_id}.*"))
            if not matches:
                raise FileNotFoundError(f"yt-dlp finished but no file found in {out_dir}")
            candidate = matches[0]

    meta = probe_video(candidate)
    return {
        "path": str(candidate),
        "title": title,
        "source_url": url.strip(),
        "video_id": vid_id,
        **meta,
    }
