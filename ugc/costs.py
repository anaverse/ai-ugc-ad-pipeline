"""Cost ledger and the gate before the expensive stage.

Brief, script, avatar and voice cost cents, so people iterate on them freely. The
talking-head render costs dollars per variant, so it never starts without a person seeing
the estimate, and never if the estimate would break the job's budget.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

from .job import Job, atomic_write, hold, now

# Estimates in USD. Check your providers' current pricing and edit; the gate only needs
# to be in the right order of magnitude to stop a surprise.
PRICES = {
    "llm_call": 0.02,               # one script draft or QA pass
    "avatar_image": 0.05,           # one portrait
    "tts_per_1k_chars": 0.30,       # ElevenLabs, roughly
    "talking_head_per_sec": 0.16,   # OmniHuman via fal, 720p
}


def positive(name: str, value) -> float:
    """Reject zero, negative, NaN and infinite inputs: any of them can price a paid call at $0."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number, got {value!r}") from None
    if not math.isfinite(v) or v <= 0:
        raise ValueError(f"{name} must be a positive number, got {value!r}")
    return v


def estimate_video(seconds: float, submissions: int = 1) -> float:
    """Talking-head price for `submissions` provider calls of `seconds` of audio each."""
    if isinstance(submissions, bool) or not isinstance(submissions, int) or submissions < 1:
        raise ValueError(f"submissions must be a whole number of at least 1, got {submissions!r}")
    return round(positive("seconds", seconds) * submissions * PRICES["talking_head_per_sec"], 2)


def log(job: Job, stage: str, usd: float, detail: str = "") -> None:
    # Read-modify-write under the job lock (re-entrant when the command already holds it),
    # so two writers can never drop each other's entry.
    with hold(job.dir):
        path = job.path("cost.json")
        ledger = json.loads(path.read_text()) if path.exists() else {"entries": []}
        ledger["entries"].append({"stage": stage, "usd": round(usd, 4), "detail": detail, "at": now()})
        ledger["total_usd"] = round(sum(e["usd"] for e in ledger["entries"]), 4)
        atomic_write(path, json.dumps(ledger, indent=2) + "\n")


def spent(job: Job) -> float:
    path = job.path("cost.json")
    return json.loads(path.read_text()).get("total_usd", 0.0) if path.exists() else 0.0


@dataclass
class Gate:
    estimate: float
    spent: float
    budget: float
    seconds: float = 0.0
    basis: str = ""

    @property
    def over_budget(self) -> bool:
        return self.spent + self.estimate > self.budget

    def text(self) -> str:
        lines = [
            "═══ COST GATE ═══",
            f"Next: talking-head render   estimate ${self.estimate:.2f} ({self.seconds:.1f}s, {self.basis})",
            f"Spent so far ${self.spent:.2f}   budget ${self.budget:.2f}",
        ]
        if self.over_budget:
            lines.append("⛔ Over budget. Shorten the script or raise the budget.")
        return "\n".join(lines)


def audio_seconds(job: Job, probe=None) -> tuple[float, str]:
    """What the provider will actually be billed for: the approved voice track's length.
    Before the voice exists (storyboard), fall back to the brief's duration and say so."""
    if job.path("voice.mp3").exists():
        if probe is None:
            from .render import probe
        return float(probe(job.path("voice.mp3"))["format"]["duration"]), "measured voice track"
    return float(job.brief["duration_sec"]), "brief duration; re-check after the voice stage"


def gate(job: Job, probe=None) -> Gate:
    """One job renders one talking head: one provider submission of the full voice track.
    A second hook or CTA is a second job with its own gate."""
    secs, basis = audio_seconds(job, probe)
    budget = positive("budget_usd", job.brief["budget_usd"])
    return Gate(estimate_video(secs, 1), spent(job), budget, secs, basis)
