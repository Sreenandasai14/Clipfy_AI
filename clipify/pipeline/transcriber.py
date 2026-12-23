"""Faster-Whisper word-level transcription optimized for 4 GB VRAM GPUs (RTX 3050) with CPU fallback."""

from __future__ import annotations

import gc
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from clipify.platform.ffmpeg_env import bootstrap_ffmpeg_env, get_ffmpeg_bin


def _local_model_dir(model_size: str) -> Path:
    root = Path(__file__).resolve().parent.parent.parent
    return root / "models" / f"faster-whisper-{model_size}"


def _ensure_local_small_model(model_size: str) -> Optional[Path]:
    """Return local cached model directory if complete (or stream-download for 'small')."""
    local_dir = _local_model_dir(model_size)
    required = ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt")
    if all((local_dir / f).is_file() and (local_dir / f).stat().st_size > 0 for f in required):
        return local_dir
    if model_size != "small":
        return None

    import requests

    local_dir.mkdir(parents=True, exist_ok=True)
    base = "https://huggingface.co/Systran/faster-whisper-small/resolve/main"
    for fname in required:
        dest = local_dir / fname
        if dest.is_file() and dest.stat().st_size > 0:
            continue
        tmp = local_dir / f"{fname}.part"
        with requests.get(f"{base}/{fname}", stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(tmp, "wb") as out:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        out.write(chunk)
        tmp.replace(dest)
    return local_dir


def _load_whisper_model(model_size: str, device: str, compute_type: str):
    """Load Faster-Whisper, reusing local cache first before downloading."""
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    from faster_whisper import WhisperModel

    kwargs: dict[str, Any] = {"device": device, "compute_type": compute_type}
    if device == "cpu":
        kwargs["cpu_threads"] = 4
        kwargs["num_workers"] = 1

    # 1. Reuse local models/faster-whisper-<size> directory if present
    local_dir = _local_model_dir(model_size)
    if (local_dir / "model.bin").is_file() and (local_dir / "config.json").is_file():
        return WhisperModel(str(local_dir), local_files_only=True, **kwargs), True

    # 2. Reuse existing HuggingFace hub cache if present
    try:
        return WhisperModel(model_size, local_files_only=True, **kwargs), True
    except Exception:
        pass

    # 3. Direct HTTPS download for approved 'small' model (avoids hf-xet stalls on Windows)
    downloaded_dir = _ensure_local_small_model(model_size)
    if downloaded_dir is not None:
        return WhisperModel(str(downloaded_dir), local_files_only=True, **kwargs), False

    return WhisperModel(model_size, local_files_only=False, **kwargs), False


def extract_wav_audio(video_path: str | Path, wav_path: str | Path) -> Path:
    """Extract 16 kHz mono WAV audio for fast, reliable transcription."""
    ffmpeg = get_ffmpeg_bin()
    wav = Path(wav_path)
    wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
        str(wav),
    ]
    subprocess.run(cmd, check=True, timeout=600)
    return wav


def transcribe_video(
    video_path: str | Path,
    work_dir: str | Path,
    model_size: str = "small",
    language: Optional[str] = None,
    progress_cb: Optional[Callable[[str, float], None]] = None,
) -> dict[str, Any]:
    """Transcribe video using Faster-Whisper with word-level timestamps.

    Configured for 4 GB VRAM (RTX 3050) + 16 GB RAM:
      1. Prefers CUDA int8_float16 (low VRAM, fast Tensor Core inference).
      2. Falls back to CUDA float16, then CPU int8 if VRAM is constrained.
      3. Reuses cached HuggingFace model if already present locally.
      4. Releases GPU VRAM immediately after transcription so Ollama & NVENC run cleanly.
    """
    bootstrap_ffmpeg_env()
    import torch

    work = Path(work_dir)
    cache_file = work / "transcript.json"
    if cache_file.is_file():
        return json.loads(cache_file.read_text(encoding="utf-8"))

    if progress_cb:
        progress_cb("Extracting audio track", 5.0)
    wav_path = extract_wav_audio(video_path, work / "audio_16k.wav")

    use_cuda = torch.cuda.is_available()
    attempts: list[tuple[str, str]] = (
        [("cuda", "int8_float16"), ("cuda", "float16"), ("cpu", "int8")]
        if use_cuda
        else [("cpu", "int8")]
    )

    model = None
    device = "cpu"
    compute_type = "int8"
    from_cache = False
    last_err: Optional[Exception] = None

    for dev, ctype in attempts:
        if progress_cb:
            progress_cb(f"Loading Faster-Whisper ({model_size} on {dev}/{ctype})", 15.0)
        try:
            model, from_cache = _load_whisper_model(model_size, dev, ctype)
            device, compute_type = dev, ctype
            break
        except Exception as exc:
            last_err = exc
            if use_cuda:
                gc.collect()
                torch.cuda.empty_cache()

    if model is None:
        raise RuntimeError(f"Failed to initialize Faster-Whisper ({model_size}): {last_err}")

    if progress_cb:
        progress_cb("Transcribing speech with word timestamps", 25.0)

    def _run_transcribe(mdl):
        seg_iter, info_obj = mdl.transcribe(
            str(wav_path),
            language=language or None,
            beam_size=3,
            word_timestamps=True,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
        )
        total_d = float(getattr(info_obj, "duration", 0.0) or 0.0)
        segs: list[dict[str, Any]] = []
        words_all: list[dict[str, Any]] = []
        for seg in seg_iter:
            seg_words: list[dict[str, Any]] = []
            for w in (seg.words or []):
                token = (w.word or "").strip()
                if not token:
                    continue
                item = {
                    "word": token,
                    "start": round(float(w.start), 3),
                    "end": round(float(w.end), 3),
                }
                seg_words.append(item)
                words_all.append(item)
            text = (seg.text or "").strip()
            if text:
                segs.append({
                    "start": round(float(seg.start), 3),
                    "end": round(float(seg.end), 3),
                    "text": text,
                    "words": seg_words,
                })
            if progress_cb and total_d > 0:
                pct = min(98.0, 25.0 + (float(seg.end) / total_d) * 73.0)
                progress_cb(f"Transcribing ({seg.end:.0f}s / {total_d:.0f}s)", pct)
        return info_obj, total_d, segs, words_all

    try:
        info, total_dur, segments, all_words = _run_transcribe(model)
    except RuntimeError as exc:
        if device == "cuda" and ("out of memory" in str(exc).lower() or "cuda" in str(exc).lower()):
            del model
            gc.collect()
            torch.cuda.empty_cache()
            device, compute_type = "cpu", "int8"
            if progress_cb:
                progress_cb("CUDA VRAM constrained — falling back to CPU int8", 22.0)
            model, from_cache = _load_whisper_model(model_size, device, compute_type)
            info, total_dur, segments, all_words = _run_transcribe(model)
        else:
            raise

    result = {
        "language": getattr(info, "language", "en") or "en",
        "duration": round(total_dur, 3),
        "device": device,
        "compute_type": compute_type,
        "from_cache": from_cache,
        "model_size": model_size,
        "segments": segments,
        "words": all_words,
    }
    del model
    gc.collect()
    if use_cuda:
        torch.cuda.empty_cache()
    cache_file.write_text(json.dumps(result, indent=2), encoding="utf-8")
    if progress_cb:
        progress_cb("Transcription complete", 100.0)
    return result
