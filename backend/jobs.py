"""In-process job runner for long operations (verify, backup, batch checks).

Requests must not block for minutes on a 5 GB repository, so these run in a
background thread and the UI polls /admin/api/jobs/<id>.
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timezone

MAX_JOBS = 80


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Job:
    def __init__(self, kind: str, target: str, total: int = 1, owner: str = ""):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.target = target
        self.owner = owner
        self.total = max(1, total)
        self.done = 0
        self.status = "running"
        self.message = ""
        self.started_at = _now()
        self.finished_at = ""
        self.result: dict | None = None
        self.error = ""

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "target": self.target,
            "status": self.status,
            "done": self.done,
            "total": self.total,
            "progress": round(self.done / self.total * 100, 1) if self.total else 0,
            "message": self.message,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "result": self.result,
            "error": self.error,
        }


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def _prune(self) -> None:
        if len(self._jobs) <= MAX_JOBS:
            return
        finished = [j for j in self._jobs.values() if j.status != "running"]
        finished.sort(key=lambda j: j.started_at)
        for job in finished[: max(0, len(self._jobs) - MAX_JOBS)]:
            self._jobs.pop(job.id, None)

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, limit: int = 20) -> list[dict]:
        with self._lock:
            items = sorted(self._jobs.values(), key=lambda j: j.started_at, reverse=True)
        return [job.as_dict() for job in items[:limit]]

    def running_for(self, kind: str, target: str) -> Job | None:
        with self._lock:
            for job in self._jobs.values():
                if job.kind == kind and job.target == target and job.status == "running":
                    return job
        return None

    def run(self, kind: str, target: str, work, total: int = 1, owner: str = "") -> Job:
        existing = self.running_for(kind, target)
        if existing:
            return existing
        job = Job(kind, target, total, owner)
        with self._lock:
            self._jobs[job.id] = job
            self._prune()

        def runner() -> None:
            try:
                job.result = work(job) or {}
                job.status = "ok"
            except Exception as exc:  # noqa: BLE001 - surfaced to the UI
                job.status = "error"
                job.error = str(exc)[:500]
            finally:
                job.done = job.total if job.status == "ok" else job.done
                job.finished_at = _now()
                job.message = "完成" if job.status == "ok" else "失败"

        threading.Thread(target=runner, name=f"job-{kind}", daemon=True).start()
        return job


JOBS = JobManager()
