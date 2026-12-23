"""Clipify AI Studio — Clean local web interface for automatic YouTube & video clipping."""

from __future__ import annotations

import os
import sys
import threading
import uuid
import webbrowser
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request, send_file
from werkzeug.utils import secure_filename

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clipify.platform.ffmpeg_env import bootstrap_ffmpeg_env, get_ffmpeg_bin, nvenc_available
from clipify.platform.ollama_adapter import get_ollama_adapter
from clipify.pipeline.audio_mix import ALLOWED_AUDIO_EXTENSIONS, extract_trimmed_audio_preview, probe_audio_duration
from clipify.pipeline.engine import ClipifyEngine
from clipify.pipeline.music_library import MusicLibraryManager
from clipify.pipeline.music_recommender import recommend_music_for_clip
from clipify.pipeline.renderer import RESOLUTION_PRESETS
from clipify.pipeline.story_engine import StoryEngine
from clipify.pipeline.subtitles import SUBTITLE_STYLES
from server_config import configured_port

bootstrap_ffmpeg_env()

app = Flask(__name__, template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"))
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024 * 1024  # 4 GB local upload cap

ENGINE = ClipifyEngine(ROOT)
MUSIC_LIB = MusicLibraryManager(ROOT)
STORY_ENGINE = StoryEngine(ROOT, MUSIC_LIB)
_ACTIVE_STORIES: dict[str, dict[str, Any]] = {}
_STORIES_LOCK = threading.Lock()
UPLOADS_DIR = ROOT / "studio_jobs" / "_uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

_ACTIVE_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


@app.get("/")
def index():
    return render_template("studio.html")


@app.get("/api/system")
def api_system():
    cuda_ok = False
    gpu_name = "CPU"
    try:
        import torch
        cuda_ok = bool(torch.cuda.is_available())
        if cuda_ok:
            gpu_name = torch.cuda.get_device_name(0)
    except Exception:
        pass

    ollama_info = get_ollama_adapter().get_service_status()
    return jsonify({
        "ffmpeg": get_ffmpeg_bin(),
        "nvenc": nvenc_available(),
        "cuda": cuda_ok,
        "gpu_name": gpu_name,
        "ollama": ollama_info,
        "resolutions": list(RESOLUTION_PRESETS.keys()),
        "subtitle_styles": [
            {"id": k, "label": v["label"]} for k, v in SUBTITLE_STYLES.items()
        ],
    })


@app.post("/api/upload")
def api_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "No file uploaded"}), 400
    safe_name = f"{uuid.uuid4().hex[:8]}_{secure_filename(f.filename)}"
    dest = UPLOADS_DIR / safe_name
    f.save(dest)
    return jsonify({"path": str(dest), "filename": f.filename})


@app.post("/api/jobs")
def api_create_job():
    payload = request.get_json(silent=True) or {}
    source = str(payload.get("source") or "").strip()
    if not source:
        return jsonify({"error": "Please provide an authorized YouTube URL or local video path."}), 400

    job_id = f"job_{uuid.uuid4().hex[:10]}"
    num_clips = max(1, min(10, int(payload.get("num_clips", 5))))
    min_dur = max(8.0, min(90.0, float(payload.get("min_duration", 20))))
    max_dur = max(min_dur + 5.0, min(180.0, float(payload.get("max_duration", 60))))
    resolution = str(payload.get("resolution", "1080p")).lower()
    if resolution not in RESOLUTION_PRESETS:
        resolution = "1080p"
    aspect = "16:9" if str(payload.get("aspect", "9:16")) == "16:9" else "9:16"
    remove_silence = bool(payload.get("remove_silence", True))
    animated_subtitles = bool(payload.get("animated_subtitles", True))
    subtitle_style = str(payload.get("subtitle_style", "gold_pop"))
    face_tracking = bool(payload.get("face_tracking", True))
    smart_zoom = bool(payload.get("smart_zoom", True))
    whisper_model = str(payload.get("whisper_model", "small")).strip() or "small"
    ollama_model = str(payload.get("ollama_model", "")).strip() or None

    with _JOBS_LOCK:
        _ACTIVE_JOBS[job_id] = {
            "id": job_id,
            "status": "running",
            "stage": "Queued",
            "progress": 1,
            "source": source,
            "clips": [],
            "error": None,
        }

    def _worker() -> None:
        def _on_progress(state: dict[str, Any]) -> None:
            with _JOBS_LOCK:
                _ACTIVE_JOBS[job_id] = state

        result = ENGINE.run_job(
            source,
            num_clips=num_clips,
            min_duration=min_dur,
            max_duration=max_dur,
            resolution=resolution,
            aspect=aspect,
            remove_silence=remove_silence,
            animated_subtitles=animated_subtitles,
            subtitle_style=subtitle_style,
            face_tracking=face_tracking,
            smart_zoom=smart_zoom,
            whisper_model=whisper_model,
            ollama_model=ollama_model,
            job_id=job_id,
            progress_cb=_on_progress,
        )
        with _JOBS_LOCK:
            _ACTIVE_JOBS[job_id] = result

    threading.Thread(target=_worker, daemon=True).start()
    return jsonify({"job_id": job_id}), 202


@app.get("/api/jobs")
def api_list_jobs():
    saved = ENGINE.list_jobs()
    with _JOBS_LOCK:
        active_ids = set(_ACTIVE_JOBS.keys())
        merged = list(_ACTIVE_JOBS.values()) + [j for j in saved if j["id"] not in active_ids]
    merged.sort(key=lambda j: j.get("created_at", 0), reverse=True)
    return jsonify({"jobs": merged[:20]})


@app.get("/api/jobs/<job_id>")
def api_get_job(job_id: str):
    with _JOBS_LOCK:
        if job_id in _ACTIVE_JOBS:
            return jsonify(_ACTIVE_JOBS[job_id])
    job = ENGINE.load_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


@app.get("/api/jobs/<job_id>/clips/<clip_id>/preview")
def api_preview_clip(job_id: str, clip_id: str):
    job = ENGINE.load_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    clip = next((c for c in job.get("clips", []) if c["clip_id"] == clip_id), None)
    if not clip:
        return jsonify({"error": "Clip not found"}), 404
    source_mode = (request.args.get("source") or "auto").lower()
    if source_mode == "original":
        fname = clip.get("original_preview_file") or clip["preview_file"]
    elif source_mode == "edited" and clip.get("edited_preview_file"):
        fname = clip["edited_preview_file"]
    else:
        fname = clip.get("edited_preview_file") or clip["preview_file"]
    file_path = ENGINE.jobs_dir / job_id / "clips" / fname
    if not file_path.is_file():
        return jsonify({"error": "Clip file missing"}), 404
    return send_file(file_path, mimetype="video/mp4", conditional=True)


@app.get("/api/jobs/<job_id>/clips/<clip_id>/editor")
def api_get_clip_editor(job_id: str, clip_id: str):
    try:
        data = ENGINE.get_clip_editor_data(job_id, clip_id)
        return jsonify(data)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 404


@app.post("/api/jobs/<job_id>/clips/<clip_id>/settings")
def api_save_clip_settings(job_id: str, clip_id: str):
    payload = request.get_json(silent=True) or {}
    try:
        saved = ENGINE.save_clip_settings(job_id, clip_id, payload)
        return jsonify({"settings": saved})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/jobs/<job_id>/clips/<clip_id>/reset")
def api_reset_clip_settings(job_id: str, clip_id: str):
    try:
        saved = ENGINE.reset_clip_settings(job_id, clip_id)
        return jsonify({"settings": saved})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


def _safe_audio_filename(prefix: str, original_name: str, ext: str) -> str:
    """Build a safe ASCII filename while always preserving the valid audio extension (handles Unicode filenames)."""
    stem = secure_filename(Path(original_name).stem) or "audio"
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    return f"{prefix}_{uuid.uuid4().hex[:8]}_{stem[:48]}{clean_ext.lower()}"


@app.post("/api/jobs/<job_id>/clips/<clip_id>/music")
def api_upload_clip_music(job_id: str, clip_id: str):
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "No audio file uploaded"}), 400
    ext = Path(f.filename).suffix.lower()
    if ext not in ALLOWED_AUDIO_EXTENSIONS:
        return jsonify({"error": f"Unsupported audio format '{ext}'. Allowed: MP3, WAV, AAC, M4A, FLAC, OGG, OPUS, WEBM."}), 400
    music_dir = ENGINE.jobs_dir / job_id / "music"
    music_dir.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_audio_filename(clip_id, f.filename, ext)
    dest = music_dir / safe_name
    f.save(dest)
    try:
        ENGINE.set_clip_music(job_id, clip_id, dest, f.filename)
        dur = round(probe_audio_duration(dest), 2)
        job, clip = ENGINE._get_clip_and_job(job_id, clip_id)
        segs = list(clip["editor_settings"].get("audio_segments") or [])
        segs.append({
            "id": f"aseg_{uuid.uuid4().hex[:6]}",
            "title": Path(f.filename).stem[:100],
            "source_path": str(dest.resolve()),
            "trim_start": 0.0,
            "trim_end": round(min(dur, max(float(clip.get("duration") or 15.0), 10.0)), 2),
            "insert_at": 0.0,
            "volume": 100,
            "loop": dur < float(clip.get("duration") or 15.0),
            "fade_in": 0.25,
            "fade_out": 0.5,
            "license": "Local / Authorized",
        })
        ENGINE.save_clip_settings(job_id, clip_id, {"audio_segments": segs, "music_muted": False})
        editor_data = ENGINE.get_clip_editor_data(job_id, clip_id)
        full_wave = MUSIC_LIB.get_full_waveform(dest, bins=240)
        editor_data["trimmer"] = {
            "local_path": str(dest.resolve()),
            "title": Path(f.filename).stem,
            "duration": dur,
            "waveform": full_wave,
            "license": "Local / Authorized",
        }
        return jsonify(editor_data)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/jobs/<job_id>/clips/<clip_id>/music")
def api_delete_clip_music(job_id: str, clip_id: str):
    try:
        saved = ENGINE.remove_clip_music(job_id, clip_id)
        return jsonify({"settings": saved})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/music/search")
def api_music_search():
    q = (request.args.get("q") or "").strip()
    cat = (request.args.get("category") or "All Music").strip()
    editable_only = (request.args.get("editable_only") or "0").strip() in {"1", "true", "yes"}
    try:
        res = MUSIC_LIB.search_all_providers(query=q, category=cat, editable_only=editable_only)
        return jsonify(res)
    except Exception as exc:
        return jsonify({"error": f"Music search failed: {exc}"}), 502


@app.post("/api/music/import-url")
def api_music_import_url():
    """Import authorized direct HTTPS audio URL or authorized YouTube URL into music_cache/ and optionally attach to clip."""
    payload = request.get_json(silent=True) or {}
    url = str(payload.get("url") or "").strip()
    title = str(payload.get("title") or "").strip()
    attribution = str(payload.get("attribution") or "").strip()
    job_id = str(payload.get("job_id") or "").strip() or None
    clip_id = str(payload.get("clip_id") or "").strip() or None
    if not url:
        return jsonify({"error": "Provide an authorized YouTube URL or HTTPS audio URL."}), 400
    try:
        rec = MUSIC_LIB.import_authorized_url(url, title=title, attribution=attribution)
        editor_data = None
        if job_id and clip_id:
            ENGINE.set_clip_music(job_id, clip_id, rec["local_path"], rec["title"], track_meta=rec)
            _, clip = ENGINE._get_clip_and_job(job_id, clip_id)
            segs = list(clip["editor_settings"].get("audio_segments") or [])
            dur = float(rec.get("duration") or 10.0)
            segs.append({
                "id": f"aseg_{uuid.uuid4().hex[:6]}",
                "title": str(rec.get("title") or "Audio Track")[:100],
                "source_path": rec["local_path"],
                "trim_start": 0.0,
                "trim_end": round(min(dur, max(float(clip.get("duration") or 15.0), 10.0)), 2),
                "insert_at": 0.0,
                "volume": 100,
                "loop": dur < float(clip.get("duration") or 15.0),
                "fade_in": 0.25,
                "fade_out": 0.5,
                "license": rec.get("license_label") or "Authorized",
            })
            ENGINE.save_clip_settings(job_id, clip_id, {"audio_segments": segs, "music_muted": False})
            editor_data = ENGINE.get_clip_editor_data(job_id, clip_id)
        return jsonify({
            "track": rec,
            "editor": editor_data,
            "trimmer": {
                "local_path": rec["local_path"],
                "title": rec["title"],
                "duration": rec["duration"],
                "waveform": rec.get("waveform") or [],
                "license": rec.get("license_label") or "Authorized",
            },
            "library": MUSIC_LIB.get_library_state(),
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/music/import-for-track")
def api_music_import_for_track():
    """Import authorized local audio file or HTTPS URL directly beside a search result, matching its song metadata."""
    import json as _json

    try:
        job_id = None
        clip_id = None
        if request.content_type and "multipart/form-data" in request.content_type:
            f = request.files.get("file")
            if not f or not f.filename:
                return jsonify({"error": "Choose an audio file (MP3, WAV, AAC, M4A, FLAC, OGG, OPUS, WEBM)."}), 400
            ext = Path(f.filename).suffix.lower()
            if ext not in ALLOWED_AUDIO_EXTENSIONS:
                return jsonify({"error": f"Unsupported format '{ext}'. Allowed: MP3, WAV, AAC, M4A, FLAC, OGG, OPUS, WEBM."}), 400
            raw_meta = request.form.get("track_meta") or "{}"
            track_meta = _json.loads(raw_meta) if raw_meta else {}
            job_id = (request.form.get("job_id") or "").strip() or None
            clip_id = (request.form.get("clip_id") or "").strip() or None
            dest = MUSIC_LIB.cache_dir / _safe_audio_filename("imp", f.filename, ext)
            f.save(dest)
            rec = MUSIC_LIB.register_imported_audio_for_track(dest, track_meta)
        else:
            payload = request.get_json(silent=True) or {}
            url = str(payload.get("url") or "").strip()
            track_meta = payload.get("track_meta") or {}
            job_id = str(payload.get("job_id") or "").strip() or None
            clip_id = str(payload.get("clip_id") or "").strip() or None
            if not url:
                return jsonify({"error": "Provide an authorized HTTPS audio URL."}), 400
            imported = MUSIC_LIB.import_authorized_url(
                url,
                title=str(track_meta.get("title") or ""),
                attribution=str(track_meta.get("attribution") or ""),
            )
            rec = MUSIC_LIB.register_imported_audio_for_track(imported["local_path"], track_meta)

        editor_data = None
        if job_id and clip_id:
            ENGINE.set_clip_music(job_id, clip_id, rec["local_path"], rec["title"], track_meta=rec)
            _, clip = ENGINE._get_clip_and_job(job_id, clip_id)
            segs = list(clip["editor_settings"].get("audio_segments") or [])
            dur = float(rec.get("duration") or 10.0)
            segs.append({
                "id": f"aseg_{uuid.uuid4().hex[:6]}",
                "title": str(rec.get("title") or "Imported Audio")[:100],
                "source_path": rec["local_path"],
                "trim_start": 0.0,
                "trim_end": round(min(dur, max(float(clip.get("duration") or 15.0), 10.0)), 2),
                "insert_at": 0.0,
                "volume": 100,
                "loop": dur < float(clip.get("duration") or 15.0),
                "fade_in": 0.25,
                "fade_out": 0.5,
                "license": rec.get("license_label") or "Full Audio · Imported",
            })
            ENGINE.save_clip_settings(job_id, clip_id, {"audio_segments": segs, "music_muted": False})
            editor_data = ENGINE.get_clip_editor_data(job_id, clip_id)

        return jsonify({
            "track": rec,
            "editor": editor_data,
            "trimmer": {
                "local_path": rec["local_path"],
                "title": rec["title"],
                "duration": rec["duration"],
                "waveform": rec.get("waveform") or [],
                "license": rec.get("license_label") or "Full Audio · Imported",
            },
            "library": MUSIC_LIB.get_library_state(),
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/music/load-trimmer")
def api_music_load_trimmer():
    """Load an authorized Openverse track or local cached file into the precision trimmer with full 240-bin waveform."""
    payload = request.get_json(silent=True) or {}
    local_path = payload.get("local_path")
    try:
        if local_path and Path(local_path).is_file():
            p = Path(local_path)
            dur = probe_audio_duration(p)
            wave = MUSIC_LIB.get_full_waveform(p, bins=240)
            return jsonify({
                "local_path": str(p.resolve()),
                "title": str(payload.get("title") or p.stem),
                "duration": round(dur, 3),
                "waveform": wave,
                "license": str(payload.get("license_label") or "Authorized Audio"),
            })
        rec = MUSIC_LIB.download_or_get_cached(payload)
        wave = MUSIC_LIB.get_full_waveform(rec["local_path"], bins=240)
        return jsonify({
            "local_path": rec["local_path"],
            "title": rec["title"],
            "duration": rec["duration"],
            "waveform": wave,
            "license": rec.get("license_label") or rec.get("license"),
            "track": rec,
            "library": MUSIC_LIB.get_library_state(),
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/audio/trim-preview")
def api_audio_trim_preview():
    """Extract an exact [trim_start, trim_end] slice (e.g. 00:35 to 00:45 = 10.0s) for instant playback."""
    payload = request.get_json(silent=True) or {}
    src = str(payload.get("source_path") or "").strip()
    if not src or not Path(src).is_file():
        return jsonify({"error": "Source audio file not found."}), 404
    try:
        trim_s = max(0.0, float(payload.get("trim_start", 0.0)))
        trim_e = max(trim_s + 0.1, float(payload.get("trim_end", trim_s + 5.0)))
        fname = f"trim_{uuid.uuid4().hex[:8]}.wav"
        out_wav = MUSIC_LIB.cache_dir / fname
        info = extract_trimmed_audio_preview(src, out_wav, trim_s, trim_e)
        return jsonify({
            **info,
            "audio_url": f"/api/audio/trim-preview-file/{fname}",
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/audio/trim-preview-file/<path:filename>")
def api_audio_trim_preview_file(filename: str):
    safe = Path(filename).name
    target = MUSIC_LIB.cache_dir / safe
    if not target.is_file():
        return jsonify({"error": "Trim preview not found"}), 404
    return send_file(target, mimetype="audio/wav", conditional=True)


@app.get("/api/music/library")
def api_music_library():
    return jsonify(MUSIC_LIB.get_library_state())


@app.post("/api/music/favorite")
def api_music_favorite():
    track = request.get_json(silent=True) or {}
    try:
        is_fav = MUSIC_LIB.toggle_favorite(track)
        return jsonify({"favorite": is_fav, "library": MUSIC_LIB.get_library_state()})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/music/cache/clear")
def api_music_clear_cache():
    info = MUSIC_LIB.clear_cache()
    return jsonify({**info, "library": MUSIC_LIB.get_library_state()})


@app.post("/api/jobs/<job_id>/clips/<clip_id>/music/add-online")
def api_add_online_music_to_clip(job_id: str, clip_id: str):
    track = request.get_json(silent=True) or {}
    try:
        local_path = track.get("local_path")
        if local_path and Path(local_path).is_file():
            cached_record = {
                **track,
                "local_path": str(Path(local_path).resolve()),
                "duration": round(probe_audio_duration(local_path), 2),
                "reused_cache": True,
                "editable": True,
            }
        else:
            cached_record = MUSIC_LIB.download_or_get_cached(track)

        ENGINE.set_clip_music(
            job_id,
            clip_id,
            cached_record["local_path"],
            cached_record.get("title") or Path(cached_record["local_path"]).stem,
            track_meta=cached_record,
        )
        # Directly insert full authorized track onto the editable timeline (audio_segments)
        job, clip = ENGINE._get_clip_and_job(job_id, clip_id)
        segs = list(clip["editor_settings"].get("audio_segments") or [])
        dur = float(cached_record.get("duration") or 10.0)
        segs.append({
            "id": f"aseg_{uuid.uuid4().hex[:6]}",
            "title": str(cached_record.get("title") or "Audio Track")[:100],
            "source_path": cached_record["local_path"],
            "trim_start": 0.0,
            "trim_end": round(min(dur, max(float(clip.get("duration") or 15.0), 10.0)), 2),
            "insert_at": 0.0,
            "volume": 100,
            "loop": dur < float(clip.get("duration") or 15.0),
            "fade_in": 0.25,
            "fade_out": 0.5,
            "license": cached_record.get("license_label") or "Authorized",
        })
        ENGINE.save_clip_settings(job_id, clip_id, {"audio_segments": segs, "music_muted": False})
        editor_data = ENGINE.get_clip_editor_data(job_id, clip_id)
        full_wave = MUSIC_LIB.get_full_waveform(cached_record["local_path"], bins=240)
        return jsonify({
            "editor": editor_data,
            "track": cached_record,
            "trimmer": {
                "local_path": cached_record["local_path"],
                "title": cached_record.get("title") or "Audio Track",
                "duration": dur,
                "waveform": full_wave,
                "license": cached_record.get("license_label") or "Authorized",
            },
            "library": MUSIC_LIB.get_library_state(),
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/jobs/<job_id>/clips/<clip_id>/music/recommend")
def api_recommend_music_for_clip(job_id: str, clip_id: str):
    payload = request.get_json(silent=True) or {}
    auto_select = bool(payload.get("auto_select", False))
    try:
        job, clip = ENGINE._get_clip_and_job(job_id, clip_id)
        rec = recommend_music_for_clip(
            MUSIC_LIB,
            title=str(clip.get("title") or ""),
            transcript=str(clip.get("transcript") or ""),
            hook=str(clip.get("hook") or ""),
            clip_duration=float(clip.get("duration") or 15.0),
            limit=5,
        )
        auto_attached = None
        editor_data = None
        if auto_select and rec.get("tracks"):
            for cand in rec["tracks"]:
                try:
                    cached_record = MUSIC_LIB.download_or_get_cached(cand)
                    ENGINE.set_clip_music(
                        job_id,
                        clip_id,
                        cached_record["local_path"],
                        cached_record["title"],
                        track_meta=cached_record,
                    )
                    auto_attached = cached_record
                    editor_data = ENGINE.get_clip_editor_data(job_id, clip_id)
                    break
                except Exception:
                    continue
        return jsonify({
            **rec,
            "auto_attached": auto_attached,
            "editor": editor_data,
            "library": MUSIC_LIB.get_library_state(),
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/jobs/<job_id>/clips/<clip_id>/audio-preview")
def api_clip_audio_preview(job_id: str, clip_id: str):
    payload = request.get_json(silent=True) or None
    try:
        info = ENGINE.render_clip_audio_preview(job_id, clip_id, settings_override=payload)
        return jsonify({
            "audio_url": f"/api/jobs/{job_id}/clips/{clip_id}/audio-preview-file?t={uuid.uuid4().hex[:6]}",
            **info,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/jobs/<job_id>/clips/<clip_id>/audio-preview-file")
def api_clip_audio_preview_file(job_id: str, clip_id: str):
    target = ENGINE.jobs_dir / job_id / "work" / clip_id / "audio_preview.wav"
    if not target.is_file():
        return jsonify({"error": "Audio preview not generated yet"}), 404
    return send_file(target, mimetype="audio/wav", conditional=True)


@app.post("/api/jobs/<job_id>/clips/<clip_id>/render-preview")
def api_clip_render_preview(job_id: str, clip_id: str):
    payload = request.get_json(silent=True) or None
    try:
        info = ENGINE.render_edited_clip(job_id, clip_id, resolution="720p", is_preview=True, settings_override=payload)
        return jsonify({
            "preview_url": f"/api/jobs/{job_id}/clips/{clip_id}/preview?source=edited&t={uuid.uuid4().hex[:6]}",
            **info,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/jobs/<job_id>/clips/<clip_id>/thumbnail")
def api_clip_thumbnail(job_id: str, clip_id: str):
    """Extract and cache a real JPEG thumbnail frame from the generated clip."""
    import subprocess
    job = ENGINE.load_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    clip = next((c for c in job.get("clips", []) if c["clip_id"] == clip_id), None)
    if not clip:
        return jsonify({"error": "Clip not found"}), 404
    thumb_path = ENGINE.jobs_dir / job_id / "work" / clip_id / "thumb.jpg"
    if not thumb_path.is_file():
        fname = clip.get("original_preview_file") or clip["preview_file"]
        video_path = ENGINE.jobs_dir / job_id / "clips" / fname
        if not video_path.is_file():
            return jsonify({"error": "Clip video missing"}), 404
        thumb_path.parent.mkdir(parents=True, exist_ok=True)
        seek_t = min(1.5, max(0.1, float(clip.get("duration") or 2.0) * 0.15))
        cmd = [
            get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{seek_t:.2f}", "-i", str(video_path),
            "-vframes", "1", "-vf", "scale=540:-2", "-q:v", "3",
            str(thumb_path),
        ]
        subprocess.run(cmd, check=False, timeout=20)
    if not thumb_path.is_file():
        return jsonify({"error": "Could not generate thumbnail"}), 500
    return send_file(thumb_path, mimetype="image/jpeg", conditional=True)


@app.post("/api/jobs/<job_id>/clips/<clip_id>/export")
def api_export_clip(job_id: str, clip_id: str):
    payload = request.get_json(silent=True) or {}
    resolution = str(payload.get("resolution", "1080p")).lower()
    use_edited = bool(payload.get("use_edited", True))
    aspect_override = payload.get("aspect") if payload.get("aspect") in {"9:16", "16:9"} else None
    raw_fps = payload.get("fps")
    fps_override = int(raw_fps) if str(raw_fps or "").isdigit() and int(raw_fps) in {24, 30, 60} else None
    settings_override = payload.get("settings") if isinstance(payload.get("settings"), dict) else None
    try:
        if settings_override:
            ENGINE.save_clip_settings(job_id, clip_id, settings_override)
        out_path = ENGINE.export_clip_resolution(
            job_id,
            clip_id,
            resolution,
            use_edited=use_edited,
            aspect_override=aspect_override,
            fps_override=fps_override,
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({
        "resolution": resolution,
        "aspect": aspect_override or "9:16",
        "fps": fps_override or "source",
        "filename": out_path.name,
        "download_url": f"/api/jobs/{job_id}/download/{out_path.name}",
        "size_bytes": out_path.stat().st_size,
    })


@app.get("/api/jobs/<job_id>/download/<path:filename>")
def api_download_clip(job_id: str, filename: str):
    safe = Path(filename).name
    target = ENGINE.jobs_dir / job_id / "clips" / safe
    if not target.is_file():
        return jsonify({"error": "Export file not found"}), 404
    return send_file(target, mimetype="video/mp4", as_attachment=True, download_name=safe)


# ==================== AI DIRECTOR BOARD (CHAT BOARD) ROUTES ====================
@app.post("/api/story/plan")
def api_story_plan():
    payload = request.get_json(silent=True) or {}
    sources = payload.get("sources") or []
    if isinstance(sources, str):
        sources = [s.strip() for s in sources.splitlines() if s.strip()]
    if not sources:
        return jsonify({"error": "Select at least one video clip (upload or YouTube URL)."}), 400

    story_id = f"story_{uuid.uuid4().hex[:10]}"
    prompt = str(payload.get("prompt", "")).strip()
    subject = str(payload.get("subject", "")).strip()
    reference_source = str(payload.get("reference_source") or "").strip() or None
    subtitles_enabled = bool(payload.get("subtitles_enabled", True))
    intro_dur = float(payload.get("intro_duration", 8.0))
    montage_dur = float(payload.get("montage_duration", 30.0))

    with _STORIES_LOCK:
        _ACTIVE_STORIES[story_id] = {
            "id": story_id,
            "status": "planning",
            "stage": "Queued AI Director Board",
            "progress": 2,
            "segments": [],
        }

    def _worker() -> None:
        def _cb(st: dict[str, Any]) -> None:
            with _STORIES_LOCK:
                _ACTIVE_STORIES[story_id] = st

        result = STORY_ENGINE.plan_story(
            sources,
            mode="director",
            prompt=prompt,
            subject=subject,
            intro_duration=intro_dur,
            montage_duration=montage_dur,
            reference_source=reference_source,
            subtitles_enabled=subtitles_enabled,
            whisper_model="small",
            story_id=story_id,
            progress_cb=_cb,
        )
        with _STORIES_LOCK:
            _ACTIVE_STORIES[story_id] = result

    threading.Thread(target=_worker, daemon=True).start()
    return jsonify({"story_id": story_id}), 202


@app.get("/api/story")
def api_story_list():
    return jsonify({"stories": STORY_ENGINE.list_stories()})


@app.get("/api/story/<story_id>")
def api_story_get(story_id: str):
    with _STORIES_LOCK:
        if story_id in _ACTIVE_STORIES:
            return jsonify(_ACTIVE_STORIES[story_id])
    data = STORY_ENGINE.load_story(story_id)
    if not data:
        return jsonify({"error": "Story project not found"}), 404
    return jsonify(data)


@app.post("/api/story/<story_id>/update")
def api_story_update(story_id: str):
    payload = request.get_json(silent=True) or {}
    try:
        updated = STORY_ENGINE.update_story(story_id, payload)
        with _STORIES_LOCK:
            _ACTIVE_STORIES[story_id] = updated
        return jsonify(updated)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/story/<story_id>/music/select")
def api_story_select_music(story_id: str):
    payload = request.get_json(silent=True) or {}
    try:
        if payload.get("url"):
            cached = MUSIC_LIB.import_authorized_url(str(payload["url"]), title=str(payload.get("title") or ""))
        elif payload.get("local_path") and Path(str(payload["local_path"])).is_file():
            cached = {**payload, "local_path": str(Path(str(payload["local_path"])).resolve()), "editable": True}
        else:
            cached = MUSIC_LIB.download_or_get_cached(payload)
        updated = STORY_ENGINE.update_story(story_id, {"music": {"track": cached}})
        with _STORIES_LOCK:
            _ACTIVE_STORIES[story_id] = updated
        return jsonify({"story": updated, "track": cached})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/story/<story_id>/render")
def api_story_render(story_id: str):
    payload = request.get_json(silent=True) or {}
    res_key = str(payload.get("resolution", "1080p")).lower()
    aspect = str(payload.get("aspect", "9:16"))
    fps = int(payload.get("fps", 30)) if str(payload.get("fps", "30")).isdigit() else 30
    try:
        if payload.get("segments") or payload.get("music"):
            STORY_ENGINE.update_story(story_id, payload)
        rec = STORY_ENGINE.render_story(story_id, resolution=res_key, aspect=aspect, fps=fps)
        story = STORY_ENGINE.load_story(story_id)
        with _STORIES_LOCK:
            if story:
                _ACTIVE_STORIES[story_id] = story
        return jsonify({
            **rec,
            "preview_url": f"/api/story/{story_id}/preview?t={uuid.uuid4().hex[:6]}",
            "download_url": f"/api/story/{story_id}/download/{rec['filename']}",
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/story/<story_id>/preview")
def api_story_preview(story_id: str):
    story = STORY_ENGINE.load_story(story_id)
    if not story or not story.get("latest_export"):
        return jsonify({"error": "Rendered story not found"}), 404
    p = Path(story["latest_export"]["path"])
    if not p.is_file():
        return jsonify({"error": "Rendered file missing"}), 404
    return send_file(p, mimetype="video/mp4", conditional=True)


@app.get("/api/story/<story_id>/download/<path:filename>")
def api_story_download(story_id: str, filename: str):
    safe = Path(filename).name
    p = STORY_ENGINE.stories_dir / story_id / "exports" / safe
    if not p.is_file():
        return jsonify({"error": "Story export file not found"}), 404
    return send_file(p, mimetype="video/mp4", as_attachment=True, download_name=safe)


def main() -> None:
    host = "127.0.0.1"
    port = configured_port()
    url = f"http://{host}:{port}/"
    print(f"[Clipify AI Studio] Starting on {url}")
    print(f"[Clipify AI Studio] FFmpeg: {get_ffmpeg_bin()} | NVENC: {nvenc_available()}")
    if os.environ.get("CLIPPEDAI_NO_BROWSER", "").strip().lower() not in {"1", "true", "yes"}:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host=host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
