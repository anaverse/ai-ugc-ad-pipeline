"""Runs one stage at a time. Each stage reads approved artifacts, writes its own, and stops
at in_review. Nothing cascades: a person approves before the next stage can start."""
from __future__ import annotations

import json
import shutil
import traceback
import urllib.request
from pathlib import Path

from . import captions, costs, providers, qa, render, script as scripts, timeline, voice
from .brand import Brand
from .job import Job, atomic_write, hold

ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "knowledge" / "ugc-ad-structure.md"


def _read(job: Job, name: str):
    return json.loads(job.path(name).read_text())


def _write(job: Job, name: str, data) -> None:
    atomic_write(job.path(name), json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def required_disclaimers(brand: Brand, script: dict) -> list[str]:
    """The brand's mandatory disclaimers always, plus any the script adds. The brand list
    never depends on the model remembering it."""
    out: list[str] = []
    for d in [*brand.disclaimers, *script.get("disclaimers", [])]:
        if d.strip() and d not in out:
            out.append(d)
    return out


def variant_lines(job: Job) -> list[dict]:
    """The approved hook and CTA, picked at script approval (defaults: hook_a, cta_a)."""
    st = job.brief["stages"]["script"]
    return scripts.assemble(_read(job, "script.json"), st.get("hook", "hook_a"), st.get("cta", "cta_a"))


# ── stages ──────────────────────────────────────────────────────────────────────────────

def stage_script(job: Job, brand: Brand, complete=None) -> str:
    complete = complete or providers.complete
    system, user = scripts.prompt(job.brief, brand, GUIDE.read_text())
    draft = scripts.parse(complete(system, user))
    report = scripts.lint(draft, brand, job.brief["duration_sec"])
    costs.log(job, "script", costs.PRICES["llm_call"], "draft")
    if not report.ok:
        # One repair pass with the exact failures. A second would mostly burn tokens.
        fix = f"{user}\n\nYour draft:\n{json.dumps(draft)}\n\nFix these and return the full JSON:\n{report.text()}"
        draft = scripts.parse(complete(system, fix))
        report = scripts.lint(draft, brand, job.brief["duration_sec"])
        costs.log(job, "script", costs.PRICES["llm_call"], "repair")
    _write(job, "script.json", draft)
    atomic_write(job.path("script.lint.txt"), report.text() + "\n")
    job.mark("script", "in_review" if report.ok else "failed", artifact="script.json")
    return report.text()


def stage_avatar(job: Job, brand: Brand) -> str:
    s = _read(job, "script.json")
    prompt = (f"Vertical 9:16 selfie-style photo, phone front camera, natural window light, "
              f"{job.brief['audience']['persona']}. {s.get('notes_for_avatar', '')}. "
              "Looking at the camera mid-sentence, relaxed, real skin texture, everyday room behind, "
              "no text, no logos.")
    providers.avatar(prompt, job.path("avatar.png"))
    costs.log(job, "avatar", costs.PRICES["avatar_image"])
    job.mark("avatar", "in_review", artifact="avatar.png", prompt=prompt)
    return "avatar.png"


def stage_voice(job: Job, brand: Brand) -> str:
    lines = variant_lines(job)
    voice_id = brand.voices.get(job.brief["audience"].get("voice", "default")) or brand.voices.get("default")
    if not voice_id:
        raise ValueError("No voice id: add [voices] default = \"...\" to the brand profile.")
    ff = render.ffmpeg_bin()
    work = job.path("voice")
    work.mkdir(exist_ok=True)
    all_words, parts, t, chars = [], [], 0.0, 0
    try:
        for i, ln in enumerate(lines):
            mp3, alignment = voice.tts(ln["line"], voice_id)
            p = work / f"line_{i:02d}.mp3"
            p.write_bytes(mp3)
            chars += len(ln["line"])   # billed even if the alignment turns out unusable
            voice.validate_alignment(alignment, ln["line"])
            ws = voice.chars_to_words(alignment, offset=t)
            for w in ws:
                w["line"] = i
            dur = float(render.probe(p)["format"]["duration"])
            voice.check_within(ws, t, dur, ln["line"])
            ln["start"], ln["end"] = round(t, 3), round(t + dur, 3)
            all_words += ws
            parts.append(str(p))
            t += dur + voice.GAP_SEC
    finally:
        # Log what ElevenLabs billed even when a line fails validation half way through.
        if chars:
            costs.log(job, "voice", chars / 1000 * costs.PRICES["tts_per_1k_chars"], f"{chars} chars")
    # Join the lines with short silences so each line keeps the timing measured above.
    gap = str(work / "gap.mp3")
    render.run(ff, ["-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", str(voice.GAP_SEC), "-q:a", "9", gap])
    seq = [x for p in parts for x in (p, gap)][:-1]
    (work / "concat.txt").write_text(render.concat_list(seq))
    render.run(ff, ["-y", "-f", "concat", "-safe", "0", "-i", str(work / "concat.txt"), "-ar", "44100", "-ac", "1",
                    "-c:a", "libmp3lame", "-b:a", "160k", str(job.path("voice.mp3"))])
    _write(job, "voice.json", {"lines": lines, "words": all_words})
    job.mark("voice", "in_review", artifact="voice.mp3")
    return f"voice.mp3, {t - voice.GAP_SEC:.1f}s"


def preflight_video(job: Job, confirmed: bool = False, probe=None):
    """Everything that can refuse the render, with no side effects. run() calls this before
    resetting any approvals, so asking for an estimate (no --yes) changes nothing on disk."""
    if not job.path("voice.mp3").exists():
        raise PermissionError("No voice.mp3: run and approve the voice stage first.")
    if job.path("voice.json").exists():
        # Timing that can't be captioned must stop the job here, not after the paid render.
        v = _read(job, "voice.json")
        bad = qa.check_words(v.get("words", []), v.get("lines"))
        if bad:
            raise PermissionError("voice.json timing is unusable: " + "; ".join(bad[:3]))
    g = costs.gate(job, probe)   # priced from the measured voice track, not the brief
    if g.over_budget:
        raise PermissionError(g.text())
    if not confirmed:
        # The only stage that needs an explicit go-ahead on the command line as well.
        raise PermissionError(g.text() + "\nRe-run with --yes to render.")
    return g


def stage_video(job: Job, brand: Brand, confirmed: bool = False, probe=None) -> str:
    g = preflight_video(job, confirmed, probe)
    providers.talking_head(job.path("avatar.png"), job.path("voice.mp3"), job.path("talking_head.mp4"))
    costs.log(job, "video", g.estimate, f"talking head, {g.seconds:.1f}s (estimate)")
    job.mark("video", "in_review", artifact="talking_head.mp4")
    return "talking_head.mp4"


def stage_broll(job: Job, brand: Brand) -> str:
    """Real product photos first: they show what the customer actually gets."""
    out = job.path("broll")
    out.mkdir(exist_ok=True)
    got = []
    for i, src in enumerate(job.brief["product"].get("images", [])):
        dest = out / f"product_{i:02d}{Path(src).suffix or '.jpg'}"
        if src.startswith("http"):
            with urllib.request.urlopen(src, timeout=60) as r:
                dest.write_bytes(r.read())
        else:
            shutil.copy(ROOT / src if not Path(src).is_absolute() else src, dest)
        got.append(str(dest))
    if not got:
        raise ValueError("No product images in the brief (product.images).")
    _write(job, "broll.json", {"images": got})
    job.mark("broll", "in_review", artifact="broll/")
    return f"{len(got)} product images"


def stage_stitch(job: Job, brand: Brand) -> str:
    v = _read(job, "voice.json")
    total = round(v["lines"][-1]["end"] + scripts.TAIL_SEC, 3)
    segs = timeline.segments(v["lines"], _read(job, "broll.json")["images"], total)
    s = _read(job, "script.json")
    ass = captions.build(v["words"], timeline.overlays(v["lines"], required_disclaimers(brand, s), total), brand.caption)
    _write(job, "timeline.json", {"total_sec": total, "segments": segs})
    render.stitch(job.dir, segs, str(job.path("talking_head.mp4")), str(job.path("voice.mp3")), ass,
                  job.brief.get("music"))
    job.mark("stitch", "in_review", artifact="final.mp4")
    return "final.mp4"


def stage_qa(job: Job, brand: Brand) -> str:
    v = _read(job, "voice.json")
    s = _read(job, "script.json")
    ass = job.path("stitch/captions.ass").read_text()
    problems = qa.check(job.path("final.mp4"), v["words"], ass, required_disclaimers(brand, s), job.brief["duration_sec"],
                        lines=v["lines"])
    lint_text = scripts.lint(s, brand, job.brief["duration_sec"]).text()
    atomic_write(job.path("qa.md"), qa.report(job.brief["job_id"], problems, lint_text))
    job.mark("qa", "in_review" if not problems else "failed", artifact="qa.md")
    return "QA PASS" if not problems else "QA FAIL:\n" + "\n".join(problems)


# Checks that may refuse a stage without changing anything. They run before begin_rerun.
PREFLIGHT = {"video": preflight_video}

STAGE_FUNCS = {"script": stage_script, "avatar": stage_avatar, "voice": stage_voice, "video": stage_video,
               "broll": stage_broll, "stitch": stage_stitch, "qa": stage_qa}


def run(job: Job, brand: Brand, stage: str, **kw) -> str:
    if stage not in STAGE_FUNCS:
        raise ValueError(f"No runner for '{stage}'.")
    if any(c in str(job.dir.resolve()) for c in "\r\n"):
        # ffmpeg's concat list can't hold it; fail before any paid stage, not after.
        raise ValueError(f"Job folder path contains a line break: {job.dir!r}")
    with hold(job.dir):
        # The whole run (budget check, paid call, ledger, approvals) is one locked unit.
        # Re-read the brief under the lock: a Job loaded earlier may predate another command.
        job.brief = Job.load(job.dir).brief
        return _run_locked(job, brand, stage, **kw)


def _run_locked(job: Job, brand: Brand, stage: str, **kw) -> str:
    job.ready_to_run(stage)
    if stage in PREFLIGHT:
        PREFLIGHT[stage](job, **kw)   # a refusal here leaves every approval as it was
    # Re-running a stage replaces its artifact, so its own approval and anything approved on
    # top of it must be looked at again. Clear them durably before any artifact is written.
    job.begin_rerun(stage)
    try:
        return STAGE_FUNCS[stage](job, brand, **kw)
    except PermissionError:
        raise
    except Exception as e:
        # Fail loud and resumable: the error is on disk next to the stage's other files.
        job.path(f"{stage}.error.json").write_text(json.dumps({"error": str(e), "trace": traceback.format_exc()}, indent=2))
        job.mark(stage, "failed", error=str(e))
        raise


def storyboard(script: dict, hook: str, cta: str, duration: float) -> str:
    """What the ad will look like, from estimated timing: no paid calls."""
    lines = scripts.assemble(script, hook, cta)
    voice.estimate_timing(lines)
    total = lines[-1]["end"] + scripts.TAIL_SEC
    out = [f"Storyboard {hook} + {cta}: ~{total:.1f}s (brief: {duration}s)", ""]
    for ln in lines:
        shot = "PRODUCT " if ln["shot"] == "product" else "CREATOR "
        out.append(f"{ln['start']:5.1f}s  {shot} {ln['part']:<14} {ln['line']}")
    return "\n".join(out)
