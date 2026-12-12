"""Offline demo: the full stitch and QA on the sample script, with no API keys.

Paid stages are replaced by labelled stand-ins: a moving placeholder where the talking head
goes, simple product cards, and silence timed at a natural speaking rate. Everything after
that (the edit, Ken Burns product shots, word-highlighted captions, cards, QA) is the real
pipeline code.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from . import brand as brands, render, script as scripts, voice
from .job import STAGES, Job, now
from .pipeline import ROOT, stage_qa, stage_stitch

FONT = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"


def _font() -> str:
    return f"fontfile='{FONT}'" if Path(FONT).exists() else "font='Sans'"


def product_cards(out_dir: Path) -> list[str]:
    """Two flat product shots. Real runs use the store's product photos."""
    ff = render.ffmpeg_bin()
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, (bg, label) in enumerate([("0x1E3A5F", "INSULATED BOTTLE 20oz"), ("0xD8E2EC", "COLD 24h  |  HOT 12h")]):
        p = out_dir / f"bottle-{i + 1}.png"
        ink = "white" if i == 0 else "0x1E3A5F"
        vf = ",".join([
            "drawbox=x=440:y=520:w=200:h=80:color=0x8A9BAE:t=fill",       # lid
            "drawbox=x=400:y=600:w=280:h=760:color=0xF2F5F8:t=fill",     # body
            "drawbox=x=400:y=880:w=280:h=140:color=0x2563EB:t=fill",     # band
            f"drawtext={_font()}:text='{label}':fontcolor={ink}:fontsize=54:x=(w-text_w)/2:y=1500",
        ])
        render.run(ff, ["-y", "-f", "lavfi", "-i", f"color=c={bg}:s=1080x1920", "-vf", vf, "-frames:v", "1", str(p)])
        paths.append(str(p.relative_to(ROOT)))
    return paths


def placeholder_head(out: Path, seconds: float) -> None:
    ff = render.ffmpeg_bin()
    vf = (f"drawtext={_font()}:text='CREATOR VIDEO':fontcolor=white@0.85:fontsize=72:x=(w-text_w)/2:y=760,"
          f"drawtext={_font()}:text='talking head renders here':fontcolor=white@0.7:fontsize=44:x=(w-text_w)/2:y=860")
    render.run(ff, ["-y", "-f", "lavfi", "-i", f"gradients=s=1080x1920:c0=0x3B2F63:c1=0x0F766E:speed=0.02:d={seconds + 1}",
                    "-vf", vf, "-r", "30", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)])


def silence(out: Path, seconds: float) -> None:
    render.run(render.ffmpeg_bin(), ["-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", f"{seconds:.2f}",
                                     "-c:a", "libmp3lame", "-q:a", "9", str(out)])


def run(out_root: Path, hook: str = "hook_a", cta: str = "cta_a") -> Path:
    brief = json.loads((ROOT / "sample/job/brief.json").read_text())
    job_dir = out_root / brief["job_id"]
    if job_dir.exists():
        shutil.rmtree(job_dir)
    job_dir.mkdir(parents=True)
    shutil.copy(ROOT / "sample/job/script.json", job_dir / "script.json")
    brief["stages"] = {s: {"status": "approved", "at": now(), "note": "demo stand-in"} for s in STAGES[:6]}
    brief["stages"]["script"].update(hook=hook, cta=cta)
    brief["stages"].update({"stitch": {"status": "pending"}, "qa": {"status": "pending"}})
    job = Job(job_dir, brief)
    job.save()

    b = brands.load(ROOT / "brands", brief["brand"])
    lines = scripts.assemble(json.loads((job_dir / "script.json").read_text()), hook, cta)
    words = voice.estimate_timing(lines)
    total = lines[-1]["end"] + scripts.TAIL_SEC
    (job_dir / "voice.json").write_text(json.dumps({"lines": lines, "words": words}, indent=2) + "\n")
    silence(job_dir / "voice.mp3", total)
    placeholder_head(job_dir / "talking_head.mp4", total)
    images = [str(ROOT / p) for p in brief["product"]["images"]]
    missing = [p for p in images if not Path(p).exists()]
    if missing:
        product_cards(ROOT / "sample/media")
    (job_dir / "broll.json").write_text(json.dumps({"images": images}, indent=2) + "\n")

    print(stage_stitch(job, b))
    print(stage_qa(job, b))
    return job_dir / "final.mp4"
