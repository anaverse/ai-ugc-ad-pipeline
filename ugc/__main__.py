"""CLI: python -m ugc <command>

  new <brand> <product>       create a job and its brief (then review brief.json)
  status <job>                where the job is, what it cost
  run <job> [stage] [--yes]   run the next stage (or a named one); --yes is required for video
  approve <job> <stage>       sign off a stage; for script, pick --hook/--cta
  reject <job> <stage> --note send a stage back; later stages reset
  storyboard <job>            the cut, from estimated timing; no paid calls
  lint <script.json>          check a script against the brand rules
  demo                        full stitch + QA offline with stand-in media
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from . import brand as brands, costs, pipeline, script as scripts
from .job import STAGES, Job, JobBusy, hold

ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ugc", description="AI UGC ad pipeline with human review at every stage.")
    ap.add_argument("--jobs", default=str(ROOT / "jobs"))
    ap.add_argument("--brands", default=str(ROOT / "brands"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("new"); p.add_argument("brand"); p.add_argument("product")
    p.add_argument("--angle", required=True); p.add_argument("--persona", required=True)
    p.add_argument("--awareness", default="problem_aware",
                   choices=["unaware", "problem_aware", "solution_aware", "product_aware", "most_aware"])
    p.add_argument("--format", default="talking_head"); p.add_argument("--duration", type=int, default=30)
    p.add_argument("--budget", type=float, default=10.0)
    p.add_argument("--blocks", default="problem,product_reveal,demo,objection,proof")
    for name in ("status", "storyboard"):
        p = sub.add_parser(name); p.add_argument("job")
    p = sub.add_parser("run"); p.add_argument("job"); p.add_argument("stage", nargs="?", choices=STAGES[1:])
    p.add_argument("--yes", action="store_true", help="confirm the paid video render")
    p = sub.add_parser("approve"); p.add_argument("job"); p.add_argument("stage", choices=STAGES)
    p.add_argument("--hook", default="hook_a"); p.add_argument("--cta", default="cta_a"); p.add_argument("--note", default="")
    p = sub.add_parser("reject"); p.add_argument("job"); p.add_argument("stage", choices=STAGES); p.add_argument("--note", required=True)
    p = sub.add_parser("lint"); p.add_argument("script"); p.add_argument("--brand", default="example")
    p.add_argument("--duration", type=int, default=30)
    p = sub.add_parser("demo"); p.add_argument("--hook", default="hook_a"); p.add_argument("--cta", default="cta_a")
    p.add_argument("--out", default=str(ROOT / "demo-run"))

    a = ap.parse_args(argv)
    job_path = lambda j: Path(j) if Path(j).exists() else Path(a.jobs) / j  # noqa: E731
    if a.cmd in ("run", "approve", "reject"):
        # Commands that change a job hold its lock from before they read it until they exit.
        with hold(job_path(a.job)):
            return _dispatch(a, ap, job_path)
    return _dispatch(a, ap, job_path)


def _dispatch(a, ap, job_path) -> int:

    if a.cmd == "new":
        products = json.loads((Path(a.brands) / a.brand / "products.json").read_text())
        if a.product not in products:
            ap.error(f"{a.product} not in brands/{a.brand}/products.json")
        brief = {
            "job_id": f"{date.today()}-{a.brand}-{a.product}",
            "brand": a.brand, "product": {"handle": a.product, **products[a.product]},
            "audience": {"persona": a.persona, "awareness": a.awareness},
            "angle": a.angle, "format": a.format, "duration_sec": a.duration,
            "selling_blocks": a.blocks.split(","), "budget_usd": a.budget,
        }
        job = Job.create(a.jobs, brief)
        print(f"Created {job.dir}. Review brief.json, then: python -m ugc approve {brief['job_id']} brief")

    elif a.cmd == "status":
        job = Job.load(job_path(a.job))
        for s in STAGES:
            print(f"  {s:<7} {job.status(s)}")
        print(f"spent ${costs.spent(job):.2f} of ${job.brief['budget_usd']:.2f}; next: {job.next_stage() or 'done'}")

    elif a.cmd == "run":
        job = Job.load(job_path(a.job))
        stage = a.stage or job.next_stage()
        if stage is None:
            print("Job is complete.")
            return 0
        if not a.stage and job.status(stage) == "in_review":
            print(f"{stage} is waiting for review. Approve or reject it first.")
            return 2
        if stage == "brief":
            print("The brief is written by `new`; review brief.json and approve it.")
            return 2
        b = brands.load(a.brands, job.brief["brand"])
        try:
            kw = {"confirmed": a.yes} if stage == "video" else {}
            print(pipeline.run(job, b, stage, **kw))
        except PermissionError as e:
            print(e)
            return 2
        print(f"{stage} is now {job.status(stage)}. Review it, then approve or reject.")

    elif a.cmd == "approve":
        job = Job.load(job_path(a.job))
        extra = {"hook": a.hook, "cta": a.cta} if a.stage == "script" else {}
        job.approve(a.stage, a.note, **extra)
        print(f"{a.stage} approved. Next: {job.next_stage() or 'done'}")

    elif a.cmd == "reject":
        job = Job.load(job_path(a.job))
        job.reject(a.stage, a.note)
        if a.stage == "brief":
            print("Brief sent back. Edit brief.json, then approve it again; later stages reset.")
        else:
            print(f"{a.stage} and everything after it reset. The note goes into the next draft.")

    elif a.cmd == "storyboard":
        job = Job.load(job_path(a.job))
        st = job.brief["stages"]["script"]
        s = json.loads(job.path("script.json").read_text())
        print(pipeline.storyboard(s, st.get("hook", "hook_a"), st.get("cta", "cta_a"), job.brief["duration_sec"]))
        print("\n" + costs.gate(job).text())

    elif a.cmd == "lint":
        r = scripts.lint(json.loads(Path(a.script).read_text()), brands.load(a.brands, a.brand), a.duration)
        print(r.text())
        return 0 if r.ok else 1

    elif a.cmd == "demo":
        from . import demo
        print(f"Wrote {demo.run(Path(a.out), a.hook, a.cta)}")
    return 0


def cli() -> int:
    try:
        return main()
    except (ValueError, FileExistsError, FileNotFoundError, JobBusy) as e:
        # Expected mistakes (wrong stage, missing file) get one line, not a traceback.
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(cli())
