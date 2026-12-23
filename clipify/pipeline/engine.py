"""End-to-end Clipify AI job orchestrator with persistence and per-clip resolution exports."""

from __future__ import annotations

import json
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from clipify.pipeline.audio_mix import (
    compute_waveform_peaks,
    decode_audio_to_stereo_f32,
    default_editor_settings,
    extract_speech_intervals,
    mix_clip_audio,
    probe_audio_duration,
)
from clipify.pipeline.downloader import download_youtube_video, is_youtube_url, probe_video
from clipify.pipeline.highlights import detect_highlights
from clipify.pipeline.renderer import RESOLUTION_PRESETS, render_clip
from clipify.pipeline.silence import detect_keep_intervals, remap_words_for_intervals
from clipify.pipeline.transcriber import transcribe_video


class ClipifyEngine:
    def __init__(self, workspace_root: str | Path):
        self.root = Path(workspace_root).resolve()
        self.jobs_dir = self.root / "studio_jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

    def _job_file(self, job_id: str) -> Path:
        return self.jobs_dir / job_id / "job.json"

    def save_job(self, job: dict[str, Any]) -> None:
        jf = self._job_file(job["id"])
        jf.parent.mkdir(parents=True, exist_ok=True)
        jf.write_text(json.dumps(job, indent=2), encoding="utf-8")

    def load_job(self, job_id: str) -> Optional[dict[str, Any]]:
        jf = self._job_file(job_id)
        if not jf.is_file():
            return None
        try:
            return json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            return None

    def list_jobs(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for d in sorted(self.jobs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not d.is_dir():
                continue
            data = self.load_job(d.name)
            if data:
                items.append(data)
        return items[:25]

    def run_job(
        self,
        source: str,
        *,
        num_clips: int = 5,
        min_duration: float = 20.0,
        max_duration: float = 60.0,
        resolution: str = "1080p",
        aspect: str = "9:16",
        remove_silence: bool = True,
        animated_subtitles: bool = True,
        subtitle_style: str = "gold_pop",
        face_tracking: bool = True,
        smart_zoom: bool = True,
        whisper_model: str = "small",
        ollama_model: Optional[str] = None,
        job_id: Optional[str] = None,
        progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> dict[str, Any]:
        jid = job_id or f"job_{uuid.uuid4().hex[:10]}"
        job_dir = self.jobs_dir / jid
        job_dir.mkdir(parents=True, exist_ok=True)

        job: dict[str, Any] = {
            "id": jid,
            "created_at": time.time(),
            "status": "running",
            "stage": "Initializing",
            "progress": 2,
            "source": source,
            "title": "",
            "options": {
                "num_clips": num_clips,
                "min_duration": min_duration,
                "max_duration": max_duration,
                "resolution": resolution,
                "aspect": aspect,
                "remove_silence": remove_silence,
                "animated_subtitles": animated_subtitles,
                "subtitle_style": subtitle_style,
                "face_tracking": face_tracking,
                "smart_zoom": smart_zoom,
                "whisper_model": whisper_model,
            },
            "clips": [],
            "error": None,
        }

        def emit(stage: str, pct: float) -> None:
            job["stage"] = stage
            job["progress"] = int(max(0, min(100, round(pct))))
            self.save_job(job)
            if progress_cb:
                progress_cb(job)

        try:
            # Stage 1: Ingest video
            if is_youtube_url(source):
                emit("Downloading authorized YouTube video", 5)
                dl = download_youtube_video(
                    source,
                    job_dir / "source",
                    progress_cb=lambda msg, p: emit(msg, 5 + p * 0.20),
                )
                video_path = dl["path"]
                job["title"] = dl["title"]
                job["video_meta"] = dl
            else:
                local_src = Path(source)
                if not local_src.is_file():
                    raise FileNotFoundError(f"Video file not found: {source}")
                dest = job_dir / "source" / local_src.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                if local_src.resolve() != dest.resolve():
                    shutil.copy2(local_src, dest)
                video_path = str(dest)
                meta = probe_video(video_path)
                job["title"] = local_src.stem
                job["video_meta"] = {"path": video_path, "title": local_src.stem, **meta}

            job["source_video_path"] = video_path
            emit("Transcribing speech (Faster-Whisper)", 28)

            # Stage 2: Transcribe
            transcript = transcribe_video(
                video_path,
                job_dir / "work",
                model_size=whisper_model,
                progress_cb=lambda msg, p: emit(msg, 28 + p * 0.22),
            )

            # Stage 3: Highlight detection & ranking (Ollama Qwen 3.5 9B)
            emit("Detecting & ranking viral highlights (Ollama)", 52)
            highlights = detect_highlights(
                transcript,
                num_clips=num_clips,
                min_duration=min_duration,
                max_duration=max_duration,
                ollama_model=ollama_model,
                progress_cb=lambda msg, p: emit(msg, 52 + p * 0.13),
            )

            # Stage 4: Render each clip
            words = transcript.get("words") or []
            total = max(1, len(highlights))
            for idx, h in enumerate(highlights, 1):
                clip_id = f"clip_{idx:02d}"
                emit(f"Rendering clip {idx}/{total}: {h['title']}", 65 + ((idx - 1) / total) * 32)
                out_file = job_dir / "clips" / f"{clip_id}_{resolution.lower()}.mp4"
                render_info = render_clip(
                    video_path,
                    out_file,
                    job_dir / "work" / clip_id,
                    clip_start=float(h["start"]),
                    clip_end=float(h["end"]),
                    words=words,
                    resolution=resolution,
                    aspect=aspect,
                    remove_silence=remove_silence,
                    animated_subtitles=animated_subtitles,
                    subtitle_style=subtitle_style,
                    face_tracking=face_tracking,
                    smart_zoom=smart_zoom,
                )
                job["clips"].append({
                    "clip_id": clip_id,
                    "rank": idx,
                    "title": h["title"],
                    "score": h["score"],
                    "hook": h.get("hook", ""),
                    "reason": h.get("reason", ""),
                    "transcript": h.get("transcript", ""),
                    "start": h["start"],
                    "end": h["end"],
                    "duration": render_info["duration"],
                    "encoder": render_info["encoder"],
                    "silence_cuts": render_info["silence_cuts"],
                    "faces_detected": render_info["faces_detected"],
                    "exports": {
                        resolution.lower(): out_file.name,
                    },
                    "preview_file": out_file.name,
                    "original_preview_file": out_file.name,
                    "edited_preview_file": None,
                    "editor_settings": default_editor_settings(
                        subtitle_enabled=animated_subtitles,
                        subtitle_style=subtitle_style,
                        clip_duration=render_info["duration"],
                    ),
                })
                self.save_job(job)

            job["status"] = "done"
            emit(f"Completed {len(job['clips'])} clips", 100)
            return job
        except Exception as exc:
            job["status"] = "error"
            job["error"] = f"{type(exc).__name__}: {exc}"
            job["stage"] = "Failed"
            self.save_job(job)
            if progress_cb:
                progress_cb(job)
            return job

    def _get_clip_and_job(self, job_id: str, clip_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        job = self.load_job(job_id)
        if not job:
            raise FileNotFoundError(f"Job not found: {job_id}")
        clip = next((c for c in job.get("clips", []) if c["clip_id"] == clip_id), None)
        if not clip:
            raise FileNotFoundError(f"Clip not found: {clip_id}")
        if not clip.get("original_preview_file"):
            clip["original_preview_file"] = clip.get("preview_file")
        if not isinstance(clip.get("editor_settings"), dict):
            opts = job.get("options", {})
            clip["editor_settings"] = default_editor_settings(
                subtitle_enabled=bool(opts.get("animated_subtitles", True)),
                subtitle_style=str(opts.get("subtitle_style", "gold_pop")),
                clip_duration=float(clip.get("duration") or 15.0),
            )
            self.save_job(job)
        return job, clip

    def _clip_audio_context(self, job: dict[str, Any], clip: dict[str, Any]) -> dict[str, Any]:
        """Resolve clean clip audio source, seek range, and remapped speech words without re-transcribing."""
        job_dir = self.jobs_dir / job["id"]
        work_dir = job_dir / "work" / clip["clip_id"]
        work_dir.mkdir(parents=True, exist_ok=True)
        opts = job.get("options", {})

        transcript_file = job_dir / "work" / "transcript.json"
        all_words = []
        if transcript_file.is_file():
            all_words = json.loads(transcript_file.read_text(encoding="utf-8")).get("words", [])

        intervals_cache = work_dir / "keep_intervals.json"
        clip_start = float(clip["start"])
        clip_end = float(clip["end"])
        if bool(opts.get("remove_silence", True)):
            if intervals_cache.is_file():
                keep_intervals = [(float(a), float(b)) for a, b in json.loads(intervals_cache.read_text(encoding="utf-8"))]
            else:
                keep_intervals = detect_keep_intervals(job["source_video_path"], clip_start, clip_end)
                intervals_cache.write_text(json.dumps(keep_intervals), encoding="utf-8")
        else:
            keep_intervals = [(0.0, round(max(0.2, clip_end - clip_start), 3))]

        remapped_words = remap_words_for_intervals(all_words, clip_start, keep_intervals)
        cut_video = work_dir / "cut_clip.mp4"
        if len(keep_intervals) > 1 and cut_video.is_file():
            audio_src = cut_video
            src_start = None
            src_dur = None
        else:
            ks, ke = keep_intervals[0]
            audio_src = Path(job["source_video_path"])
            src_start = clip_start + ks
            src_dur = max(0.2, ke - ks)

        return {
            "work_dir": work_dir,
            "all_words": all_words,
            "remapped_words": remapped_words,
            "audio_src": audio_src,
            "src_start": src_start,
            "src_dur": src_dur,
            "duration": round(sum(ke - ks for ks, ke in keep_intervals), 3),
        }

    def get_clip_editor_data(self, job_id: str, clip_id: str) -> dict[str, Any]:
        job, clip = self._get_clip_and_job(job_id, clip_id)
        ctx = self._clip_audio_context(job, clip)
        work_dir: Path = ctx["work_dir"]
        settings = clip["editor_settings"]

        # Speech waveform + speech intervals
        orig_wav = work_dir / "editor_orig_audio.wav"
        orig_data, sr = decode_audio_to_stereo_f32(ctx["audio_src"], orig_wav, start_s=ctx["src_start"], duration_s=ctx["src_dur"])
        speech_waveform = compute_waveform_peaks(orig_data, bins=180)
        speech_intervals = extract_speech_intervals(ctx["remapped_words"], audio_data=orig_data, sr=sr)

        # Music waveform (if music uploaded)
        music_waveform: list[float] = []
        music_file = settings.get("music_file")
        if music_file and Path(music_file).is_file():
            m_wav = work_dir / "editor_music_wave.wav"
            trim_s = max(0.0, float(settings.get("music_trim_start", 0.0)))
            trim_e = max(0.0, float(settings.get("music_trim_end", 0.0)))
            m_dur = (trim_e - trim_s) if trim_e > trim_s + 0.1 else None
            m_data, _ = decode_audio_to_stereo_f32(music_file, m_wav, start_s=trim_s, duration_s=m_dur)
            music_waveform = compute_waveform_peaks(m_data, bins=180)

        return {
            "job_id": job_id,
            "clip": clip,
            "duration": ctx["duration"],
            "settings": settings,
            "speech_intervals": [[round(s, 3), round(e, 3)] for s, e in speech_intervals],
            "speech_waveform": speech_waveform,
            "music_waveform": music_waveform,
            "original_preview_url": f"/api/jobs/{job_id}/clips/{clip_id}/preview?source=original",
            "edited_preview_url": (
                f"/api/jobs/{job_id}/clips/{clip_id}/preview?source=edited"
                if clip.get("edited_preview_file")
                else None
            ),
        }

    def save_clip_settings(self, job_id: str, clip_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        job, clip = self._get_clip_and_job(job_id, clip_id)
        cur = dict(clip["editor_settings"])

        bool_keys = ("subtitles_enabled", "music_muted", "music_loop", "ducking_enabled", "ending_elevation_enabled")
        int_keys = ("original_volume", "music_volume", "ducking_volume", "ending_elevation_target")
        float_keys = ("music_trim_start", "music_trim_end", "music_start_offset", "music_fade_in", "music_fade_out", "ending_elevation_start")

        for k in bool_keys:
            if k in updates:
                cur[k] = bool(updates[k])
        for k in int_keys:
            if k in updates:
                cur[k] = max(0, min(100, int(float(updates[k]))))
        for k in float_keys:
            if k in updates:
                cur[k] = max(0.0, round(float(updates[k]), 3))
        if "subtitle_style" in updates:
            cur["subtitle_style"] = str(updates["subtitle_style"] or "gold_pop")
        if "keyframes" in updates and isinstance(updates["keyframes"], list):
            cleaned_kfs = []
            for kf in updates["keyframes"]:
                if isinstance(kf, dict) and "t" in kf and "vol" in kf:
                    cleaned_kfs.append({
                        "t": max(0.0, round(float(kf["t"]), 3)),
                        "vol": max(0, min(100, int(float(kf["vol"])))),
                    })
            cleaned_kfs.sort(key=lambda x: x["t"])
            cur["keyframes"] = cleaned_kfs
        if "audio_segments" in updates and isinstance(updates["audio_segments"], list):
            cleaned_segs = []
            for idx, seg in enumerate(updates["audio_segments"]):
                if not isinstance(seg, dict) or not seg.get("source_path"):
                    continue
                st = max(0.0, round(float(seg.get("trim_start", 0.0)), 3))
                en = max(st + 0.1, round(float(seg.get("trim_end", st + 5.0)), 3))
                cleaned_segs.append({
                    "id": str(seg.get("id") or f"aseg_{idx + 1:02d}"),
                    "title": str(seg.get("title") or "Audio Segment")[:100],
                    "source_path": str(seg["source_path"]),
                    "trim_start": st,
                    "trim_end": en,
                    "insert_at": max(0.0, round(float(seg.get("insert_at", 0.0)), 3)),
                    "volume": max(0, min(150, int(float(seg.get("volume", 100))))),
                    "loop": bool(seg.get("loop", False)),
                    "fade_in": max(0.0, round(float(seg.get("fade_in", 0.15)), 3)),
                    "fade_out": max(0.0, round(float(seg.get("fade_out", 0.25)), 3)),
                    "license": str(seg.get("license") or "Authorized"),
                })
            cur["audio_segments"] = cleaned_segs

        clip["editor_settings"] = cur
        self.save_job(job)
        return cur

    def reset_clip_settings(self, job_id: str, clip_id: str) -> dict[str, Any]:
        job, clip = self._get_clip_and_job(job_id, clip_id)
        opts = job.get("options", {})
        clip["editor_settings"] = default_editor_settings(
            subtitle_enabled=bool(opts.get("animated_subtitles", True)),
            subtitle_style=str(opts.get("subtitle_style", "gold_pop")),
            clip_duration=float(clip.get("duration") or 15.0),
        )
        clip["edited_preview_file"] = None
        self.save_job(job)
        return clip["editor_settings"]

    def set_clip_music(
        self,
        job_id: str,
        clip_id: str,
        music_path: str | Path,
        filename: str,
        track_meta: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        job, clip = self._get_clip_and_job(job_id, clip_id)
        dur = probe_audio_duration(music_path)
        cur = clip["editor_settings"]
        cur["music_file"] = str(Path(music_path).resolve())
        cur["music_filename"] = filename
        cur["music_duration"] = round(dur, 3)
        cur["music_muted"] = False
        cur["music_trim_start"] = 0.0
        cur["music_trim_end"] = round(dur, 3)
        if track_meta:
            cur["music_track_id"] = track_meta.get("id")
            cur["music_artist"] = track_meta.get("artist")
            cur["music_source"] = track_meta.get("source")
            cur["music_source_url"] = track_meta.get("source_url")
            cur["music_license"] = track_meta.get("license_label") or track_meta.get("license")
            cur["music_attribution"] = track_meta.get("attribution")
        else:
            cur["music_track_id"] = None
            cur["music_artist"] = "Local Upload"
            cur["music_source"] = "User File"
            cur["music_source_url"] = None
            cur["music_license"] = "User Authorized Audio"
            cur["music_attribution"] = None
        self.save_job(job)
        return cur

    def remove_clip_music(self, job_id: str, clip_id: str) -> dict[str, Any]:
        job, clip = self._get_clip_and_job(job_id, clip_id)
        cur = clip["editor_settings"]
        cur["music_file"] = None
        cur["music_filename"] = None
        cur["music_duration"] = 0.0
        cur["music_trim_start"] = 0.0
        cur["music_trim_end"] = 0.0
        cur["music_track_id"] = None
        cur["music_artist"] = None
        cur["music_source"] = None
        cur["music_source_url"] = None
        cur["music_license"] = None
        cur["music_attribution"] = None
        cur["audio_segments"] = []
        self.save_job(job)
        return cur

    def render_clip_audio_preview(self, job_id: str, clip_id: str, settings_override: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        if settings_override:
            self.save_clip_settings(job_id, clip_id, settings_override)
        job, clip = self._get_clip_and_job(job_id, clip_id)
        ctx = self._clip_audio_context(job, clip)
        work_dir: Path = ctx["work_dir"]
        speech_iv = extract_speech_intervals(ctx["remapped_words"])
        out_wav = work_dir / "audio_preview.wav"
        return mix_clip_audio(
            ctx["audio_src"],
            out_wav,
            work_dir / "audio_mix",
            clip["editor_settings"],
            speech_iv,
            source_start_s=ctx["src_start"],
            source_duration_s=ctx["src_dur"],
        )

    def render_edited_clip(
        self,
        job_id: str,
        clip_id: str,
        resolution: str = "720p",
        is_preview: bool = False,
        settings_override: Optional[dict[str, Any]] = None,
        aspect_override: Optional[str] = None,
        fps_override: Optional[int] = None,
    ) -> dict[str, Any]:
        """Render an edited clip from clean source footage without rerunning transcription or AI ranking."""
        res_key = resolution.lower()
        if res_key not in RESOLUTION_PRESETS:
            raise ValueError(f"Unsupported resolution: {resolution}")
        if settings_override:
            self.save_clip_settings(job_id, clip_id, settings_override)

        job, clip = self._get_clip_and_job(job_id, clip_id)
        ctx = self._clip_audio_context(job, clip)
        settings = clip["editor_settings"]
        opts = job.get("options", {})
        job_dir = self.jobs_dir / job_id

        aspect = aspect_override if aspect_override in {"9:16", "16:9"} else opts.get("aspect", "9:16")
        fps_tag = f"_{int(fps_override)}fps" if fps_override in {24, 30, 60} else ""
        aspect_tag = "_16x9" if aspect == "16:9" else ""
        fname = f"{clip_id}_edited_preview.mp4" if is_preview else f"{clip_id}_edited_{res_key}{aspect_tag}{fps_tag}.mp4"
        out_file = job_dir / "clips" / fname

        render_info = render_clip(
            job["source_video_path"],
            out_file,
            ctx["work_dir"],
            clip_start=float(clip["start"]),
            clip_end=float(clip["end"]),
            words=ctx["all_words"],
            resolution=res_key,
            aspect=aspect,
            remove_silence=bool(opts.get("remove_silence", True)),
            animated_subtitles=bool(settings.get("subtitles_enabled", True)),
            subtitle_style=str(settings.get("subtitle_style", "gold_pop")),
            face_tracking=bool(opts.get("face_tracking", True)),
            smart_zoom=bool(opts.get("smart_zoom", True)),
            audio_settings=settings,
            target_fps=fps_override,
        )

        if is_preview:
            clip["edited_preview_file"] = out_file.name
        else:
            clip.setdefault("edited_exports", {})[res_key] = out_file.name
        self.save_job(job)
        return render_info

    def export_clip_resolution(
        self,
        job_id: str,
        clip_id: str,
        resolution: str,
        use_edited: bool = True,
        aspect_override: Optional[str] = None,
        fps_override: Optional[int] = None,
    ) -> Path:
        """Export individual clip at 720p, 1080p, 1440p, or 4K (preserving original backup)."""
        res_key = resolution.lower()
        if res_key not in RESOLUTION_PRESETS:
            raise ValueError(f"Unsupported resolution: {resolution}")

        job, clip = self._get_clip_and_job(job_id, clip_id)
        if use_edited:
            info = self.render_edited_clip(
                job_id,
                clip_id,
                resolution=res_key,
                is_preview=False,
                aspect_override=aspect_override,
                fps_override=fps_override,
            )
            return Path(info["output_path"])

        job_dir = self.jobs_dir / job_id
        out_file = job_dir / "clips" / f"{clip_id}_{res_key}.mp4"
        if out_file.is_file():
            return out_file

        ctx = self._clip_audio_context(job, clip)
        opts = job.get("options", {})
        render_clip(
            job["source_video_path"],
            out_file,
            ctx["work_dir"],
            clip_start=float(clip["start"]),
            clip_end=float(clip["end"]),
            words=ctx["all_words"],
            resolution=res_key,
            aspect=opts.get("aspect", "9:16"),
            remove_silence=bool(opts.get("remove_silence", True)),
            animated_subtitles=bool(opts.get("animated_subtitles", True)),
            subtitle_style=str(opts.get("subtitle_style", "gold_pop")),
            face_tracking=bool(opts.get("face_tracking", True)),
            smart_zoom=bool(opts.get("smart_zoom", True)),
        )
        clip.setdefault("exports", {})[res_key] = out_file.name
        self.save_job(job)
        return out_file
