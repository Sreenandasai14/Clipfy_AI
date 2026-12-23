"""AI Story Mode & Cinematic Montage Engine: multi-source multimodal planning, beat-synced cuts, NVENC rendering."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import cv2
import numpy as np
import requests
from scipy.signal import find_peaks

from clipify.pipeline.audio_mix import (
    SAMPLE_RATE,
    build_music_gain_curve,
    decode_audio_to_stereo_f32,
    soft_limit_audio,
)
from clipify.pipeline.downloader import download_youtube_video, is_youtube_url, probe_video
from clipify.pipeline.highlights import _extract_json_payload, resolve_ollama_model
from clipify.pipeline.music_library import MusicLibraryManager
from clipify.pipeline.music_recommender import recommend_music_for_clip
from clipify.pipeline.renderer import RESOLUTION_PRESETS, _encode_args, _escape_ass_path_for_ffmpeg
from clipify.pipeline.subtitles import generate_animated_ass
from clipify.pipeline.transcriber import transcribe_video
from clipify.platform.ffmpeg_env import get_ffmpeg_bin, nvenc_available

STORY_ASPECTS = {
    "9:16": lambda p: (p["w"], p["h"]),
    "16:9": lambda p: (p["h"], p["w"]),
    "1:1": lambda p: (p["w"], p["w"]),
}


def detect_music_beats(audio_path: str | Path, max_duration_s: float = 120.0) -> list[float]:
    """Detect musical beat/onset timestamps using numpy/scipy energy flux (zero extra dependencies)."""
    tmp_wav = Path(audio_path).with_suffix(".beats_tmp.wav")
    try:
        data, sr = decode_audio_to_stereo_f32(audio_path, tmp_wav, start_s=0.0, duration_s=max_duration_s)
    finally:
        tmp_wav.unlink(missing_ok=True)
    if data.size == 0:
        return []
    mono = np.mean(data, axis=1)
    hop = int(sr * 0.02)  # 20ms frames (50 Hz)
    n_frames = len(mono) // hop
    if n_frames < 10:
        return []
    frames = mono[: n_frames * hop].reshape(n_frames, hop)
    energy = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    flux = np.maximum(0.0, np.diff(energy, prepend=energy[0]))
    if float(np.max(flux)) <= 1e-6:
        return []
    norm_flux = flux / float(np.max(flux))
    # Minimum ~0.42s between detected strong beats (~142 BPM max)
    peaks, _ = find_peaks(norm_flux, distance=int(0.42 / 0.02), prominence=0.14)
    return [round(float(p * 0.02), 3) for p in peaks]


def _analyze_visual_scenes(video_path: str | Path, sample_interval_s: float = 1.5) -> list[dict[str, Any]]:
    """Sample frames to measure motion/action intensity and detect scene transitions + duplicate histograms."""
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        dur = total_frames / max(1.0, fps)
        scenes: list[dict[str, Any]] = []
        prev_gray = None
        prev_hist = None
        t = 0.0
        while t < dur:
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            small = cv2.resize(frame, (160, 90))
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            hist = cv2.calcHist([cv2.cvtColor(small, cv2.COLOR_BGR2HSV)], [0, 1], None, [16, 16], [0, 180, 0, 256])
            cv2.normalize(hist, hist)
            motion = 0.0
            scene_cut = False
            if prev_gray is not None:
                motion = float(np.mean(np.abs(gray.astype(np.float32) - prev_gray.astype(np.float32)))) / 255.0
            if prev_hist is not None:
                corr = float(cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL))
                scene_cut = corr < 0.65
            scenes.append({
                "t": round(t, 2),
                "motion": round(motion, 4),
                "scene_cut": scene_cut,
                "hist_sig": [round(float(x), 3) for x in hist.flatten()[:16]],
            })
            prev_gray = gray
            prev_hist = hist
            t += sample_interval_s
        return scenes
    finally:
        cap.release()


def _try_scoreboard_ocr(video_path: str | Path, timestamp_s: float) -> str:
    """Best-effort scoreboard OCR if system tesseract CLI is installed; returns '' otherwise."""
    tess = shutil.which("tesseract")
    if not tess:
        return ""
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return ""
    try:
        cap.set(cv2.CAP_PROP_POS_MSEC, timestamp_s * 1000.0)
        ok, frame = cap.read()
        if not ok or frame is None:
            return ""
        h, w = frame.shape[:2]
        # Bottom 20% strip where sports scoreboards typically appear
        roi = frame[int(h * 0.80):, :]
        tmp_img = Path(video_path).parent / "_ocr_roi.png"
        cv2.imwrite(str(tmp_img), roi)
        res = subprocess.run([tess, str(tmp_img), "stdout", "--psm", "6"], capture_output=True, text=True, timeout=8, check=False)
        tmp_img.unlink(missing_ok=True)
        return " ".join((res.stdout or "").split())[:140]
    except Exception:
        return ""
    finally:
        cap.release()


def _dedupe_story_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove overlapping or near-duplicate segments from the same source video."""
    kept: list[dict[str, Any]] = []
    for seg in segments:
        s_idx = seg["source_index"]
        st, en = float(seg["start"]), float(seg["end"])
        dup = False
        for k in kept:
            if k["source_index"] == s_idx:
                overlap = min(en, float(k["end"])) - max(st, float(k["start"]))
                if overlap > min(en - st, float(k["end"]) - float(k["start"])) * 0.35:
                    dup = True
                    break
        if not dup:
            kept.append(seg)
    return kept


class StoryEngine:
    """Orchestrates multi-source AI Story Mode & Cinematic Montage planning and NVENC rendering."""

    def __init__(self, workspace_root: str | Path, music_lib: MusicLibraryManager):
        self.root = Path(workspace_root).resolve()
        self.stories_dir = self.root / "story_jobs"
        self.stories_dir.mkdir(parents=True, exist_ok=True)
        self.music_lib = music_lib

    def _story_file(self, story_id: str) -> Path:
        return self.stories_dir / story_id / "story.json"

    def save_story(self, story: dict[str, Any]) -> None:
        sf = self._story_file(story["id"])
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps(story, indent=2), encoding="utf-8")

    def load_story(self, story_id: str) -> Optional[dict[str, Any]]:
        sf = self._story_file(story_id)
        if not sf.is_file():
            return None
        try:
            return json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            return None

    def list_stories(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for d in sorted(self.stories_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if d.is_dir():
                data = self.load_story(d.name)
                if data:
                    out.append(data)
        return out[:20]

    def plan_story(
        self,
        sources: list[str],
        *,
        mode: str = "story",
        prompt: str = "",
        subject: str = "",
        intro_duration: float = 8.0,
        montage_duration: float = 30.0,
        reference_source: Optional[str] = None,
        subtitles_enabled: bool = True,
        whisper_model: str = "small",
        story_id: Optional[str] = None,
        progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> dict[str, Any]:
        """Ingest 1+ sources (+ optional reference clip), analyze scenes, and plan an edit with Ollama Qwen."""
        sid = story_id or f"story_{uuid.uuid4().hex[:10]}"
        s_dir = self.stories_dir / sid
        s_dir.mkdir(parents=True, exist_ok=True)

        story: dict[str, Any] = {
            "id": sid,
            "created_at": time.time(),
            "mode": "director",
            "status": "planning",
            "stage": "Ingesting selected clip(s)",
            "progress": 5,
            "prompt": prompt.strip(),
            "subject": subject.strip(),
            "detected_subject": subject.strip(),
            "intro_duration": max(4.0, min(20.0, float(intro_duration))),
            "montage_duration": max(10.0, min(90.0, float(montage_duration))),
            "reference": None,
            "ocr_available": shutil.which("tesseract") is not None,
            "sources": [],
            "segments": [],
            "candidates": [],
            "music": {
                "track": None,
                "recommendations": [],
                "music_volume": 45,
                "intro_duck_volume": 12,
                "montage_elevation_volume": 72,
                "original_volume": 100,
                "beat_sync": True,
                "color_grade": True,
                "subtitles_enabled": bool(subtitles_enabled),
                "subtitle_style": "gold_pop",
                "keyframes": [],
            },
            "exports": [],
            "error": None,
        }

        def emit(stage: str, pct: float) -> None:
            story["stage"] = stage
            story["progress"] = int(max(0, min(100, round(pct))))
            self.save_story(story)
            if progress_cb:
                progress_cb(story)

        try:
            # 1. Ingest, transcribe, and analyze visual scenes for each source
            clean_sources = [s.strip() for s in sources if s and s.strip()]
            if not clean_sources:
                raise ValueError("Provide at least one authorized YouTube URL or local video file.")

            total_src = len(clean_sources)
            for idx, src in enumerate(clean_sources):
                src_dir = s_dir / "sources" / f"src_{idx:02d}"
                src_dir.mkdir(parents=True, exist_ok=True)
                emit(f"Ingesting source {idx + 1}/{total_src}", 5 + (idx / total_src) * 20)

                if is_youtube_url(src):
                    dl = download_youtube_video(src, src_dir)
                    v_path = dl["path"]
                    title = dl["title"]
                    meta = dl
                else:
                    p = Path(src)
                    if not p.is_file():
                        raise FileNotFoundError(f"Source video not found: {src}")
                    dest = src_dir / p.name
                    if p.resolve() != dest.resolve():
                        shutil.copy2(p, dest)
                    v_path = str(dest)
                    title = p.stem
                    meta = probe_video(v_path)

                emit(f"Transcribing source {idx + 1}/{total_src} (Faster-Whisper)", 25 + (idx / total_src) * 25)
                transcript = transcribe_video(v_path, src_dir, model_size=whisper_model)

                emit(f"Analyzing scene motion {idx + 1}/{total_src}", 50 + (idx / total_src) * 15)
                scenes = _analyze_visual_scenes(v_path, sample_interval_s=1.5)
                ocr_sample = _try_scoreboard_ocr(v_path, min(3.0, float(meta["duration"]) * 0.25))

                story["sources"].append({
                    "index": idx,
                    "title": title,
                    "path": v_path,
                    "duration": float(meta["duration"]),
                    "width": int(meta["width"]),
                    "height": int(meta["height"]),
                    "fps": float(meta["fps"]),
                    "transcript_path": str(src_dir / "transcript.json"),
                    "segments_count": len(transcript.get("segments", [])),
                    "scenes": scenes,
                    "ocr_sample": ocr_sample,
                })

            # 1b. Optional Reference Clip analysis (style, pacing, cut rhythm, duration)
            ref_src = (reference_source or "").strip()
            if ref_src:
                emit("Analyzing optional reference clip style & pacing", 66)
                ref_dir = s_dir / "reference"
                ref_dir.mkdir(parents=True, exist_ok=True)
                try:
                    if is_youtube_url(ref_src):
                        ref_dl = download_youtube_video(ref_src, ref_dir, max_height=720)
                        ref_path = ref_dl["path"]
                        ref_title = ref_dl["title"]
                        ref_meta = ref_dl
                    else:
                        rp = Path(ref_src)
                        if rp.is_file():
                            rdest = ref_dir / rp.name
                            if rp.resolve() != rdest.resolve():
                                shutil.copy2(rp, rdest)
                            ref_path = str(rdest)
                            ref_title = rp.stem
                            ref_meta = probe_video(ref_path)
                        else:
                            ref_path = None
                            ref_title = ""
                            ref_meta = {}
                    if ref_path:
                        ref_scenes = _analyze_visual_scenes(ref_path, sample_interval_s=1.0)
                        cuts = sum(1 for sc in ref_scenes if sc.get("scene_cut"))
                        ref_dur = float(ref_meta.get("duration") or 0.0)
                        avg_shot = round(ref_dur / max(1, cuts + 1), 2)
                        avg_motion = round(float(np.mean([sc["motion"] for sc in ref_scenes])), 3) if ref_scenes else 0.0
                        rw, rh = int(ref_meta.get("width") or 1080), int(ref_meta.get("height") or 1920)
                        ref_aspect = "9:16" if rh > rw else ("1:1" if rw == rh else "16:9")
                        story["reference"] = {
                            "title": ref_title,
                            "duration": round(ref_dur, 2),
                            "aspect": ref_aspect,
                            "scene_cuts": cuts,
                            "avg_shot_s": avg_shot,
                            "avg_motion": avg_motion,
                            "pacing": "Fast / High-Energy" if avg_shot < 3.0 else ("Balanced" if avg_shot < 6.0 else "Cinematic / Slow"),
                        }
                except Exception:
                    story["reference"] = None

            # 2. Build multimodal context for Ollama Qwen director planning
            emit("AI Director is planning your edit (Ollama Qwen)", 72)
            planned = self._plan_with_ollama(story)
            story["detected_subject"] = planned["detected_subject"]
            story["story_title"] = planned["story_title"]
            story["segments"] = planned["segments"]
            story["candidates"] = planned["candidates"]
            story["planner_model"] = planned["model"]

            # 3. Recommend suitable licensed elevation music via Openverse
            emit("Finding licensed elevation music (Openverse)", 86)
            combined_text = " ".join(seg.get("text", "") for seg in story["segments"])[:1200]
            try:
                rec = recommend_music_for_clip(
                    self.music_lib,
                    title=story.get("story_title") or story.get("prompt") or "Cinematic Comeback Montage",
                    transcript=combined_text or story.get("prompt", ""),
                    hook=f"{story['detected_subject']} cinematic elevation montage",
                    clip_duration=story["intro_duration"] + story["montage_duration"],
                    limit=5,
                )
                story["music"]["recommendations"] = rec.get("tracks", [])
                story["music"]["ai_mood"] = rec.get("mood", "Elevation / Cinematic")
                story["music"]["ai_reason"] = rec.get("reason", "")
                if rec.get("tracks"):
                    for cand in rec["tracks"]:
                        try:
                            cached = self.music_lib.download_or_get_cached(cand)
                            story["music"]["track"] = cached
                            break
                        except Exception:
                            continue
            except Exception:
                pass

            story["status"] = "planned"
            emit(f"Story plan ready ({len(story['segments'])} segments)", 100)
            return story
        except Exception as exc:
            story["status"] = "error"
            story["error"] = f"{type(exc).__name__}: {exc}"
            story["stage"] = "Planning failed"
            self.save_story(story)
            if progress_cb:
                progress_cb(story)
            return story

    def _plan_with_ollama(self, story: dict[str, Any]) -> dict[str, Any]:
        """Use local Ollama Qwen to connect intro announcement + performance montage segments across sources."""
        host, model = resolve_ollama_model()
        sources = story["sources"]
        mode = story["mode"]
        intro_dur = float(story["intro_duration"])
        montage_dur = float(story["montage_duration"])

        # Build compact multimodal summary across all sources
        catalog_lines: list[str] = []
        all_candidates: list[dict[str, Any]] = []

        for src in sources:
            tr = json.loads(Path(src["transcript_path"]).read_text(encoding="utf-8"))
            segs = tr.get("segments") or []
            scenes = src.get("scenes") or []
            catalog_lines.append(f"=== SOURCE {src['index']}: {src['title']} (dur={src['duration']:.1f}s) ===")
            if src.get("ocr_sample"):
                catalog_lines.append(f"  Scoreboard OCR: {src['ocr_sample']}")

            for seg in segs[:45]:
                st, en = float(seg["start"]), float(seg["end"])
                # Average visual motion inside this transcript segment
                m_vals = [sc["motion"] for sc in scenes if st <= sc["t"] <= en]
                avg_m = round(float(np.mean(m_vals)), 3) if m_vals else 0.0
                catalog_lines.append(f"  [src={src['index']} {st:.1f}-{en:.1f}s motion={avg_m}] {seg['text'].strip()}")
                all_candidates.append({
                    "id": f"cand_{src['index']}_{int(st * 10)}",
                    "source_index": src["index"],
                    "source_title": src["title"],
                    "start": round(st, 2),
                    "end": round(min(src["duration"], max(en, st + 3.0)), 2),
                    "text": seg["text"].strip(),
                    "motion": avg_m,
                })

            # Also add top high-motion visual action moments as candidates (in case action has little speech)
            top_motion = sorted(scenes, key=lambda sc: sc["motion"], reverse=True)[:5]
            for sc in top_motion:
                st = max(0.0, sc["t"] - 2.0)
                en = min(src["duration"], st + 5.0)
                if en - st >= 2.5:
                    all_candidates.append({
                        "id": f"act_{src['index']}_{int(st * 10)}",
                        "source_index": src["index"],
                        "source_title": src["title"],
                        "start": round(st, 2),
                        "end": round(en, 2),
                        "text": f"High-motion visual action moment (motion={sc['motion']:.3f})",
                        "motion": sc["motion"],
                    })

        catalog_text = "\n".join(catalog_lines)[:14000]
        user_prompt = story.get("prompt") or (
            "Create a cinematic comeback story with a clear introduction followed by high-energy performance highlights."
            if mode == "story"
            else "Create a high-energy beat-synchronized cinematic highlight montage."
        )
        subject_hint = story.get("subject") or "auto-detect from transcript"

        ref_note = ""
        if isinstance(story.get("reference"), dict):
            rf = story["reference"]
            ref_note = (
                f"\nOptional Reference Clip Provided: '{rf.get('title')}' "
                f"(dur={rf.get('duration')}s, aspect={rf.get('aspect')}, pacing={rf.get('pacing')}, "
                f"avg_shot={rf.get('avg_shot_s')}s, cuts={rf.get('scene_cuts')}, motion={rf.get('avg_motion')}). "
                "Match this reference clip's shot length, pacing, and energy where appropriate.\n"
            )

        llm_prompt = (
            "You are a senior film & sports montage editor. Plan a coherent multi-segment edit from the source catalog below.\n"
            f"Mode: {mode}\n"
            f"User Edit Prompt: {user_prompt}\n"
            f"Target Subject/Player/Topic: {subject_hint}\n"
            f"Target Intro Duration: ~{intro_dur:.0f}s (if dialogue/intro fits the prompt)\n"
            f"Target Montage Duration: ~{montage_dur:.0f}s (split into 3-6 punchy 3-7s clips)\n"
            f"{ref_note}\n"
            "Rules:\n"
            "- Maintain consistent subject/identity across sources; avoid unrelated highlights or duplicate replays.\n"
            "- Pick an 'intro' announcement/dialogue segment first if appropriate, then 'montage' highlight segments.\n"
            "- Rate confidence 0-100 honestly (if transcript does not explicitly name the subject, give confidence <= 60).\n"
            "- Return ONLY valid JSON with keys:\n"
            '  {"story_title": "...", "detected_subject": "...", "segments": ['
            '{"source_index": 0, "start": 0.0, "end": 8.0, "role": "intro", "label": "...", "confidence": 85, "slow_mo": false, "reason": "..."}]}'
            f"\n\nSource Catalog:\n{catalog_text}\n"
        )

        parsed = None
        if model:
            try:
                resp = requests.post(
                    f"{host}/api/generate",
                    json={
                        "model": model,
                        "prompt": llm_prompt,
                        "stream": False,
                        "think": False,
                        "options": {"temperature": 0.25, "num_predict": 1200},
                    },
                    timeout=120,
                )
                resp.raise_for_status()
                parsed = _extract_json_payload(resp.json().get("response", ""))
            except Exception:
                parsed = None

        planned_segs: list[dict[str, Any]] = []
        detected_subject = story.get("subject") or "Featured Subject"
        story_title = story.get("prompt")[:60] if story.get("prompt") else "AI Cinematic Story"

        if isinstance(parsed, dict) and isinstance(parsed.get("segments"), list):
            detected_subject = str(parsed.get("detected_subject") or detected_subject).strip()[:80]
            story_title = str(parsed.get("story_title") or story_title).strip()[:90]
            for idx, item in enumerate(parsed["segments"]):
                if not isinstance(item, dict):
                    continue
                s_idx = int(item.get("source_index", 0))
                if s_idx < 0 or s_idx >= len(sources):
                    continue
                src_dur = sources[s_idx]["duration"]
                st = max(0.0, min(src_dur - 1.0, float(item.get("start", 0.0))))
                en = max(st + 1.5, min(src_dur, float(item.get("end", st + 5.0))))
                conf = max(1, min(100, int(float(item.get("confidence", 70)))))
                role = "intro" if (mode == "story" and str(item.get("role", "")).lower() == "intro") else "montage"
                planned_segs.append({
                    "seg_id": f"seg_{idx + 1:02d}",
                    "source_index": s_idx,
                    "source_title": sources[s_idx]["title"],
                    "start": round(st, 2),
                    "end": round(en, 2),
                    "role": role,
                    "label": str(item.get("label") or f"{role.title()} #{idx + 1}").strip()[:80],
                    "confidence": conf,
                    "needs_confirmation": conf < 65,
                    "slow_mo": bool(item.get("slow_mo", False)) if role == "montage" else False,
                    "smart_zoom": True,
                    "reason": str(item.get("reason") or "").strip()[:180],
                    "text": "",
                })

        planned_segs = _dedupe_story_segments(planned_segs)

        # Deterministic fallback if LLM returned no usable segments
        if not planned_segs:
            src0 = sources[0]
            if mode == "story":
                i_end = min(src0["duration"], intro_dur)
                planned_segs.append({
                    "seg_id": "seg_01",
                    "source_index": 0,
                    "source_title": src0["title"],
                    "start": 0.0,
                    "end": round(i_end, 2),
                    "role": "intro",
                    "label": "Opening Introduction",
                    "confidence": 60,
                    "needs_confirmation": True,
                    "slow_mo": False,
                    "smart_zoom": True,
                    "reason": "Opening dialogue segment (confirm or trim as needed).",
                    "text": "",
                })
            # Pick top high-motion montage slices across all sources
            rem = montage_dur
            seg_n = len(planned_segs) + 1
            for cand in sorted(all_candidates, key=lambda x: x["motion"], reverse=True):
                if rem <= 2.0 or len(planned_segs) >= 6:
                    break
                st, en = cand["start"], min(cand["end"], cand["start"] + 5.5)
                if en - st < 2.0:
                    continue
                planned_segs.append({
                    "seg_id": f"seg_{seg_n:02d}",
                    "source_index": cand["source_index"],
                    "source_title": cand["source_title"],
                    "start": st,
                    "end": round(en, 2),
                    "role": "montage",
                    "label": f"Highlight Moment #{seg_n}",
                    "confidence": 58,
                    "needs_confirmation": True,
                    "slow_mo": seg_n % 2 == 0,
                    "smart_zoom": True,
                    "reason": cand["text"],
                    "text": cand["text"],
                })
                rem -= (en - st)
                seg_n += 1
            planned_segs = _dedupe_story_segments(planned_segs)

        return {
            "story_title": story_title,
            "detected_subject": detected_subject,
            "segments": planned_segs,
            "candidates": _dedupe_story_segments(all_candidates)[:20],
            "model": model or "heuristic",
        }

    def update_story(self, story_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        story = self.load_story(story_id)
        if not story:
            raise FileNotFoundError(f"Story not found: {story_id}")
        if isinstance(payload.get("segments"), list):
            cleaned = []
            for idx, seg in enumerate(payload["segments"]):
                s_idx = int(seg.get("source_index", 0))
                if s_idx < 0 or s_idx >= len(story["sources"]):
                    continue
                max_d = story["sources"][s_idx]["duration"]
                st = max(0.0, min(max_d - 0.5, float(seg.get("start", 0.0))))
                en = max(st + 0.5, min(max_d, float(seg.get("end", st + 3.0))))
                cleaned.append({
                    "seg_id": str(seg.get("seg_id") or f"seg_{idx + 1:02d}"),
                    "source_index": s_idx,
                    "source_title": story["sources"][s_idx]["title"],
                    "start": round(st, 2),
                    "end": round(en, 2),
                    "role": "intro" if seg.get("role") == "intro" else "montage",
                    "label": str(seg.get("label") or f"Segment {idx + 1}")[:80],
                    "confidence": int(seg.get("confidence", 80)),
                    "needs_confirmation": bool(seg.get("needs_confirmation", False)),
                    "slow_mo": bool(seg.get("slow_mo", False)),
                    "smart_zoom": bool(seg.get("smart_zoom", True)),
                    "reason": str(seg.get("reason") or "")[:180],
                    "text": str(seg.get("text") or "")[:240],
                })
            story["segments"] = cleaned
        if isinstance(payload.get("music"), dict):
            story["music"].update(payload["music"])
        self.save_story(story)
        return story

    def render_story(
        self,
        story_id: str,
        *,
        resolution: str = "1080p",
        aspect: str = "9:16",
        fps: int = 30,
    ) -> dict[str, Any]:
        """Render the complete multi-segment cinematic story/montage into one continuous NVENC MP4."""
        story = self.load_story(story_id)
        if not story:
            raise FileNotFoundError(f"Story not found: {story_id}")
        segments = story.get("segments") or []
        if not segments:
            raise ValueError("Story has no segments to render.")

        res_key = resolution.lower()
        preset = RESOLUTION_PRESETS.get(res_key, RESOLUTION_PRESETS["1080p"])
        aspect_key = aspect if aspect in STORY_ASPECTS else "9:16"
        out_w, out_h = STORY_ASPECTS[aspect_key](preset)
        use_nvenc = nvenc_available()
        ffmpeg = get_ffmpeg_bin()

        s_dir = self.stories_dir / story_id
        work = s_dir / "render_work"
        work.mkdir(parents=True, exist_ok=True)
        music_cfg = story.get("music") or {}
        track = music_cfg.get("track")
        music_path = track.get("local_path") if isinstance(track, dict) else None
        if music_path and not Path(music_path).is_file():
            music_path = None

        # 1. Optional beat detection for snapping montage cuts
        beats: list[float] = []
        if music_path and bool(music_cfg.get("beat_sync", True)):
            beats = detect_music_beats(music_path)

        # 2. Render each segment normalized to identical resolution/fps/audio + optional slow-mo & color grade
        color_grade = bool(music_cfg.get("color_grade", True))
        seg_files: list[Path] = []
        seg_durations: list[float] = []
        intro_end_time = 0.0
        timeline_words: list[dict[str, Any]] = []
        cursor_t = 0.0

        # Preload transcripts per source for subtitle remapping
        src_words_map: dict[int, list[dict[str, Any]]] = {}
        for src in story["sources"]:
            tp = Path(src["transcript_path"])
            if tp.is_file():
                src_words_map[src["index"]] = json.loads(tp.read_text(encoding="utf-8")).get("words", [])

        for idx, seg in enumerate(segments):
            src = story["sources"][seg["source_index"]]
            st = float(seg["start"])
            en = float(seg["end"])
            raw_dur = max(0.8, en - st)

            # Snap montage segment duration to nearest beat interval if beats detected
            if seg["role"] == "montage" and len(beats) >= 3:
                target_t = cursor_t + raw_dur
                nearest_beat = min(beats, key=lambda b: abs(b - target_t))
                if abs(nearest_beat - target_t) <= 0.65 and (nearest_beat - cursor_t) >= 1.5:
                    raw_dur = min(src["duration"] - st, max(1.5, nearest_beat - cursor_t))
                    en = st + raw_dur

            slow_mo = bool(seg.get("slow_mo", False)) and seg["role"] == "montage"
            speed = 0.78 if slow_mo else 1.0
            eff_dur = raw_dur / speed

            # Crop to target aspect + scale + subtle smart zoom + optional cinematic color grade
            vf_parts = [
                f"scale={out_w}:{out_h}:force_original_aspect_ratio=increase:flags=lanczos",
                f"crop={out_w}:{out_h}",
                f"fps={fps}",
            ]
            if seg.get("smart_zoom", True):
                # Subtle 4% crisp zoom-in for cinematic framing
                zw = int(out_w * 1.04) - (int(out_w * 1.04) % 2)
                zh = int(out_h * 1.04) - (int(out_h * 1.04) % 2)
                vf_parts.append(f"scale={zw}:{zh}:flags=lanczos,crop={out_w}:{out_h}")
            if slow_mo:
                vf_parts.append(f"setpts={1.0 / speed:.4f}*PTS")
            if color_grade:
                vf_parts.append("eq=contrast=1.07:saturation=1.16:brightness=0.015,colorbalance=rs=0.03:bs=-0.03")

            af_parts = ["aresample=48000"]
            if slow_mo:
                af_parts.append(f"atempo={speed:.3f}")

            seg_out = work / f"part_{idx:02d}.mp4"
            cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{st:.3f}", "-t", f"{raw_dur:.3f}",
                "-i", src["path"],
                "-vf", ",".join(vf_parts),
                "-af", ",".join(af_parts),
                *_encode_args(res_key, use_nvenc),
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                str(seg_out),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
            if res.returncode != 0 and use_nvenc:
                cmd_cpu = [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{st:.3f}", "-t", f"{raw_dur:.3f}",
                    "-i", src["path"],
                    "-vf", ",".join(vf_parts),
                    "-af", ",".join(af_parts),
                    *_encode_args(res_key, False),
                    "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                    str(seg_out),
                ]
                res = subprocess.run(cmd_cpu, capture_output=True, text=True, timeout=300, check=False)
            if res.returncode != 0:
                raise RuntimeError(f"Segment {idx + 1} render failed: {res.stderr[-400:]}")

            # Collect remapped words for optional subtitles
            for w in src_words_map.get(seg["source_index"], []):
                ws, we = float(w["start"]), float(w["end"])
                if st <= (ws + we) * 0.5 <= en:
                    ns = cursor_t + max(0.0, (ws - st) / speed)
                    ne = cursor_t + min(eff_dur, max(0.06, (we - st) / speed))
                    timeline_words.append({"word": w["word"], "start": round(ns, 3), "end": round(max(ns + 0.05, ne), 3)})

            seg_files.append(seg_out)
            seg_durations.append(eff_dur)
            cursor_t += eff_dur
            if seg["role"] == "intro":
                intro_end_time = cursor_t

        # 3. Stitch segments cleanly with smooth xfade transitions (or single-file copy)
        stitched_video = work / "stitched_raw.mp4"
        if len(seg_files) == 1:
            shutil.copy2(seg_files[0], stitched_video)
            total_dur = seg_durations[0]
        else:
            xf_dur = 0.35
            inputs: list[str] = []
            for p in seg_files:
                inputs += ["-i", str(p)]
            v_filters: list[str] = []
            a_filters: list[str] = []
            v_cur = "[0:v]"
            a_cur = "[0:a]"
            running = seg_durations[0]
            for i in range(1, len(seg_files)):
                offset = max(0.1, running - xf_dur)
                v_next = f"[v{i}]" if i < len(seg_files) - 1 else "[vout]"
                a_next = f"[a{i}]" if i < len(seg_files) - 1 else "[aout]"
                v_filters.append(f"{v_cur}[{i}:v]xfade=transition=fade:duration={xf_dur}:offset={offset:.3f}{v_next}")
                a_filters.append(f"{a_cur}[{i}:a]acrossfade=d={xf_dur}{a_next}")
                v_cur, a_cur = v_next, a_next
                running = offset + seg_durations[i]
            total_dur = running
            fc = ";".join(v_filters + a_filters)
            cmd_st = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                *inputs,
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "[aout]",
                *_encode_args(res_key, use_nvenc),
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                str(stitched_video),
            ]
            res_st = subprocess.run(cmd_st, capture_output=True, text=True, timeout=420, check=False)
            if res_st.returncode != 0:
                # Safe concat demuxer fallback if xfade hits short-clip edge case
                lst = work / "concat_list.txt"
                lst.write_text("\n".join(f"file '{p.resolve().as_posix()}'" for p in seg_files), encoding="utf-8")
                subprocess.run(
                    [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(stitched_video)],
                    check=True, timeout=300,
                )
                total_dur = sum(seg_durations)

        # 4. Mix Story Audio (clear intro dialogue with ducking -> elevated music intensity during montage)
        mixed_wav = work / "story_mixed_audio.wav"
        orig_data, sr = decode_audio_to_stereo_f32(stitched_video, work / "stitched_orig.wav")
        n_samples = orig_data.shape[0]
        dur_audio = n_samples / float(sr)

        # Keep intro dialogue loud (100%), slightly soften montage ambient audio (55%) so elevation music shines
        orig_env = np.ones(n_samples, dtype=np.float32) * (float(music_cfg.get("original_volume", 100)) / 100.0)
        if intro_end_time > 0.2 and intro_end_time < dur_audio:
            split_i = int(intro_end_time * sr)
            orig_env[split_i:] *= 0.55

        if music_path:
            # Speech ducking covers the entire intro so dialogue stays crystal clear; montage elevates smoothly!
            speech_iv = [(0.0, intro_end_time)] if intro_end_time > 0.2 else []
            audio_settings = {
                "music_file": music_path,
                "music_muted": False,
                "music_volume": int(music_cfg.get("music_volume", 45)),
                "ducking_enabled": True,
                "ducking_volume": int(music_cfg.get("intro_duck_volume", 12)),
                "ending_elevation_enabled": True,
                "ending_elevation_start": round(max(0.0, intro_end_time), 2),
                "ending_elevation_target": int(music_cfg.get("montage_elevation_volume", 72)),
                "music_fade_in": 0.4,
                "music_fade_out": 1.2,
                "music_start_offset": 0.0,
                "keyframes": music_cfg.get("keyframes") or [],
            }
            times_c, gain_c = build_music_gain_curve(dur_audio, audio_settings, speech_iv, step_s=0.01)
            raw_m, _ = decode_audio_to_stereo_f32(music_path, work / "story_music.wav")
            if raw_m.shape[0] > 0:
                reps = int(np.ceil(n_samples / raw_m.shape[0]))
                m_buf = np.tile(raw_m, (reps, 1))[:n_samples]
                s_times = np.linspace(0.0, dur_audio, n_samples, dtype=np.float32)
                s_gain = np.interp(s_times, times_c, gain_c).astype(np.float32)
                mixed = orig_data * orig_env[:, None] + m_buf * s_gain[:, None]
            else:
                mixed = orig_data * orig_env[:, None]
        else:
            mixed = orig_data * orig_env[:, None]

        mixed = soft_limit_audio(mixed, threshold=0.90, ceiling=0.97)
        import soundfile as sf
        sf.write(str(mixed_wav), mixed, sr, subtype="PCM_16")

        # 5. Final mux + optional animated subtitles (watermark-free NVENC MP4)
        out_name = f"story_{res_key}_{aspect_key.replace(':', 'x')}_{fps}fps.mp4"
        final_out = s_dir / "exports" / out_name
        final_out.parent.mkdir(parents=True, exist_ok=True)

        subs_on = bool(music_cfg.get("subtitles_enabled", True))
        vf_final: list[str] = []
        if subs_on and timeline_words:
            ass_file = generate_animated_ass(
                timeline_words,
                work / f"story_subs_{res_key}.ass",
                play_res_x=out_w,
                play_res_y=out_h,
                style_key=str(music_cfg.get("subtitle_style", "gold_pop")),
            )
            vf_final.append(f"ass='{_escape_ass_path_for_ffmpeg(ass_file)}'")

        def _final_mux(nv_flag: bool) -> subprocess.CompletedProcess:
            cmd_f = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(stitched_video),
                "-i", str(mixed_wav),
                "-map", "0:v:0", "-map", "1:a:0",
            ]
            if vf_final:
                cmd_f += ["-vf", ",".join(vf_final), *_encode_args(res_key, nv_flag)]
            else:
                cmd_f += ["-c:v", "copy"]
            cmd_f += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-shortest", "-movflags", "+faststart", str(final_out)]
            return subprocess.run(cmd_f, capture_output=True, text=True, timeout=480, check=False)

        enc_used = "h264_nvenc" if use_nvenc else "libx264"
        proc = _final_mux(use_nvenc)
        if proc.returncode != 0 and use_nvenc:
            proc = _final_mux(False)
            enc_used = "libx264"
        if proc.returncode != 0:
            raise RuntimeError(f"Final story mux failed: {proc.stderr[-500:]}")

        meta = probe_video(final_out)
        export_rec = {
            "filename": out_name,
            "path": str(final_out),
            "resolution": res_key,
            "aspect": aspect_key,
            "fps": meta["fps"],
            "width": meta["width"],
            "height": meta["height"],
            "duration": round(meta["duration"], 2),
            "size_bytes": final_out.stat().st_size,
            "encoder": enc_used,
            "beats_detected": len(beats),
            "subtitles_applied": bool(vf_final),
            "created_at": time.time(),
        }
        story["latest_export"] = export_rec
        story.setdefault("exports", []).insert(0, export_rec)
        story["status"] = "rendered"
        self.save_story(story)
        return export_rec
