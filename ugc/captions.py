"""Captions and on-screen text as one ASS subtitle file, burned in a single ffmpeg pass.

Most people watch with the sound off, so captions carry the ad. Short chunks (three words)
read at a glance; the word being spoken is highlighted so the eye follows the voice.
"""
from __future__ import annotations

DEFAULT = {"font": "Arial", "size": 78, "color": "FFFFFF", "highlight": "FFD23F",
           "outline": "000000", "words_per_chunk": 3, "margin_v": 520}


def chunks(words: list[dict], n: int = 3) -> list[list[dict]]:
    """Up to n words per chunk; a chunk also ends after punctuation or a line change."""
    out, cur = [], []
    for w in words:
        if cur and (len(cur) == n or cur[-1].get("line") != w.get("line")):
            out.append(cur)
            cur = []
        cur.append(w)
        if w["word"][-1] in ".,!?:;":
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def ts(sec: float) -> str:
    sec = max(sec, 0)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _bgr(hex_rgb: str) -> str:
    """ASS colours are &HBBGGRR."""
    r, g, b = hex_rgb[0:2], hex_rgb[2:4], hex_rgb[4:6]
    return f"&H00{b}{g}{r}".upper()


def esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", "\\N")


def build(words: list[dict], overlays: list[dict], style: dict | None = None) -> str:
    """overlays: [{"text", "start", "end", "kind": "hook"|"cta"|"disclaimer"}]"""
    st = {**DEFAULT, **(style or {})}
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{st['font']},{st['size']},{_bgr(st['color'])},&H000000FF,{_bgr(st['outline'])},&H64000000,-1,0,0,0,100,100,0,0,1,7,0,2,80,80,{st['margin_v']},1
Style: Card,{st['font']},64,&H00111111,&H000000FF,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,28,0,8,90,90,230,1
Style: Disclaimer,{st['font']},34,&H00FFFFFF,&H000000FF,&H00000000,&H96000000,0,0,0,0,100,100,0,0,3,10,0,2,60,60,90,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ev = []
    hi = "{\\c" + _bgr(st["highlight"]) + "&}"
    base = "{\\c" + _bgr(st["color"]) + "&}"
    for chunk in chunks(words, st["words_per_chunk"]):
        # One event per word: the whole chunk on screen, the current word highlighted.
        for i, w in enumerate(chunk):
            end = chunk[i + 1]["start"] if i + 1 < len(chunk) else chunk[-1]["end"]
            text = " ".join((hi + esc(x["word"]) + base) if j == i else esc(x["word"]) for j, x in enumerate(chunk))
            ev.append(f"Dialogue: 1,{ts(w['start'])},{ts(end)},Caption,,0,0,0,,{text}")
    for o in overlays:
        style_name = "Disclaimer" if o["kind"] == "disclaimer" else "Card"
        ev.append(f"Dialogue: 2,{ts(o['start'])},{ts(o['end'])},{style_name},,0,0,0,,{esc(o['text'])}")
    return head + "\n".join(ev) + "\n"
