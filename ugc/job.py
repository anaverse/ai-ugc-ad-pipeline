"""A job is a folder. Its brief.json carries the contract every stage reads and writes.

State lives on disk, never in a process: any stage can be re-run, a crashed run resumes
where it stopped, and the folder is the audit trail of what was made and approved.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

STAGES = ["brief", "script", "avatar", "voice", "video", "broll", "stitch", "qa"]

# pending: not run yet · in_review: artifact written, waiting for a person
# approved: a person said yes · failed: the stage errored (see <stage>.error.json)
STATUSES = {"pending", "in_review", "approved", "failed"}

# Stages a person must approve before the next one may run. Cheap stages still need a
# human: a bad script costs nothing to redo now and a few dollars after the video render.
NEEDS_APPROVAL = set(STAGES)


class JobBusy(RuntimeError):
    """Another command holds this job's lock."""


# Locks this thread already holds, by job folder, so nested callers (the CLI, then
# pipeline.run, then costs.log) share one lock instead of blocking on themselves. It is
# per thread: another thread in the same process opens its own descriptor, and flock
# refuses it like it would refuse another process, so two threads never share a job.
_TLS = threading.local()


def _held() -> dict[str, int]:
    if not hasattr(_TLS, "held"):
        _TLS.held = {}
    return _TLS.held


@contextlib.contextmanager
def hold(job_dir: str | Path):
    """One command per job at a time, enforced. An exclusive, non-blocking flock on
    <job>/.lock is held for the whole command, so the budget check, the paid call, the
    ledger entry and every approval change happen as one unit. A second command on the same
    job fails at once with JobBusy instead of interleaving with the first."""
    key = os.path.realpath(job_dir)
    held = _held()
    if key in held:
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    fd = os.open(os.path.join(key, ".lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise JobBusy(f"job is busy: another command is running on {Path(key).name}. "
                          "Wait for it to finish, then try again.") from None
        held[key] = 1
        try:
            yield
        finally:
            del held[key]
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def atomic_write(path: str | Path, data: str | bytes) -> None:
    """Write to a temp file in the same folder, fsync, then rename over the target. A crash
    leaves either the old file or the new one, never a half-written one."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode() if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass
class Job:
    dir: Path
    brief: dict

    @classmethod
    def load(cls, job_dir: str | Path) -> "Job":
        d = Path(job_dir)
        return cls(d, json.loads((d / "brief.json").read_text()))

    @classmethod
    @contextlib.contextmanager
    def locked(cls, job_dir: str | Path):
        """Take the job's lock, then load its state from disk. Loading after the lock (never
        before) means a command can't act on, or save back, a brief another command changed."""
        with hold(job_dir):
            yield cls.load(job_dir)

    @classmethod
    def create(cls, jobs_dir: str | Path, brief: dict) -> "Job":
        from .costs import positive   # costs imports job, so import here
        positive("duration_sec", brief.get("duration_sec"))
        positive("budget_usd", brief.get("budget_usd"))
        d = Path(jobs_dir) / brief["job_id"]
        if (d / "brief.json").exists():
            raise FileExistsError(f"Job {brief['job_id']} already exists.")
        d.mkdir(parents=True, exist_ok=True)
        brief.setdefault("stages", {s: {"status": "pending"} for s in STAGES})
        brief["stages"]["brief"] = {"status": "in_review", "artifact": "brief.json", "at": now()}
        job = cls(d, brief)
        job.save()
        return job

    def save(self) -> None:
        atomic_write(self.dir / "brief.json", json.dumps(self.brief, indent=2, ensure_ascii=False) + "\n")

    def status(self, stage: str) -> str:
        return self.brief["stages"][stage]["status"]

    def next_stage(self) -> str | None:
        """The first stage that isn't approved. None when the job is done."""
        return next((s for s in STAGES if self.status(s) != "approved"), None)

    def ready_to_run(self, stage: str) -> None:
        """Raise unless every earlier stage is approved. No stage runs on unapproved input."""
        i = STAGES.index(stage)
        for prev in STAGES[:i]:
            if self.status(prev) != "approved":
                raise PermissionError(f"Can't run {stage}: {prev} is {self.status(prev)}, not approved.")

    def mark(self, stage: str, status: str, **extra) -> None:
        assert status in STATUSES, status
        self.brief["stages"][stage] = {**self.brief["stages"].get(stage, {}), "status": status, "at": now(), **extra}
        self.save()

    def approve(self, stage: str, note: str = "", **choices) -> None:
        if self.status(stage) != "in_review":
            raise ValueError(f"{stage} is {self.status(stage)}; only a stage in review can be approved.")
        self.mark(stage, "approved", note=note, **choices)

    def invalidate_after(self, stage: str) -> list[str]:
        """Reset every later stage that has moved past pending: it was built on the old
        version of `stage`, so its approval no longer means anything. Returns what was reset."""
        reset = []
        for s in STAGES[STAGES.index(stage) + 1:]:
            if self.status(s) != "pending":
                self.brief["stages"][s] = {"status": "pending", "reset_because": f"{stage} changed", "at": now()}
                reset.append(s)
        if reset:
            self.save()
        return reset

    def begin_rerun(self, stage: str) -> list[str]:
        """Call before a stage overwrites its artifact. Clears the stage's own status and every
        later one in a single durable save, so a crash mid-write can never leave a replaced
        artifact carrying the old approval. Returns the later stages that were reset."""
        reset = [s for s in STAGES[STAGES.index(stage) + 1:] if self.status(s) != "pending"]
        for s in reset:
            self.brief["stages"][s] = {"status": "pending", "reset_because": f"{stage} changed", "at": now()}
        if self.status(stage) != "pending" or reset:
            prev = self.status(stage)
            self.brief["stages"][stage] = {"status": "pending", "at": now(), "rerun_from": prev}
            self.save()
        return reset

    def reject(self, stage: str, note: str) -> None:
        """Send a stage back. Everything after it is reset too, since it was built on the old version.

        The brief has no generator: a person writes it. So a rejected brief goes back to
        in_review for that person to edit brief.json and approve again, rather than to a
        pending state nothing could ever run."""
        self.invalidate_after(stage)
        if stage == "brief":
            self.brief["stages"]["brief"] = {"status": "in_review", "artifact": "brief.json", "at": now(),
                                             "note": "rejected: edit brief.json, then approve"}
        else:
            self.brief["stages"][stage] = {"status": "pending", "at": now()}
        self.brief.setdefault("human_notes", []).append({"stage": stage, "note": note, "at": now()})
        self.save()

    def path(self, name: str) -> Path:
        return self.dir / name
