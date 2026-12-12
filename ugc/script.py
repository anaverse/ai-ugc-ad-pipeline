"""Script stage: three hooks, one body in selling blocks, two CTAs. Then a deterministic lint.

The model writes; code checks the rules a brand can't afford to get wrong (banned words,
competitor swipes, missing hedges, a script too long for its slot) so the reviewer spends
their attention on whether the ad is any good.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .brand import Brand

BLOCKS = ["problem", "reframe", "product_reveal", "demo", "benefits", "objection", "proof", "urgency"]
WPM = 150  # natural UGC delivery; a 30-second ad holds roughly 65-75 spoken words

# Contrast framing reads as a swipe even without a name. Lead with what the brand does.
CONTRAST = re.compile(r"\bunlike\b|\bnot like (the|other)\b|\bthe others\b|\bmost (other )?\w+ (don'?t|aren'?t|can'?t)\b", re.I)
HYPE = re.compile(r"\bbuy now\b|\bact fast\b|\bonly \d+ left\b|\blast chance\b", re.I)

SCHEMA = """{
  "hooks": [{"id": "hook_a", "label": "...", "visual": "what the first 1-3 seconds show",
             "verbal": "the exact spoken line", "emotional_signal": "what the viewer feels"}],
  "body": [{"block": "problem|reframe|product_reveal|demo|benefits|objection|proof|urgency",
            "line": "the exact spoken line", "shot": "talking_head|product"}],
  "ctas": [{"id": "cta_a", "verbal": "spoken CTA", "on_screen": "short text overlay"}],
  "disclaimers": ["exact on-screen disclaimer text"],
  "notes_for_avatar": "one line on the creator's look and energy"
}"""


def prompt(brief: dict, brand: Brand, guide: str) -> tuple[str, str]:
    p = brief["product"]
    system = (
        f"You write short vertical UGC video ads for {brand.name} ({brand.domain}).\n"
        f"Voice: {brand.voice}\nAudience: {brand.audience}\n\n"
        f"Reference on structure:\n{guide}\n\n"
        "Rules:\n"
        "- Three hooks with different angles (pain question, surprising specific, pro tip, number, reframe). "
        "Every hook has a visual, a spoken line and an emotional signal.\n"
        "- Lead with the product's strengths. Never compare against or describe competitors, not even "
        "'unlike other...' or 'most X don't...'.\n"
        f"- Never use: {', '.join(brand.banned) or 'n/a'}.\n"
        + "".join(f"- If you say '{c}', the same line must also say '{h}'.\n" for c, h in brand.hedges.items())
        + f"- Soft CTA: 'shop <specific thing> at {brand.domain}', 3-6 words. No urgency tricks.\n"
        f"- Specific beats generic: name the product, numbers, the real use.\n"
        f"- About {WPM} words per minute: fit hook + body + CTA into {brief['duration_sec']} seconds.\n"
        f"- Body follows these blocks in order: {', '.join(brief['selling_blocks'])}.\n"
        + (f"- These disclaimers are added on screen automatically; don't repeat them: {'; '.join(brand.disclaimers)}.\n"
           if brand.disclaimers else "")
        + "- Add a disclaimer only for a specific claim that needs one (test conditions, results vary).\n\n"
        f"Return only JSON in this shape:\n{SCHEMA}"
    )
    user = (
        f"Product: {p['name']} ({p['price']}) {p.get('url', '')}\n"
        f"Benefits: {'; '.join(p['benefits'])}\nObjections: {'; '.join(p.get('objections', []))}\n"
        f"Persona: {brief['audience']['persona']} ({brief['audience']['awareness']})\n"
        f"Angle: {brief['angle']}\nFormat: {brief['format']}, {brief['duration_sec']} seconds"
    )
    if brief.get("human_notes"):
        user += "\n\nReviewer notes on earlier drafts:\n" + "\n".join(f"- {n['note']}" for n in brief["human_notes"])
    return system, user


def parse(text: str) -> dict:
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    return json.loads(t)


def assemble(script: dict, hook_id: str, cta_id: str) -> list[dict]:
    """The spoken lines of one variant, in order, each tagged with its shot."""
    hook = next(h for h in script["hooks"] if h["id"] == hook_id)
    cta = next(c for c in script["ctas"] if c["id"] == cta_id)
    return (
        [{"part": "hook", "line": hook["verbal"], "shot": "talking_head", "overlay": hook.get("label")}]
        + [{"part": b["block"], "line": b["line"], "shot": b["shot"]} for b in script["body"]]
        + [{"part": "cta", "line": cta["verbal"], "shot": "talking_head", "overlay": cta["on_screen"]}]
    )


GAP_SEC = 0.25   # pause between lines; the voice stage uses the same value
TAIL_SEC = 0.6   # a beat after the last word


def estimate_seconds(lines: list[dict]) -> float:
    n = sum(words(ln["line"]) for ln in lines)
    return n * 60 / WPM + GAP_SEC * (len(lines) - 1) + TAIL_SEC


def words(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9'’$%.-]+", text))


@dataclass
class Lint:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def text(self) -> str:
        head = "SCRIPT OK" if self.ok else "SCRIPT FAILS"
        return "\n".join([f"{head}: {len(self.errors)} error(s), {len(self.warnings)} warning(s)"]
                         + [f"  ERROR {e}" for e in self.errors] + [f"  WARN  {w}" for w in self.warnings])


def lint(script: dict, brand: Brand, duration_sec: float) -> Lint:
    r = Lint()
    if len(script.get("hooks", [])) != 3:
        r.errors.append(f"needs 3 hooks, has {len(script.get('hooks', []))}")
    for h in script.get("hooks", []):
        missing = [k for k in ("visual", "verbal", "emotional_signal") if not str(h.get(k, "")).strip()]
        if missing:
            r.errors.append(f"{h.get('id')}: hook missing {', '.join(missing)}")
    if len(script.get("ctas", [])) != 2:
        r.errors.append(f"needs 2 CTAs, has {len(script.get('ctas', []))}")
    for b in script.get("body", []):
        if b.get("block") not in BLOCKS:
            r.errors.append(f"unknown body block '{b.get('block')}'")
        if b.get("shot") not in ("talking_head", "product"):
            r.errors.append(f"body shot must be talking_head or product, got '{b.get('shot')}'")

    lines = [(h["id"], h.get("verbal", "")) for h in script.get("hooks", [])]
    lines += [(f"body {i + 1}", b.get("line", "")) for i, b in enumerate(script.get("body", []))]
    lines += [(c["id"], f'{c.get("verbal", "")} {c.get("on_screen", "")}') for c in script.get("ctas", [])]

    for where, text in lines:
        low = text.lower()
        for w in brand.banned:
            if re.search(rf"\b{re.escape(w)}\b", low):
                r.errors.append(f'{where}: banned word "{w}"')
        for c in brand.competitors:
            if c in low:
                r.errors.append(f'{where}: names a competitor ("{c}")')
        if m := CONTRAST.search(text):
            r.errors.append(f'{where}: contrast framing "{m.group(0)}"; state the strength directly')
        if m := HYPE.search(text):
            r.errors.append(f'{where}: pressure tactic "{m.group(0)}"')
        for claim, hedge in brand.hedges.items():
            if re.search(rf"\b{re.escape(claim)}\b", low) and hedge not in low:
                r.errors.append(f'{where}: "{claim}" needs "{hedge}" in the same line')

    for c in script.get("ctas", []):
        n = words(c.get("verbal", ""))
        if not 3 <= n <= 8:
            r.warnings.append(f"{c['id']}: CTA is {n} words; keep it short")

    # Check every hook x CTA combination fits the slot, since any of them may be rendered.
    # Same estimate as the storyboard: words at WPM plus a breath between lines.
    for h in script.get("hooks", []):
        for c in script.get("ctas", []):
            if not (h.get("id") and c.get("id")):
                continue
            secs = estimate_seconds(assemble(script, h["id"], c["id"]))
            if secs > duration_sec * 1.08:
                r.errors.append(f"{h['id']}+{c['id']}: runs ~{secs:.0f}s, slot is {duration_sec}s; cut words")
            elif secs < duration_sec * 0.7:
                r.warnings.append(f"{h['id']}+{c['id']}: runs ~{secs:.0f}s, thin for a {duration_sec}s slot")
    return r
