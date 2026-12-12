"""Voice stage: ElevenLabs text-to-speech with word-level timestamps.

The timestamps are what make the rest work: captions land on the exact word, and the
edit cuts between talking head and product shots on line boundaries instead of guesses.
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import urllib.request

from .script import GAP_SEC, WPM

API = "https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps"


# Timing jitter ElevenLabs can produce between adjacent characters. Anything larger is a real overlap.
EPS = 0.002
# How far past the measured audio a line's last word may end (encoder padding, rounding).
END_TOLERANCE = 0.15


def _num(x) -> bool:
    """A real, finite number. Infinity or NaN would pass a type check and only fail at
    subtitle formatting, after the paid render."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def norm_words(text: str) -> list[str]:
    """Words as a caption shows them, for comparison: lowercase, punctuation stripped, and
    tokens that are only punctuation (a dash, an ellipsis) dropped."""
    out = []
    for w in text.split():
        w = re.sub(r"[^\w']+", "", w.lower().replace("\u2019", "'")).strip("'")
        if w:
            out.append(w)
    return out


def timing_problems(words: list[dict]) -> list[str]:
    """Every word needs a positive duration, and words must run forward without overlapping."""
    problems, prev_end = [], None
    for i, w in enumerate(words):
        s, e = w.get("start"), w.get("end")
        if not (_num(s) and _num(e)):
            problems.append(f"word {i} ({w.get('word')!r}) has no finite timing ({s!r}–{e!r})")
            continue
        if e <= s:
            problems.append(f"word {i} ({w.get('word')!r}) has no duration ({s}–{e})")
        if prev_end is not None and s < prev_end - EPS:
            problems.append(f"word {i} ({w.get('word')!r}) starts at {s}, before the previous word ends at {prev_end}")
        prev_end = max(e, prev_end or 0)
    return problems


def text_problems(words: list[dict], text: str) -> list[str]:
    """The timed words must be the line's words, in order. A count match is not enough."""
    got, want = norm_words(" ".join(w["word"] for w in words)), norm_words(text)
    if got == want:
        return []
    i = next((k for k, (a, b) in enumerate(zip(got, want)) if a != b), min(len(got), len(want)))
    return [f"timed words differ from the line at word {i}: got {got[i:i + 3]}, expected {want[i:i + 3]}"
            f" ({len(got)} vs {len(want)} words): {text[:60]!r}"]


def validate_alignment(alignment: dict | None, text: str) -> None:
    """Refuse a response we can't caption. A missing, ragged or mismatched alignment would
    otherwise become an ad with wrong or no captions that still passes QA, after the paid render."""
    if not alignment:
        raise ValueError(f"ElevenLabs returned no alignment for: {text[:60]!r}")
    keys = ("characters", "character_start_times_seconds", "character_end_times_seconds")
    arrays = [alignment.get(k) for k in keys]
    if any(not isinstance(a, list) for a in arrays):
        raise ValueError(f"alignment is missing {', '.join(k for k, a in zip(keys, arrays) if not isinstance(a, list))}")
    if len({len(a) for a in arrays}) != 1 or not arrays[0]:
        raise ValueError(f"alignment arrays are empty or uneven: {[len(a) for a in arrays]}")
    if any(not isinstance(c, str) for c in arrays[0]):
        raise ValueError("alignment characters must be strings")
    prev = None
    for s, e in zip(arrays[1], arrays[2]):
        if not (_num(s) and _num(e) and 0 <= s <= e):
            raise ValueError(f"alignment has a bad timestamp pair ({s!r}, {e!r})")
        if prev is not None and s < prev - EPS:
            raise ValueError(f"alignment runs backwards: a character starts at {s} after one ended at {prev}")
        prev = e
    words = chars_to_words(alignment)
    problems = text_problems(words, text) + timing_problems(words)
    if problems:
        raise ValueError("; ".join(problems))


def check_within(words: list[dict], start: float, duration: float, text: str = "") -> None:
    """Every word of a line must end inside that line's measured audio. Timing past the end of
    the clip means the alignment doesn't describe this audio, so captions would drift."""
    limit = start + duration + END_TOLERANCE
    late = [w for w in words if not _num(w.get("end")) or w["end"] > limit]
    if late:
        w = late[0]
        raise ValueError(f"word {w.get('word')!r} ends at {w.get('end')!r}s, past the line's audio "
                         f"({start:.3f}s + {duration:.3f}s): {text[:60]!r}")


def chars_to_words(alignment: dict, offset: float = 0.0) -> list[dict]:
    """ElevenLabs aligns characters; captions need words. Group on whitespace."""
    chars = alignment.get("characters", [])
    starts = alignment.get("character_start_times_seconds", [])
    ends = alignment.get("character_end_times_seconds", [])
    out, cur, s0, e0 = [], "", None, None
    for ch, s, e in zip(chars, starts, ends):
        if ch.isspace():
            if cur:
                out.append({"word": cur, "start": round(s0 + offset, 3), "end": round(e0 + offset, 3)})
            cur, s0 = "", None
            continue
        if s0 is None:
            s0 = s
        cur, e0 = cur + ch, e
    if cur:
        out.append({"word": cur, "start": round(s0 + offset, 3), "end": round(e0 + offset, 3)})
    return out


def tts(text: str, voice_id: str, model: str = "eleven_multilingual_v2") -> tuple[bytes, dict]:
    key = os.environ.get("ELEVENLABS_API_KEY")
    if not key:
        raise SystemExit("Set ELEVENLABS_API_KEY for the voice stage.")
    req = urllib.request.Request(
        API.format(voice=voice_id),
        data=json.dumps({"text": text, "model_id": model,
                         "voice_settings": {"stability": 0.45, "similarity_boost": 0.8, "style": 0.3}}).encode(),
        headers={"xi-api-key": key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        payload = json.load(resp)
    return base64.b64decode(payload["audio_base64"]), payload.get("alignment") or {}


def estimate_timing(lines: list[dict]) -> list[dict]:
    """Word timings at a natural speaking rate, for storyboards and the offline demo."""
    per_word = 60 / WPM
    t, out = 0.0, []
    for i, ln in enumerate(lines):
        start = t
        for w in ln["line"].split():
            out.append({"word": w, "start": round(t, 3), "end": round(t + per_word * 0.92, 3), "line": i})
            t += per_word
        ln["start"], ln["end"] = round(start, 3), round(t, 3)
        t += GAP_SEC
    return out
