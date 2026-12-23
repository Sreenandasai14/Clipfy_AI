"""Animated word-by-word ASS subtitle generator (no watermarks, resolution-aware)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

SUBTITLE_STYLES: dict[str, dict[str, str]] = {
    "gold_pop": {
        "label": "Gold Pop (Bold Karaoke)",
        "font": "Arial Black",
        "primary": "&H00FFFFFF",
        "accent": "&H0000D7FF",
        "outline": "&H00000000",
        "back": "&H80000000",
    },
    "neon_cyan": {
        "label": "Neon Cyan",
        "font": "Arial Black",
        "primary": "&H00FFFFFF",
        "accent": "&H00FFFF00",
        "outline": "&H00101010",
        "back": "&H80000000",
    },
    "lime_punch": {
        "label": "Lime Punch",
        "font": "Arial Black",
        "primary": "&H00FFFFFF",
        "accent": "&H0055FF55",
        "outline": "&H00000000",
        "back": "&H80000000",
    },
    "clean_white": {
        "label": "Clean Minimal",
        "font": "Segoe UI",
        "primary": "&H00FFFFFF",
        "accent": "&H00FFFFFF",
        "outline": "&H00000000",
        "back": "&H90000000",
    },
}


def _fmt_ass_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs >= 100:
        s += 1
        cs = 0
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _esc_ass(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def _chunk_words(words: list[dict[str, Any]], max_words: int = 4, max_chars: int = 24) -> list[list[dict[str, Any]]]:
    """Group words into punchy short-form caption phrases."""
    chunks: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_chars = 0
    for w in words:
        tok = (w.get("word") or "").strip()
        if not tok:
            continue
        gap = (float(w["start"]) - float(cur[-1]["end"])) if cur else 0.0
        if cur and (len(cur) >= max_words or cur_chars + len(tok) + 1 > max_chars or gap > 0.7):
            chunks.append(cur)
            cur = []
            cur_chars = 0
        cur.append(w)
        cur_chars += len(tok) + 1
        if tok.endswith((".", "!", "?", ",")) and len(cur) >= 2:
            chunks.append(cur)
            cur = []
            cur_chars = 0
    if cur:
        chunks.append(cur)
    return chunks


def generate_animated_ass(
    words: list[dict[str, Any]],
    output_path: str | Path,
    play_res_x: int = 1080,
    play_res_y: int = 1920,
    style_key: str = "gold_pop",
) -> Path:
    """Write an animated word-highlighting ASS subtitle file with pop-in scaling."""
    style = SUBTITLE_STYLES.get(style_key, SUBTITLE_STYLES["gold_pop"])
    scale = play_res_y / 1920.0
    font_size = max(36, int(round(82 * scale)))
    outline_px = max(3, int(round(7 * scale)))
    shadow_px = max(2, int(round(4 * scale)))
    margin_v = int(round(360 * scale))
    margin_lr = int(round(70 * scale))

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {play_res_x}\n"
        f"PlayResY: {play_res_y}\n"
        "ScaledBorderAndShadow: yes\n"
        "WrapStyle: 2\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{style['font']},{font_size},{style['primary']},{style['accent']},"
        f"{style['outline']},{style['back']},-1,0,0,0,100,100,1,0,1,{outline_px},{shadow_px},2,"
        f"{margin_lr},{margin_lr},{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    lines: list[str] = [header]
    chunks = _chunk_words(words)

    for chunk in chunks:
        for active_idx, active_w in enumerate(chunk):
            ev_start = float(active_w["start"])
            if active_idx + 1 < len(chunk):
                ev_end = max(ev_start + 0.05, float(chunk[active_idx + 1]["start"]))
            else:
                ev_end = max(ev_start + 0.12, float(active_w["end"]) + 0.08)

            parts: list[str] = []
            for idx, w in enumerate(chunk):
                txt = _esc_ass(str(w["word"]).upper())
                if idx == active_idx:
                    # Pop-in active word with accent color
                    parts.append(
                        f"{{\\c{style['accent']}&\\fscx114\\fscy114\\t(0,90,\\fscx104\\fscy104)}}{txt}{{\\r}}"
                    )
                else:
                    parts.append(txt)
            line_text = " ".join(parts)
            lines.append(
                f"Dialogue: 0,{_fmt_ass_time(ev_start)},{_fmt_ass_time(ev_end)},Default,,0,0,0,,{line_text}\n"
            )

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(lines), encoding="utf-8")
    return out
