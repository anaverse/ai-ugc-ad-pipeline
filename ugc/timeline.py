"""The edit: which shot is on screen when, derived from the script and the voice timing.

Lines marked "product" cut to product footage for exactly as long as that line is spoken;
everything else stays on the talking head. Cuts land between lines, never mid-word.
"""
from __future__ import annotations


def segments(lines: list[dict], product_images: list[str], total: float) -> list[dict]:
    """lines need start/end (seconds). Returns contiguous segments covering 0..total."""
    segs: list[dict] = []
    img_i = 0
    for i, ln in enumerate(lines):
        start = 0.0 if i == 0 else segs[-1]["end"]
        end = total if i == len(lines) - 1 else lines[i + 1]["start"]
        if ln["shot"] == "product" and product_images:
            src = {"kind": "product", "image": product_images[img_i % len(product_images)]}
            img_i += 1
        else:
            src = {"kind": "talking_head"}
        # Merge back-to-back talking-head lines into one segment: fewer cuts, smoother lip-sync.
        if segs and src["kind"] == "talking_head" and segs[-1]["kind"] == "talking_head":
            segs[-1]["end"] = round(end, 3)
        else:
            segs.append({**src, "start": round(start, 3), "end": round(end, 3)})
    return segs


def overlays(lines: list[dict], disclaimers: list[str], total: float) -> list[dict]:
    """Hook card over the hook line, CTA card over the CTA, disclaimers over the last seconds."""
    out = []
    for ln in lines:
        if ln["part"] == "hook" and ln.get("overlay"):
            out.append({"kind": "hook", "text": ln["overlay"], "start": ln["start"], "end": min(ln["end"], ln["start"] + 2.5)})
        if ln["part"] == "cta" and ln.get("overlay"):
            out.append({"kind": "cta", "text": ln["overlay"], "start": ln["start"], "end": total})
    for d in disclaimers:
        out.append({"kind": "disclaimer", "text": d, "start": max(0.0, total - 3.0), "end": total})
    return out
