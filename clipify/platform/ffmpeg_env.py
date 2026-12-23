"""FFmpeg 7.1.1 shared DLL bootstrap and NVIDIA NVENC capability detection."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

_DLL_HANDLES: list = []
_NVENC_AVAILABLE: Optional[bool] = None


def _source_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def read_ffmpeg_dir() -> Optional[Path]:
    """Read FFmpeg bin directory from ffmpeg-path.txt (source dir or parent workspace)."""
    root = _source_root()
    candidates = [
        root / "ffmpeg-path.txt",
        root.parent / "ffmpeg-path.txt",
    ]
    for cfg in candidates:
        if cfg.is_file():
            raw = cfg.read_text(encoding="utf-8-sig", errors="ignore").strip().strip('"').lstrip("\ufeff")
            if raw:
                p = Path(raw)
                if p.is_file() and p.name.lower().startswith("ffmpeg"):
                    p = p.parent
                if p.is_dir():
                    return p
    return None


def bootstrap_ffmpeg_env() -> Optional[Path]:
    """Ensure the FFmpeg shared DLL directory is on PATH and registered with Windows loader."""
    ff_dir = read_ffmpeg_dir()
    if ff_dir is None:
        return None
    resolved = str(ff_dir.resolve())
    if os.name == "nt" and hasattr(os, "add_dll_directory"):
        try:
            _DLL_HANDLES.append(os.add_dll_directory(resolved))
        except OSError:
            pass
    cur_path = os.environ.get("PATH", "")
    if resolved.lower() not in cur_path.lower():
        os.environ["PATH"] = f"{resolved}{os.pathsep}{cur_path}"
    os.environ.setdefault("CLIPIFY_FFMPEG_PATH", str(ff_dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")))
    return ff_dir


def get_ffmpeg_bin() -> str:
    ff_dir = bootstrap_ffmpeg_env()
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    if ff_dir and (ff_dir / exe).is_file():
        return str(ff_dir / exe)
    return shutil.which(exe) or "ffmpeg"


def get_ffprobe_bin() -> str:
    ff_dir = bootstrap_ffmpeg_env()
    exe = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    if ff_dir and (ff_dir / exe).is_file():
        return str(ff_dir / exe)
    return shutil.which(exe) or "ffprobe"


def nvenc_available(force_refresh: bool = False) -> bool:
    """Verify whether h264_nvenc actually initializes on this GPU."""
    global _NVENC_AVAILABLE
    if _NVENC_AVAILABLE is not None and not force_refresh:
        return _NVENC_AVAILABLE
    ffmpeg = get_ffmpeg_bin()
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
        "-c:v", "h264_nvenc", "-f", "null", "-",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
        _NVENC_AVAILABLE = (res.returncode == 0)
    except (OSError, subprocess.SubprocessError):
        _NVENC_AVAILABLE = False
    return _NVENC_AVAILABLE
