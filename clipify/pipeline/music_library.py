"""Live Movie Soundtrack & BGM Search Engine (iTunes, MusicBrainz, Deezer, Openverse) + Authorized Cache."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import requests

from clipify.pipeline.audio_mix import (
    ALLOWED_AUDIO_EXTENSIONS,
    compute_waveform_peaks,
    decode_audio_to_stereo_f32,
    probe_audio_duration,
)

OPENVERSE_API = "https://api.openverse.org/v1/audio/"
ITUNES_API = "https://itunes.apple.com/search"
MUSICBRAINZ_API = "https://musicbrainz.org/ws/2/recording/"
DEEZER_API = "https://api.deezer.com/search"
USER_AGENT = "ClipifyAI-Studio/2.0 (Local Open-Source Video Clipper; https://github.com/clipify-local)"

PERMITTED_OPEN_LICENSES = {"cc0", "pdm", "by"}
LICENSE_PRIORITY = {"cc0": 0, "pdm": 1, "by": 2}
MAX_DOWNLOAD_BYTES = 35 * 1024 * 1024  # 35 MB cap

MUSIC_CATEGORIES: dict[str, str] = {
    "All Music": "",
    "Movie Songs": "soundtrack",
    "BGM": "BGM theme score",
    "Original Soundtracks": "Original Motion Picture Soundtrack",
    "Elevation": "uplifting epic",
    "Hero Entry Themes": "hero entry theme mass BGM",
    "Instrumental": "instrumental",
    "Emotional": "emotional piano",
}

# Alternate spelling / transliteration normalizer for popular Indian & global films
_TRANSLIT_ALIASES: dict[str, list[str]] = {
    "salaar": ["Salaar", "Salaar Part 1 Ceasefire", "Salaar Ravi Basrur"],
    "leo": ["Leo Anirudh", "Leo Original Motion Picture Soundtrack", "Leo Bloody Sweet"],
    "pushpa 2": ["Pushpa 2 The Rule", "Pushpa 2 Devi Sri Prasad", "Pushpa 2"],
    "pushpa2": ["Pushpa 2 The Rule", "Pushpa 2 Devi Sri Prasad"],
    "devara": ["Devara Part 1", "Devara Anirudh", "Devara"],
    "kalki": ["Kalki 2898 AD", "Kalki Santhosh Narayanan"],
    "kgf": ["KGF Chapter 2", "KGF Ravi Basrur"],
    "rrr": ["RRR M.M. Keeravaani", "RRR Original Motion Picture Soundtrack"],
    "baahubali": ["Baahubali", "Bahubali M.M. Keeravaani"],
    "bahubali": ["Baahubali", "Bahubali M.M. Keeravaani"],
    "vikram": ["Vikram Anirudh", "Vikram Original Motion Picture Soundtrack"],
    "jailer": ["Jailer Anirudh", "Jailer Original Soundtrack"],
    "jawan": ["Jawan Anirudh", "Jawan Original Motion Picture Soundtrack"],
    "animal": ["Animal Hindi Soundtrack", "Animal Harshavardhan Rameshwar"],
}

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_\-]")
_SEARCH_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_SEARCH_CACHE_TTL = 300.0  # 5 minutes


def _sanitize_id(raw: str) -> str:
    return _SAFE_ID_RE.sub("_", str(raw or "track"))[:64]


def _license_label(lic: str, version: str = "") -> str:
    code = (lic or "").lower()
    if code == "cc0":
        return "CC0"
    if code == "pdm":
        return "Public Domain"
    if code == "by":
        return f"CC BY {version or '4.0'}".strip()
    if code == "user_authorized":
        return "Authorized"
    return "Catalog Preview"


def _validate_remote_audio_url(url: str) -> None:
    parsed = urlparse((url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Only HTTPS audio URLs are permitted.")
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        raise ValueError("Local/private hosts are not permitted.")
    try:
        ip_str = socket.gethostbyname(host)
        ip_obj = ipaddress.ip_address(ip_str)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            raise ValueError("Private or reserved IP addresses are not permitted.")
    except OSError:
        raise ValueError(f"Could not resolve remote host: {host}")


def _expand_queries(raw_q: str, category: str) -> list[str]:
    q = (raw_q or "").strip()
    low = re.sub(r"\s+", " ", q.lower())
    queries: list[str] = []
    if q:
        queries.append(q)
    for key, alts in _TRANSLIT_ALIASES.items():
        if key == low or (len(key) >= 4 and key in low):
            for a in alts:
                if a.lower() not in {x.lower() for x in queries}:
                    queries.append(a)
    cat_hint = MUSIC_CATEGORIES.get(category, "")
    if cat_hint and not q:
        queries.append(cat_hint)
    elif cat_hint and q and category in {"BGM", "Original Soundtracks", "Hero Entry Themes"}:
        queries.append(f"{q} {cat_hint.split()[0]}")
    return queries[:3] if queries else ["cinematic instrumental"]


def _search_itunes(queries: list[str], limit: int = 18) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for term in queries[:2]:
        for country in ("IN", "US"):
            try:
                r = requests.get(
                    ITUNES_API,
                    params={"term": term, "media": "music", "entity": "song", "country": country, "limit": limit},
                    headers={"User-Agent": USER_AGENT},
                    timeout=8,
                )
                if r.status_code != 200:
                    continue
                for it in r.json().get("results", []):
                    tid = f"itunes_{it.get('trackId')}"
                    if tid in seen_ids or not it.get("trackName"):
                        continue
                    seen_ids.add(tid)
                    dur_s = round(float(it.get("trackTimeMillis") or 0) / 1000.0, 2)
                    art = str(it.get("artworkUrl100") or it.get("artworkUrl60") or "").replace("100x100bb", "200x200bb")
                    movie_album = str(it.get("collectionName") or "").strip()
                    artist = str(it.get("artistName") or "Unknown Artist").strip()
                    results.append({
                        "id": tid,
                        "title": str(it.get("trackName")).strip()[:120],
                        "movie": movie_album[:110],
                        "composer": artist[:90],
                        "artist": artist[:90],
                        "duration": dur_s,
                        "artwork": art,
                        "source": "Apple iTunes Catalog",
                        "provider": "iTunes",
                        "source_url": str(it.get("trackViewUrl") or it.get("collectionViewUrl") or ""),
                        "preview_url": str(it.get("previewUrl") or ""),
                        "download_url": "",
                        "filetype": "m4a",
                        "license": "commercial_catalog",
                        "license_status": "catalog_preview",
                        "license_label": "30s Preview",
                        "availability_label": "30s Preview",
                        "editable": False,
                        "attribution": f'"{it.get("trackName")}" from {movie_album} by {artist} (Catalog Reference)',
                    })
                if results:
                    break
            except Exception:
                continue
        if len(results) >= limit:
            break
    return results


def _search_musicbrainz(queries: list[str], limit: int = 10) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for term in queries[:1]:
        try:
            r = requests.get(
                MUSICBRAINZ_API,
                params={"query": term, "fmt": "json", "limit": limit},
                headers={"User-Agent": USER_AGENT},
                timeout=9,
            )
            if r.status_code != 200:
                continue
            for rec in r.json().get("recordings", []):
                rid = f"mb_{_sanitize_id(rec.get('id', ''))}"
                if rid in seen_ids or not rec.get("title"):
                    continue
                seen_ids.add(rid)
                credits = rec.get("artist-credit") or []
                artist = ", ".join(c.get("name", "") for c in credits if isinstance(c, dict) and c.get("name")) or "Unknown Composer"
                releases = rec.get("releases") or []
                album = str(releases[0].get("title", "")) if releases else ""
                dur_s = round(float(rec.get("length") or 0) / 1000.0, 2)
                results.append({
                    "id": rid,
                    "title": str(rec.get("title")).strip()[:120],
                    "movie": album[:110],
                    "composer": artist[:90],
                    "artist": artist[:90],
                    "duration": dur_s,
                    "artwork": "",
                    "source": "MusicBrainz Database",
                    "provider": "MusicBrainz",
                    "source_url": f"https://musicbrainz.org/recording/{rec.get('id', '')}",
                    "preview_url": "",
                    "download_url": "",
                    "filetype": "",
                    "license": "metadata_only",
                    "license_status": "metadata_only",
                    "license_label": "Metadata Only",
                    "availability_label": "Metadata Only",
                    "editable": False,
                    "attribution": f'"{rec.get("title")}" ({album}) by {artist} — MusicBrainz',
                })
        except Exception:
            continue
    return results


def _search_deezer(queries: list[str], limit: int = 10) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for term in queries[:1]:
        try:
            r = requests.get(
                DEEZER_API,
                params={"q": term, "limit": limit},
                headers={"User-Agent": USER_AGENT},
                timeout=9,
            )
            if r.status_code != 200:
                continue
            for it in r.json().get("data", []):
                tid = f"dz_{it.get('id')}"
                if tid in seen_ids or not it.get("title"):
                    continue
                seen_ids.add(tid)
                artist = str((it.get("artist") or {}).get("name") or "Unknown Artist")
                album = str((it.get("album") or {}).get("title") or "")
                art = str((it.get("album") or {}).get("cover_medium") or "")
                results.append({
                    "id": tid,
                    "title": str(it.get("title")).strip()[:120],
                    "movie": album[:110],
                    "composer": artist[:90],
                    "artist": artist[:90],
                    "duration": round(float(it.get("duration") or 0), 2),
                    "artwork": art,
                    "source": "Deezer Catalog",
                    "provider": "Deezer",
                    "source_url": str(it.get("link") or ""),
                    "preview_url": str(it.get("preview") or ""),
                    "download_url": "",
                    "filetype": "mp3",
                    "license": "commercial_catalog",
                    "license_status": "catalog_preview",
                    "license_label": "30s Preview",
                    "availability_label": "30s Preview",
                    "editable": False,
                    "attribution": f'"{it.get("title")}" ({album}) by {artist} — Deezer Catalog',
                })
        except Exception:
            continue
    return results


def _normalize_openverse_item(item: dict[str, Any], cached_ids: set[str], fav_ids: set[str]) -> Optional[dict[str, Any]]:
    lic = str(item.get("license") or "").lower()
    if lic not in PERMITTED_OPEN_LICENSES:
        return None
    audio_url = str(item.get("url") or "").strip()
    if not audio_url.startswith("https://"):
        return None
    raw_dur = float(item.get("duration") or 0)
    dur_s = round(raw_dur / 1000.0, 2) if raw_dur > 0 else 0.0
    if dur_s > 0 and dur_s < 5.0:
        return None
    tid = _sanitize_id(item.get("id") or "")
    if not tid:
        return None
    lic_ver = str(item.get("license_version") or "").strip()
    title = str(item.get("title") or "Untitled Track").strip()[:120]
    artist = str(item.get("creator") or "Unknown Artist").strip()[:90]
    source = str(item.get("source") or "openverse").strip()
    source_url = str(item.get("foreign_landing_url") or item.get("detail_url") or audio_url).strip()
    attribution = str(item.get("attribution") or "").strip() or f'"{title}" by {artist} ({_license_label(lic, lic_ver)})'
    filetype = str(item.get("filetype") or "mp3").lower()
    if filetype == "mp32":
        filetype = "mp3"
    return {
        "id": tid,
        "title": title,
        "movie": "Royalty-Free / Open Audio",
        "composer": artist,
        "artist": artist,
        "duration": dur_s,
        "artwork": str(item.get("thumbnail") or ""),
        "source": f"Openverse ({source})",
        "provider": "Openverse",
        "source_url": source_url,
        "preview_url": audio_url,
        "download_url": audio_url,
        "filetype": filetype,
        "license": lic,
        "license_version": lic_ver,
        "license_status": "authorized",
        "license_label": _license_label(lic, lic_ver),
        "availability_label": f"Full Audio · {_license_label(lic, lic_ver)}",
        "editable": True,
        "attribution": attribution,
        "cached": tid in cached_ids,
        "favorite": tid in fav_ids,
    }


def _dedupe_tracks(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for t in tracks:
        norm_title = re.sub(r"[^a-z0-9]", "", str(t.get("title", "")).lower())[:36]
        norm_artist = re.sub(r"[^a-z0-9]", "", str(t.get("artist", "")).lower())[:20]
        key = (norm_title, norm_artist)
        if norm_title and key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


class MusicLibraryManager:
    """Live Movie Soundtrack & BGM Search Engine + Authorized Local Music Cache."""

    def __init__(self, workspace_root: str | Path):
        self.root = Path(workspace_root).resolve()
        self.cache_dir = self.root / "music_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.cache_dir / "library_index.json"

    def _load_db(self) -> dict[str, Any]:
        if self.db_path.is_file():
            try:
                data = json.loads(self.db_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("tracks", {})
                    data.setdefault("recent", [])
                    data.setdefault("favorites", [])
                    return data
            except Exception:
                pass
        return {"tracks": {}, "recent": [], "favorites": []}

    def _save_db(self, db: dict[str, Any]) -> None:
        self.db_path.write_text(json.dumps(db, indent=2), encoding="utf-8")

    def _cached_ids(self, db: dict[str, Any]) -> set[str]:
        return {
            tid for tid, meta in db.get("tracks", {}).items()
            if meta.get("local_path") and Path(meta["local_path"]).is_file()
        }

    def search_openverse(
        self,
        query: str = "",
        category: str = "",
        page_size: int = 12,
        min_duration_s: float = 5.0,
    ) -> list[dict[str, Any]]:
        """Search Openverse Audio API for CC0 / Public Domain / CC BY editable tracks."""
        db = self._load_db()
        cached_ids = self._cached_ids(db)
        fav_ids = set(db.get("favorites", []))

        q_text = (query or "").strip()
        if not q_text and category in MUSIC_CATEGORIES and MUSIC_CATEGORIES[category]:
            q_text = MUSIC_CATEGORIES[category].split()[0]
        if not q_text:
            q_text = "cinematic"

        def _req(q_s: str, use_cat: bool) -> list[dict[str, Any]]:
            p: dict[str, Any] = {"q": q_s, "license": "cc0,pdm,by", "page_size": max(5, min(20, int(page_size)))}
            if use_cat:
                p["category"] = "music"
            try:
                r = requests.get(OPENVERSE_API, params=p, headers={"User-Agent": USER_AGENT}, timeout=10)
                return r.json().get("results", []) if r.status_code == 200 else []
            except Exception:
                return []

        raw = _req(q_text, True) or _req(q_text, False)
        if not raw and len(q_text.split()) > 1:
            raw = _req(q_text.split()[0], False)

        tracks: list[dict[str, Any]] = []
        for item in raw:
            norm = _normalize_openverse_item(item, cached_ids, fav_ids)
            if norm and (norm["duration"] == 0 or norm["duration"] >= min_duration_s):
                tracks.append(norm)
        tracks.sort(key=lambda t: (LICENSE_PRIORITY.get(t["license"], 9), -(1 if t["duration"] >= 15 else 0)))
        return _dedupe_tracks(tracks)

    def search_all_providers(
        self,
        query: str = "",
        category: str = "All Music",
        editable_only: bool = False,
    ) -> dict[str, Any]:
        """Search iTunes, MusicBrainz, Deezer, and Openverse in parallel; merge & deduplicate results."""
        cache_key = f"{query.strip().lower()}|{category}|{editable_only}"
        now = time.time()
        if cache_key in _SEARCH_CACHE and (now - _SEARCH_CACHE[cache_key][0]) < _SEARCH_CACHE_TTL:
            cached_tracks = _SEARCH_CACHE[cache_key][1]
            return {"tracks": cached_tracks, "count": len(cached_tracks), "cached_search": True}

        queries = _expand_queries(query, category)
        db = self._load_db()
        cached_ids = self._cached_ids(db)
        fav_ids = set(db.get("favorites", []))

        provider_results: dict[str, list[dict[str, Any]]] = {}
        tasks: dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=4) as ex:
            tasks["Openverse"] = ex.submit(self.search_openverse, queries[0], category, 10)
            if not editable_only:
                tasks["iTunes"] = ex.submit(_search_itunes, queries, 18)
                tasks["MusicBrainz"] = ex.submit(_search_musicbrainz, queries, 8)
                tasks["Deezer"] = ex.submit(_search_deezer, queries, 8)
            for pname, fut in tasks.items():
                try:
                    provider_results[pname] = fut.result(timeout=14)
                except Exception:
                    provider_results[pname] = []

        # Merge order: if user searched a specific movie/song name, show iTunes/Deezer/MusicBrainz soundtrack hits
        # alongside Openverse authorized tracks; if browsing mood/instrumental categories, show Openverse first!
        merged: list[dict[str, Any]] = []
        if query.strip() and not editable_only:
            merged.extend(provider_results.get("iTunes", []))
            merged.extend(provider_results.get("Deezer", []))
            merged.extend(provider_results.get("Openverse", []))
            merged.extend(provider_results.get("MusicBrainz", []))
        else:
            merged.extend(provider_results.get("Openverse", []))
            merged.extend(provider_results.get("iTunes", []))
            merged.extend(provider_results.get("Deezer", []))
            merged.extend(provider_results.get("MusicBrainz", []))

        deduped = _dedupe_tracks(merged)
        # Mark any search result that already has a matched imported local audio file as Full Audio · Ready
        for t in deduped:
            rec = db.get("tracks", {}).get(t["id"])
            if rec and rec.get("local_path") and Path(rec["local_path"]).is_file():
                t["local_path"] = rec["local_path"]
                t["editable"] = True
                t["cached"] = True
                t["license"] = rec.get("license", "user_authorized")
                t["license_label"] = rec.get("license_label", "Imported Full Audio")
                t["availability_label"] = "Full Audio · Ready"
                t["duration"] = rec.get("duration") or t.get("duration")
            else:
                t["cached"] = t["id"] in cached_ids
            t["favorite"] = t["id"] in fav_ids

        _SEARCH_CACHE[cache_key] = (now, deduped)
        return {
            "tracks": deduped,
            "count": len(deduped),
            "providers": {k: len(v) for k, v in provider_results.items()},
            "cached_search": False,
        }

    def download_or_get_cached(self, track: dict[str, Any]) -> dict[str, Any]:
        """Download ONLY authorized/permitted tracks (Openverse CC0/PDM/CC BY or user-authorized URLs)."""
        lic = str(track.get("license") or "").lower()
        if lic not in PERMITTED_OPEN_LICENSES and lic != "user_authorized":
            raise ValueError(
                "This track is a commercial catalog reference only. "
                "Upload your own authorized audio file or paste an authorized audio URL, or choose an Authorized (CC0 / CC BY) track."
            )

        tid = _sanitize_id(track.get("id") or "")
        if not tid:
            raise ValueError("Invalid track ID.")

        db = self._load_db()
        existing = db["tracks"].get(tid)
        if existing and existing.get("local_path") and Path(existing["local_path"]).is_file():
            self._mark_recent(db, tid)
            self._save_db(db)
            return {**existing, "cached": True, "reused_cache": True, "editable": True}

        url = str(track.get("download_url") or track.get("preview_url") or "").strip()
        _validate_remote_audio_url(url)

        ext = "." + str(track.get("filetype") or "mp3").lower().lstrip(".")
        if ext == ".mp32":
            ext = ".mp3"
        if ext not in ALLOWED_AUDIO_EXTENSIONS and ext != ".ogg":
            ext = ".mp3"

        dest = self.cache_dir / f"{tid}{ext}"
        tmp = self.cache_dir / f"{tid}{ext}.part"

        total_bytes = 0
        with requests.get(url, headers={"User-Agent": USER_AGENT}, stream=True, timeout=30) as r:
            r.raise_for_status()
            ctype = (r.headers.get("content-type") or "").lower()
            if ctype and not any(k in ctype for k in ("audio/", "octet-stream", "mpeg", "ogg", "wav", "flac", "mp4")):
                raise ValueError(f"Remote URL did not return valid audio ({ctype}).")
            clen = r.headers.get("content-length")
            if clen and int(clen) > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"Audio file exceeds {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB safety limit.")

            with open(tmp, "wb") as f:
                for chunk in r.iter_content(chunk_size=128 * 1024):
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > MAX_DOWNLOAD_BYTES:
                        f.close()
                        tmp.unlink(missing_ok=True)
                        raise ValueError("Audio download exceeded maximum permitted size.")
                    f.write(chunk)

        if total_bytes < 1024:
            tmp.unlink(missing_ok=True)
            raise ValueError("Downloaded audio file is empty or corrupt.")

        tmp.replace(dest)
        probed_dur = probe_audio_duration(dest)
        if probed_dur <= 0.1:
            dest.unlink(missing_ok=True)
            raise ValueError("Downloaded file could not be decoded as valid audio.")

        record = {
            "id": tid,
            "title": str(track.get("title") or "Untitled Track"),
            "movie": str(track.get("movie") or ""),
            "composer": str(track.get("composer") or track.get("artist") or "Unknown Artist"),
            "artist": str(track.get("artist") or "Unknown Artist"),
            "duration": round(probed_dur, 2),
            "artwork": str(track.get("artwork") or ""),
            "source": str(track.get("source") or "Openverse"),
            "provider": str(track.get("provider") or "Openverse"),
            "source_url": str(track.get("source_url") or url),
            "preview_url": url,
            "download_url": url,
            "license": lic,
            "license_status": "authorized",
            "license_label": str(track.get("license_label") or _license_label(lic)),
            "editable": True,
            "attribution": str(track.get("attribution") or ""),
            "local_path": str(dest.resolve()),
            "size_bytes": total_bytes,
            "cached_at": time.time(),
            "cached": True,
        }
        db["tracks"][tid] = record
        self._mark_recent(db, tid)
        self._save_db(db)
        return {**record, "reused_cache": False}

    def import_youtube_audio(
        self,
        url: str,
        title: str = "",
        track_meta: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Extract audio from an authorized YouTube URL using yt-dlp + FFmpeg into music_cache/."""
        from clipify.pipeline.downloader import is_youtube_url
        from clipify.platform.ffmpeg_env import bootstrap_ffmpeg_env, get_ffmpeg_bin
        import hashlib
        import yt_dlp

        clean_url = (url or "").strip()
        if not is_youtube_url(clean_url):
            raise ValueError("Invalid YouTube URL. Paste a standard youtube.com or youtu.be link.")

        url_hash = hashlib.sha256(clean_url.encode("utf-8")).hexdigest()[:12]
        tid = _sanitize_id((track_meta or {}).get("id") or f"yt_{url_hash}")

        db = self._load_db()
        existing = db["tracks"].get(tid)
        if existing and existing.get("local_path") and Path(existing["local_path"]).is_file():
            self._mark_recent(db, tid)
            self._save_db(db)
            return {
                **existing,
                "cached": True,
                "reused_cache": True,
                "editable": True,
                "waveform": self.get_full_waveform(existing["local_path"], bins=240),
            }

        bootstrap_ffmpeg_env()
        ffmpeg_dir = str(Path(get_ffmpeg_bin()).parent)
        out_stem = f"yt_{url_hash}"
        outtmpl = str(self.cache_dir / f"{out_stem}.%(ext)s")

        ydl_opts: dict[str, Any] = {
            "format": "bestaudio/best",
            "outtmpl": outtmpl,
            "ffmpeg_location": ffmpeg_dir,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "max_filesize": MAX_DOWNLOAD_BYTES,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clean_url, download=True)
            if not info:
                raise RuntimeError("Could not retrieve audio metadata from YouTube URL.")
            yt_title = str(info.get("title") or "YouTube Audio").strip()
            yt_artist = str(info.get("uploader") or info.get("artist") or "YouTube").strip()
            yt_thumb = str(info.get("thumbnail") or "")
            yt_id = str(info.get("id") or url_hash)

        dest = self.cache_dir / f"{out_stem}.mp3"
        if not dest.is_file():
            matches = sorted(self.cache_dir.glob(f"{out_stem}.*"))
            if not matches:
                raise FileNotFoundError("Audio extraction finished but output file was not created.")
            dest = matches[0]

        if dest.stat().st_size > MAX_DOWNLOAD_BYTES:
            dest.unlink(missing_ok=True)
            raise ValueError(f"Audio file exceeds {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB safety limit.")

        probed_dur = probe_audio_duration(dest)
        if probed_dur <= 0.1:
            dest.unlink(missing_ok=True)
            raise ValueError("Extracted file could not be decoded as valid audio.")

        meta = track_meta or {}
        final_title = str(meta.get("title") or title or yt_title).strip()[:120]
        final_movie = str(meta.get("movie") or "YouTube Audio").strip()[:110]
        final_artist = str(meta.get("composer") or meta.get("artist") or yt_artist).strip()[:90]
        final_art = str(meta.get("artwork") or yt_thumb)
        final_src_url = str(meta.get("source_url") or clean_url)

        record = {
            "id": tid,
            "title": final_title,
            "movie": final_movie,
            "composer": final_artist,
            "artist": final_artist,
            "duration": round(probed_dur, 2),
            "artwork": final_art,
            "source": "YouTube Audio (Authorized)",
            "provider": "YouTube",
            "source_url": final_src_url,
            "preview_url": "",
            "download_url": "",
            "license": "user_authorized",
            "license_status": "authorized",
            "license_label": "Full Audio · YouTube",
            "availability_label": "Full Audio · Ready",
            "editable": True,
            "attribution": f'"{final_title}" by {final_artist} — {clean_url} (User Authorized)',
            "local_path": str(dest.resolve()),
            "size_bytes": dest.stat().st_size,
            "cached_at": time.time(),
            "cached": True,
            "reused_cache": False,
        }
        db["tracks"][record["id"]] = record
        self._mark_recent(db, record["id"])
        self._save_db(db)
        _SEARCH_CACHE.clear()
        record["waveform"] = self.get_full_waveform(dest, bins=240)
        return record

    def import_authorized_url(self, url: str, title: str = "", attribution: str = "") -> dict[str, Any]:
        """Download & cache an authorized direct audio URL (or YouTube URL), plus full waveform."""
        from clipify.pipeline.downloader import is_youtube_url

        clean_url = (url or "").strip()
        if is_youtube_url(clean_url):
            return self.import_youtube_audio(clean_url, title=title)

        parsed = urlparse(clean_url)
        ext = Path(parsed.path).suffix.lower().lstrip(".") or "mp3"
        tid = f"url_{_sanitize_id(str(abs(hash(clean_url))))}"
        track = {
            "id": tid,
            "title": title.strip() or Path(parsed.path).stem or "Authorized Audio URL",
            "movie": "User Authorized Audio",
            "artist": "User Authorized",
            "composer": "User Authorized",
            "source": "Authorized URL",
            "provider": "Direct URL",
            "source_url": clean_url,
            "download_url": clean_url,
            "preview_url": clean_url,
            "filetype": ext,
            "license": "user_authorized",
            "license_label": "Authorized",
            "attribution": attribution.strip() or f"Authorized URL: {clean_url}",
        }
        rec = self.download_or_get_cached(track)
        rec["waveform"] = self.get_full_waveform(rec["local_path"])
        return rec

    def register_imported_audio_for_track(
        self,
        local_path: str | Path,
        track_meta: dict[str, Any],
    ) -> dict[str, Any]:
        """Associate an imported authorized full-length audio file with selected song metadata."""
        p = Path(local_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Imported audio file not found: {p}")
        probed_dur = probe_audio_duration(p)
        if probed_dur <= 0.1:
            raise ValueError("Imported file could not be decoded as valid audio.")

        tid = _sanitize_id(track_meta.get("id") or f"imp_{p.stem}")
        title = str(track_meta.get("title") or p.stem).strip()[:120]
        movie = str(track_meta.get("movie") or "Imported Audio").strip()[:110]
        composer = str(track_meta.get("composer") or track_meta.get("artist") or "Authorized Audio").strip()[:90]
        artwork = str(track_meta.get("artwork") or "")
        source_url = str(track_meta.get("source_url") or "")

        record = {
            "id": tid,
            "title": title,
            "movie": movie,
            "composer": composer,
            "artist": composer,
            "duration": round(probed_dur, 2),
            "artwork": artwork,
            "source": str(track_meta.get("source") or "Authorized Import"),
            "provider": str(track_meta.get("provider") or "Local"),
            "source_url": source_url,
            "preview_url": str(track_meta.get("preview_url") or ""),
            "download_url": "",
            "license": "user_authorized",
            "license_status": "authorized",
            "license_label": "Full Audio · Imported",
            "availability_label": "Full Audio · Ready",
            "editable": True,
            "attribution": f'"{title}" ({movie}) by {composer} — Authorized Import',
            "local_path": str(p),
            "size_bytes": p.stat().st_size,
            "cached_at": time.time(),
            "cached": True,
        }
        db = self._load_db()
        db["tracks"][tid] = record
        self._mark_recent(db, tid)
        self._save_db(db)
        _SEARCH_CACHE.clear()
        record["waveform"] = self.get_full_waveform(p, bins=240)
        return record

    def get_full_waveform(self, local_path: str | Path, bins: int = 240) -> list[float]:
        p = Path(local_path)
        if not p.is_file():
            return []
        tmp_wav = self.cache_dir / f"_wave_{p.stem[:24]}.wav"
        try:
            data, _ = decode_audio_to_stereo_f32(p, tmp_wav)
            return compute_waveform_peaks(data, bins=bins)
        finally:
            tmp_wav.unlink(missing_ok=True)

    def _mark_recent(self, db: dict[str, Any], tid: str) -> None:
        rec = [x for x in db.get("recent", []) if x != tid]
        rec.insert(0, tid)
        db["recent"] = rec[:25]

    def toggle_favorite(self, track: dict[str, Any]) -> bool:
        tid = _sanitize_id(track.get("id") or "")
        if not tid:
            raise ValueError("Invalid track ID.")
        db = self._load_db()
        if tid not in db["tracks"]:
            db["tracks"][tid] = {**track, "id": tid, "local_path": track.get("local_path")}
        favs = db.get("favorites", [])
        if tid in favs:
            favs.remove(tid)
            is_fav = False
        else:
            favs.insert(0, tid)
            is_fav = True
        db["favorites"] = favs
        self._save_db(db)
        return is_fav

    def get_library_state(self) -> dict[str, Any]:
        db = self._load_db()
        cached_ids = self._cached_ids(db)
        fav_ids = set(db.get("favorites", []))

        def _enrich(tid: str) -> Optional[dict[str, Any]]:
            m = db["tracks"].get(tid)
            if not m:
                return None
            return {**m, "cached": tid in cached_ids, "favorite": tid in fav_ids}

        cached_list = [x for x in (_enrich(tid) for tid in cached_ids) if x is not None]
        cached_list.sort(key=lambda x: x.get("cached_at", 0), reverse=True)
        recent_list = [x for x in (_enrich(tid) for tid in db.get("recent", [])) if x is not None]
        fav_list = [x for x in (_enrich(tid) for tid in db.get("favorites", [])) if x is not None]
        total_cache_bytes = sum(
            Path(t["local_path"]).stat().st_size
            for t in cached_list
            if t.get("local_path") and Path(t["local_path"]).is_file()
        )
        return {
            "categories": list(MUSIC_CATEGORIES.keys()),
            "cached": cached_list,
            "recent": recent_list,
            "favorites": fav_list,
            "cache_count": len(cached_list),
            "cache_size_mb": round(total_cache_bytes / (1024 * 1024), 2),
        }

    def clear_cache(self) -> dict[str, Any]:
        db = self._load_db()
        removed_files = 0
        removed_bytes = 0
        for tid, meta in list(db.get("tracks", {}).items()):
            lp = meta.get("local_path")
            if lp:
                p = Path(lp)
                if p.is_file():
                    removed_bytes += p.stat().st_size
                    p.unlink(missing_ok=True)
                    removed_files += 1
                meta["local_path"] = None
                meta["cached"] = False
        self._save_db(db)
        return {"removed_files": removed_files, "removed_mb": round(removed_bytes / (1024 * 1024), 2)}
