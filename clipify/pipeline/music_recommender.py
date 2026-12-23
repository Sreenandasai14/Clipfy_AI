"""AI Music Recommendation using existing local Ollama Qwen model + Openverse Audio API."""

from __future__ import annotations

import json
import re
from typing import Any, Optional

import requests

from clipify.pipeline.highlights import _extract_json_payload, resolve_ollama_model
from clipify.pipeline.music_library import LICENSE_PRIORITY, MUSIC_CATEGORIES, MusicLibraryManager


def _fallback_mood_and_queries(title: str, transcript: str) -> dict[str, Any]:
    text = f"{title} {transcript}".lower()
    if any(k in text for k in ("money", "million", "willpower", "success", "grind", "win", "build", "work")):
        return {
            "mood": "Motivation / Elevation",
            "category": "Motivation",
            "queries": ["motivational inspiring instrumental", "cinematic rising background music"],
            "reason": "Driven, ambitious transcript benefits from an uplifting motivational beat.",
        }
    if any(k in text for k in ("leaving", "pain", "hard", "quit", "lost", "story", "years", "remember")):
        return {
            "mood": "Emotional / Cinematic",
            "category": "Emotional",
            "queries": ["emotional piano cinematic instrumental", "dramatic reflective background music"],
            "reason": "Reflective narrative pairs best with warm emotional piano or cinematic strings.",
        }
    if any(k in text for k in ("secret", "danger", "mistake", "warning", "dark", "mystery")):
        return {
            "mood": "Suspense / Tension",
            "category": "Suspense",
            "queries": ["suspense tension ambient background", "cinematic dark thriller instrumental"],
            "reason": "High-curiosity topic suits subtle tension and suspense underscoring.",
        }
    return {
        "mood": "Cinematic / Instrumental",
        "category": "Cinematic",
        "queries": ["cinematic instrumental background music", "modern upbeat ambient beat"],
        "reason": "Balanced instrumental underscore keeps dialogue clear and engaging.",
    }


def analyze_clip_music_intent(
    title: str,
    transcript: str,
    hook: str = "",
    ollama_host: Optional[str] = None,
    ollama_model: Optional[str] = None,
) -> dict[str, Any]:
    """Use local Ollama Qwen to analyze clip mood/context and generate music search queries."""
    host, model = resolve_ollama_model(ollama_host, ollama_model)
    fallback = _fallback_mood_and_queries(title, transcript)
    if not model:
        return {**fallback, "model": "heuristic"}

    snippet = (transcript or "").strip()[:1400]
    cats = ", ".join(MUSIC_CATEGORIES.keys())
    prompt = (
        "You are a video editor choosing royalty-free background music for a short-form vertical clip.\n"
        f"Clip Title: {title}\n"
        f"Hook: {hook}\n"
        f"Transcript: {snippet}\n\n"
        f"Choose the best mood, one category from [{cats}], and 2 concise instrumental music search queries "
        "suitable for Openverse Audio API (avoid copyrighted song titles or famous artist names).\n"
        'Return ONLY valid JSON: {"mood": "...", "category": "...", "queries": ["query 1", "query 2"], "reason": "1 sentence"}.'
    )

    try:
        resp = requests.post(
            f"{host}/api/generate",
            json={
                "model": model,
                "prompt": prompt,
                "stream": False,
                "think": False,
                "options": {"temperature": 0.3, "num_predict": 260},
            },
            timeout=90,
        )
        resp.raise_for_status()
        parsed = _extract_json_payload(resp.json().get("response", ""))
        if isinstance(parsed, dict) and isinstance(parsed.get("queries"), list) and parsed["queries"]:
            cat = str(parsed.get("category") or fallback["category"])
            if cat not in MUSIC_CATEGORIES:
                cat = fallback["category"]
            queries = [str(q).strip() for q in parsed["queries"] if str(q).strip()][:3]
            return {
                "mood": str(parsed.get("mood") or fallback["mood"]).strip()[:80],
                "category": cat,
                "queries": queries or fallback["queries"],
                "reason": str(parsed.get("reason") or fallback["reason"]).strip()[:220],
                "model": model,
            }
    except Exception:
        pass

    return {**fallback, "model": f"{model} (fallback)"}


def recommend_music_for_clip(
    library: MusicLibraryManager,
    title: str,
    transcript: str,
    hook: str = "",
    clip_duration: float = 15.0,
    limit: int = 5,
) -> dict[str, Any]:
    """Analyze clip with Ollama Qwen and return 5 licensed Openverse tracks ranked for fit."""
    intent = analyze_clip_music_intent(title=title, transcript=transcript, hook=hook)
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    for q in intent["queries"]:
        try:
            hits = library.search_openverse(query=q, page_size=8, min_duration_s=8.0)
        except Exception:
            hits = []
        for h in hits:
            if h["id"] not in seen:
                seen.add(h["id"])
                candidates.append(h)

    if len(candidates) < limit:
        try:
            cat_hits = library.search_openverse(category=intent["category"], page_size=10, min_duration_s=8.0)
            for h in cat_hits:
                if h["id"] not in seen:
                    seen.add(h["id"])
                    candidates.append(h)
        except Exception:
            pass

    # Rank: CC0/PDM first, then tracks long enough to cover clip duration cleanly
    def _rank_key(t: dict[str, Any]) -> tuple[int, int, float]:
        lic_rank = LICENSE_PRIORITY.get(t.get("license", "by"), 5)
        dur = float(t.get("duration") or 0.0)
        covers_clip = 0 if dur >= clip_duration else 1
        return (lic_rank, covers_clip, -min(dur, 240.0))

    candidates.sort(key=_rank_key)
    top_tracks = candidates[:limit]

    return {
        "mood": intent["mood"],
        "category": intent["category"],
        "queries": intent["queries"],
        "reason": intent["reason"],
        "model": intent["model"],
        "tracks": top_tracks,
    }
