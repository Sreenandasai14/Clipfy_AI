"""AI highlight detection & viral ranking using local Ollama (Qwen 3.5 9B)."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Optional

import requests


def resolve_ollama_model(host: Optional[str] = None, preferred: Optional[str] = None) -> tuple[str, Optional[str]]:
    """Return (ollama_host, model_name) by querying /api/tags."""
    base = (host or os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
    try:
        r = requests.get(f"{base}/api/tags", timeout=3.0)
        r.raise_for_status()
        models = [m.get("name", "") for m in r.json().get("models", []) if m.get("name")]
    except Exception:
        return base, preferred

    if not models:
        return base, preferred
    if preferred and preferred in models:
        return base, preferred
    # Prefer qwen3.5 / qwen models if installed
    for m in models:
        if "qwen3.5" in m.lower():
            return base, m
    for m in models:
        if "qwen" in m.lower():
            return base, m
    return base, models[0]


def _extract_json_payload(raw: str) -> Any:
    text = (raw or "").strip()
    # Strip <think>...</think> blocks that Qwen3/3.5 models may emit
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Try finding outermost [...] or {...}
    for open_c, close_c in (("[", "]"), ("{", "}")):
        start = text.find(open_c)
        end = text.rfind(close_c)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    return None


def _snap_to_segment_boundaries(
    start_s: float,
    end_s: float,
    segments: list[dict[str, Any]],
    total_duration: float,
    min_dur: float,
    max_dur: float,
) -> tuple[float, float]:
    """Snap clip start/end cleanly to nearest sentence/segment boundaries."""
    if not segments:
        s = max(0.0, min(start_s, max(0.0, total_duration - min_dur)))
        e = min(total_duration, max(s + min_dur, min(end_s, s + max_dur)))
        return round(s, 3), round(e, 3)

    best_start = min(segments, key=lambda seg: abs(float(seg["start"]) - start_s))
    s = float(best_start["start"])

    # Choose an end segment within [min_dur, max_dur] closest to end_s
    valid_ends = [
        seg for seg in segments
        if (float(seg["end"]) - s) >= min_dur and (float(seg["end"]) - s) <= max_dur + 4.0
    ]
    if valid_ends:
        best_end = min(valid_ends, key=lambda seg: abs(float(seg["end"]) - end_s))
        e = float(best_end["end"])
    else:
        e = min(total_duration, max(s + min_dur, min(end_s, s + max_dur)))

    # Add tiny natural breathing margin (0.15s)
    s = max(0.0, s - 0.15)
    e = min(total_duration, e + 0.2)
    return round(s, 3), round(e, 3)


def _clip_text_between(segments: list[dict[str, Any]], start_s: float, end_s: float) -> str:
    parts = [
        seg["text"].strip()
        for seg in segments
        if float(seg["end"]) > start_s and float(seg["start"]) < end_s and seg.get("text")
    ]
    return " ".join(parts).strip()


def _fallback_highlights(
    segments: list[dict[str, Any]],
    total_duration: float,
    num_clips: int,
    min_dur: float,
    max_dur: float,
) -> list[dict[str, Any]]:
    """Deterministic sliding-window highlight selector if LLM output is unavailable."""
    target = max(min_dur, min(max_dur, 40.0))
    if total_duration <= min_dur:
        return [{
            "title": "Highlight Clip 1",
            "start": 0.0,
            "end": round(total_duration, 3),
            "score": 78,
            "hook": "Complete segment",
            "reason": "Full available video duration.",
            "transcript": _clip_text_between(segments, 0.0, total_duration),
        }]

    clips: list[dict[str, Any]] = []
    step = max(min_dur * 0.8, (total_duration - target) / max(1, num_clips))
    cursor = 0.0
    idx = 1
    while len(clips) < num_clips and cursor + min_dur <= total_duration + 0.5:
        s, e = _snap_to_segment_boundaries(cursor, min(total_duration, cursor + target), segments, total_duration, min_dur, max_dur)
        if not any(abs(c["start"] - s) < min_dur * 0.5 for c in clips):
            text = _clip_text_between(segments, s, e)
            clips.append({
                "title": f"Highlight #{idx}",
                "start": s,
                "end": e,
                "score": max(65, 86 - idx * 3),
                "hook": (text[:70] + "...") if len(text) > 70 else (text or f"Key moment #{idx}"),
                "reason": "Selected via sentence-aligned density window.",
                "transcript": text,
            })
            idx += 1
        cursor += step
    return clips


def detect_highlights(
    transcript: dict[str, Any],
    num_clips: int = 5,
    min_duration: float = 20.0,
    max_duration: float = 60.0,
    ollama_host: Optional[str] = None,
    ollama_model: Optional[str] = None,
    progress_cb: Optional[Callable[[str, float], None]] = None,
) -> list[dict[str, Any]]:
    """Use local Ollama LLM to detect and rank the best short-form clips."""
    segments = transcript.get("segments") or []
    total_duration = float(transcript.get("duration") or 0.0)
    if total_duration <= 0 and segments:
        total_duration = float(segments[-1]["end"])

    host, model = resolve_ollama_model(ollama_host, ollama_model)

    if not segments or not model:
        return _fallback_highlights(segments, total_duration, num_clips, min_duration, max_duration)

    if progress_cb:
        progress_cb(f"Analyzing transcript with Ollama ({model})", 20.0)

    # Compact timestamped transcript (trim to ~18k chars to keep inference fast & clean)
    lines = []
    char_budget = 18000
    used = 0
    for seg in segments:
        line = f"[{float(seg['start']):.1f}-{float(seg['end']):.1f}] {seg['text'].strip()}"
        if used + len(line) > char_budget:
            break
        lines.append(line)
        used += len(line) + 1
    transcript_block = "\n".join(lines)

    prompt = (
        f"You are an expert short-form video editor. Analyze this timestamped transcript "
        f"(total duration {total_duration:.1f}s) and select the top {num_clips} most engaging, "
        f"self-contained viral short clips.\n\n"
        f"Rules:\n"
        f"- Each clip MUST be between {int(min_duration)} and {int(max_duration)} seconds long.\n"
        f"- Start on a strong hook and end on a complete thought/payoff.\n"
        f"- Clips must NOT overlap each other.\n"
        f"- Score each clip 1-100 based on hook strength, emotional/informational value, and completeness.\n"
        f"- Return ONLY a valid JSON array (no markdown prose outside JSON) of objects with keys:\n"
        f'  "title" (catchy 4-8 words), "start" (number in seconds), "end" (number in seconds), '
        f'"score" (integer 1-100), "hook" (short 1-line hook), "reason" (1 sentence why it works).\n\n'
        f"Transcript:\n{transcript_block}\n"
    )

    parsed = None
    try:
        resp = requests.post(
            f"{host}/api/generate",
            json={
                "model": model,
                "prompt": prompt,
                "stream": False,
                "think": False,
                "options": {"temperature": 0.25, "num_predict": 1400},
            },
            timeout=180,
        )
        resp.raise_for_status()
        raw_text = resp.json().get("response", "")
        parsed = _extract_json_payload(raw_text)
    except Exception:
        parsed = None

    if isinstance(parsed, dict):
        parsed = parsed.get("clips") or parsed.get("highlights") or []

    results: list[dict[str, Any]] = []
    if isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict):
                continue
            try:
                raw_s = float(item.get("start", 0.0))
                raw_e = float(item.get("end", 0.0))
            except (TypeError, ValueError):
                continue
            if raw_e <= raw_s:
                continue
            s, e = _snap_to_segment_boundaries(raw_s, raw_e, segments, total_duration, min_duration, max_duration)
            if e - s < max(5.0, min_duration * 0.5):
                continue
            # Avoid heavy overlaps with already accepted clips
            overlaps = any(min(e, r["end"]) - max(s, r["start"]) > (e - s) * 0.45 for r in results)
            if overlaps:
                continue
            score = int(max(1, min(100, int(float(item.get("score", 80))))))
            results.append({
                "title": str(item.get("title") or f"Clip {len(results) + 1}").strip()[:80],
                "start": s,
                "end": e,
                "score": score,
                "hook": str(item.get("hook") or "").strip()[:140],
                "reason": str(item.get("reason") or "High-engagement highlight.").strip()[:220],
                "transcript": _clip_text_between(segments, s, e),
            })

    if not results:
        results = _fallback_highlights(segments, total_duration, num_clips, min_duration, max_duration)

    results.sort(key=lambda c: c["score"], reverse=True)
    results = results[:num_clips]
    if progress_cb:
        progress_cb(f"Ranked {len(results)} highlight clips", 100.0)
    return results
