"""Face tracking, smart zoom, and 9:16 vertical crop trajectory planner."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np


def _load_face_cascade() -> cv2.CascadeClassifier:
    cascade_path = str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml")
    return cv2.CascadeClassifier(cascade_path)


def analyze_face_track(
    video_path: str | Path,
    start_s: float,
    end_s: float,
    sample_fps: float = 2.0,
    smart_zoom: bool = True,
) -> dict[str, Any]:
    """Sample frames in [start_s, end_s] and compute smoothed face center + smart zoom keyframes.

    Returns:
        {
          "src_w": int, "src_h": int,
          "faces_detected": int,
          "samples_checked": int,
          "keyframes": [{"t": float, "cx": float, "cy": float, "zoom": float}, ...]
        }
    """
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return {"src_w": 1920, "src_h": 1080, "faces_detected": 0, "samples_checked": 0, "keyframes": []}

    try:
        src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1920)
        src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1080)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        if fps <= 0:
            fps = 30.0

        cascade = _load_face_cascade()
        duration = max(0.1, float(end_s) - float(start_s))
        step_s = 1.0 / max(0.5, sample_fps)

        # Smooth EMA state (normalized 0..1)
        ema_cx = 0.5
        ema_cy = 0.42
        ema_zoom = 1.0
        alpha = 0.25
        deadzone = 0.045

        keyframes: list[dict[str, Any]] = []
        faces_detected = 0
        samples_checked = 0

        t = 0.0
        while t <= duration + 1e-3:
            abs_t = start_s + t
            cap.set(cv2.CAP_PROP_POS_MSEC, abs_t * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            samples_checked += 1

            # Downscale for fast face detection
            scale = min(1.0, 480.0 / max(1, src_w))
            small = cv2.resize(frame, (int(src_w * scale), int(src_h * scale))) if scale < 1.0 else frame
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            faces = cascade.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=5, minSize=(28, 28))

            target_cx = ema_cx
            target_cy = ema_cy
            target_zoom = 1.0

            if len(faces) > 0:
                faces_detected += 1
                # Pick largest face (primary speaker)
                fx, fy, fw, fh = max(faces, key=lambda b: b[2] * b[3])
                sh, sw = small.shape[:2]
                raw_cx = (fx + fw * 0.5) / max(1, sw)
                raw_cy = (fy + fh * 0.45) / max(1, sh)
                face_ratio = fh / max(1, sh)

                if abs(raw_cx - ema_cx) > deadzone:
                    target_cx = raw_cx
                if abs(raw_cy - ema_cy) > deadzone:
                    target_cy = raw_cy

                if smart_zoom:
                    # Subtle punch-in if speaker face is small, gentle breathing zoom over time
                    base_zoom = 1.12 if face_ratio < 0.20 else 1.06 if face_ratio < 0.30 else 1.02
                    pulse = 0.03 * math.sin(t * 0.6)
                    target_zoom = min(1.22, max(1.0, base_zoom + pulse))
            elif smart_zoom:
                # Gentle Ken-Burns zoom when no face is visible
                target_zoom = 1.0 + 0.05 * (0.5 - 0.5 * math.cos(t * 0.5))

            ema_cx = (1.0 - alpha) * ema_cx + alpha * target_cx
            ema_cy = (1.0 - alpha) * ema_cy + alpha * target_cy
            ema_zoom = (1.0 - alpha) * ema_zoom + alpha * target_zoom

            keyframes.append({
                "t": round(t, 3),
                "cx": round(float(np.clip(ema_cx, 0.15, 0.85)), 4),
                "cy": round(float(np.clip(ema_cy, 0.20, 0.75)), 4),
                "zoom": round(float(np.clip(ema_zoom, 1.0, 1.25)), 4),
            })
            t += step_s

        return {
            "src_w": src_w,
            "src_h": src_h,
            "faces_detected": faces_detected,
            "samples_checked": samples_checked,
            "keyframes": keyframes,
        }
    finally:
        cap.release()


def build_crop_filter(
    track: dict[str, Any],
    out_w: int,
    out_h: int,
    max_keyframes: int = 24,
) -> str:
    """Build an FFmpeg dynamic crop + Lanczos scale filter expression from face track keyframes."""
    src_w = int(track.get("src_w") or 1920)
    src_h = int(track.get("src_h") or 1080)
    keyframes = track.get("keyframes") or []

    target_aspect = out_w / max(1.0, float(out_h))
    src_aspect = src_w / max(1.0, float(src_h))

    if src_aspect > target_aspect:
        base_crop_h = src_h
        base_crop_w = int(round(src_h * target_aspect))
    else:
        base_crop_w = src_w
        base_crop_h = int(round(src_w / target_aspect))

    # Ensure even dimensions
    base_crop_w = max(2, base_crop_w - (base_crop_w % 2))
    base_crop_h = max(2, base_crop_h - (base_crop_h % 2))

    if not keyframes:
        x0 = max(0, (src_w - base_crop_w) // 2)
        y0 = max(0, (src_h - base_crop_h) // 2)
        return f"crop={base_crop_w}:{base_crop_h}:{x0}:{y0},scale={out_w}:{out_h}:flags=lanczos"

    # Subsample keyframes so the FFmpeg expression stays fast & well under CLI limits
    if len(keyframes) > max_keyframes:
        idxs = np.linspace(0, len(keyframes) - 1, max_keyframes).round().astype(int)
        keyframes = [keyframes[i] for i in idxs]

    # Use median smart zoom across the clip for crisp, jitter-free constant crop dimensions
    zoom_vals = [float(k.get("zoom", 1.0)) for k in keyframes]
    avg_zoom = float(np.median(zoom_vals)) if zoom_vals else 1.0
    crop_w = max(2, int(round(base_crop_w / avg_zoom)))
    crop_h = max(2, int(round(base_crop_h / avg_zoom)))
    crop_w -= crop_w % 2
    crop_h -= crop_h % 2
    crop_w = min(crop_w, src_w - (src_w % 2))
    crop_h = min(crop_h, src_h - (src_h % 2))

    max_x = max(0, src_w - crop_w)
    max_y = max(0, src_h - crop_h)

    def _px_x(cx: float) -> float:
        return max(0.0, min(float(max_x), cx * src_w - crop_w * 0.5))

    def _px_y(cy: float) -> float:
        return max(0.0, min(float(max_y), cy * src_h - crop_h * 0.5))

    def _piecewise_expr(points: list[tuple[float, float]]) -> str:
        if len(points) == 1 or all(abs(p[1] - points[0][1]) < 2.0 for p in points):
            return f"{points[0][1]:.1f}"
        expr = f"{points[-1][1]:.1f}"
        for i in range(len(points) - 2, -1, -1):
            t0, v0 = points[i]
            t1, v1 = points[i + 1]
            dt = max(0.01, t1 - t0)
            dv = v1 - v0
            if abs(dv) < 1.0:
                seg = f"{v0:.1f}"
            else:
                seg = f"({v0:.1f}+({dv:.1f})*(t-{t0:.2f})/{dt:.2f})"
            expr = f"if(lt(t,{t1:.2f}),{seg},{expr})"
        return expr

    x_pts = [(float(k["t"]), _px_x(float(k["cx"]))) for k in keyframes]
    y_pts = [(float(k["t"]), _px_y(float(k["cy"]))) for k in keyframes]

    x_expr = _piecewise_expr(x_pts)
    y_expr = _piecewise_expr(y_pts)

    return f"crop={crop_w}:{crop_h}:'{x_expr}':'{y_expr}',scale={out_w}:{out_h}:flags=lanczos"
