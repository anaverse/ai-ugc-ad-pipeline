"""QA stage: checks on the rendered file a person shouldn't have to do by eye."""
from __future__ import annotations

import re
from pathlib import Path

from . import captions, render, voice

# A disclaimer flashed for half a second is not a disclaimer. Three seconds is the overlay
# length; anything under two means it was clipped.
MIN_DISCLAIMER_SEC = 2.0
_EVENT = re.compile(r"^Dialogue:\s*\d+,(?P<start>[^,]+),(?P<end>[^,]+),(?P<style>[^,]*),(?:[^,]*,){5}(?P<text>.*)$")


def _secs(ts: str) -> float:
    h, m, s = ts.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def disclaimer_events(ass_text: str) -> list[tuple[float, float, str]]:
    """(start, end, text) of every event drawn in the Disclaimer style."""
    out = []
    for line in ass_text.splitlines():
        m = _EVENT.match(line)
        if m and m["style"] == "Disclaimer":
            out.append((_secs(m["start"]), _secs(m["end"]), m["text"]))
    return out


def check_disclaimers(ass_text: str, required: list[str], video_sec: float) -> list[str]:
    """Each required disclaimer must be its own timed event, on screen long enough to read,
    inside the video. A substring somewhere in the file is not enough."""
    problems, events = [], disclaimer_events(ass_text)
    for d in required:
        hits = [(s, e) for s, e, text in events if text == captions.esc(d)]
        if not hits:
            problems.append(f'required disclaimer missing: "{d}"')
            continue
        visible = max(min(e, video_sec) - max(s, 0.0) for s, e in hits)
        if visible < MIN_DISCLAIMER_SEC:
            problems.append(f'disclaimer on screen {max(visible, 0):.1f}s, needs {MIN_DISCLAIMER_SEC:.0f}s: "{d}"')
    return problems


def check_words(voice_words: list[dict], lines: list[dict] | None) -> list[str]:
    """The same rules the voice stage applies, re-checked on what the captions were built from:
    each line's timed words match its text, and timing runs forward with real durations."""
    if not voice_words:
        return ["no timed words: captions can't be checked against the voice"]
    problems = voice.timing_problems(voice_words)
    for i, ln in enumerate(lines or []):
        ws = [w for w in voice_words if w.get("line") == i]
        if not ws:
            problems.append(f"line {i} has no timed words: {ln['line'][:60]!r}")
        else:
            problems += voice.text_problems(ws, ln["line"])
            s, e = ln.get("start"), ln.get("end")
            if voice._num(s) and voice._num(e):
                try:
                    voice.check_within(ws, s, e - s, ln["line"])
                except ValueError as err:
                    problems.append(str(err))
    return problems


def check(final: Path, voice_words: list[dict], ass_text: str, disclaimers: list[str], expected_sec: float,
          lines: list[dict] | None = None) -> list[str]:
    """Returns problems; an empty list is a pass. `disclaimers` is the full required list:
    the brand's plus the script's (see pipeline.required_disclaimers). `lines` are the voice
    lines; with them, each line's timed words are checked against its text."""
    problems = check_words(voice_words, lines)
    info = render.probe(final)
    video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    if not video or (video["width"], video["height"]) != (render.W, render.H):
        problems.append(f"video must be {render.W}x{render.H}, got {video and (video['width'], video['height'])}")
    if not any(s["codec_type"] == "audio" for s in info["streams"]):
        problems.append("no audio track")
    dur = float(info["format"]["duration"])
    if abs(dur - expected_sec) > 2.0:
        problems.append(f"runs {dur:.1f}s, brief asked for {expected_sec}s")
    spoken_end = max((w["end"] for w in voice_words), default=0)
    if dur + 0.05 < spoken_end:
        problems.append(f"cuts off the voice: video {dur:.1f}s, voice ends {spoken_end:.1f}s")
    problems += check_disclaimers(ass_text, disclaimers, dur)
    return problems


def report(job_id: str, problems: list[str], lint_text: str) -> str:
    verdict = "PASS" if not problems else "FAIL"
    lines = [f"# QA {verdict}: {job_id}", "", "## File checks"]
    lines += [f"- ❌ {p}" for p in problems] or ["- ✅ 1080x1920, audio present, duration and disclaimers OK"]
    lines += ["", "## Script lint", "```", lint_text, "```", "",
              "## For the reviewer", "- Does the first second stop the scroll?",
              "- Does the creator look and sound like the persona?", "- Would you click the CTA?"]
    return "\n".join(lines) + "\n"
