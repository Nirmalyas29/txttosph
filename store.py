"""Job store.

An in-memory implementation behind a tiny interface. Moving to Redis later means writing
another class with the same methods and swapping the instance created at the bottom.
"""
import os
import threading
import time
from typing import Optional

# Keys that must never be sent to the browser (server paths, internals).
_PRIVATE_KEYS = {"file", "srt_file", "input_paths", "cancel_requested"}


class InMemoryJobStore:
    def __init__(self, ttl_seconds: int):
        self._jobs: dict = {}
        self._lock = threading.RLock()
        self.ttl_seconds = ttl_seconds

    def create(self, job_id: str, **fields) -> dict:
        now = time.time()
        job = {
            "status": "queued",
            "stage": "Waiting in queue",
            "current": 0,
            "total": 0,
            "has_srt": False,
            "created_at": now,
            "updated_at": now,
            "cancel_requested": False,
        }
        job.update(fields)
        with self._lock:
            self._jobs[job_id] = job
        return job

    def update(self, job_id: str, **fields) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job.update(fields)
                job["updated_at"] = time.time()

    def get(self, job_id: str) -> Optional[dict]:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def exists(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._jobs

    def request_cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            job["cancel_requested"] = True
            return True

    def is_cancelled(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            return bool(job and job.get("cancel_requested"))

    def delete(self, job_id: str) -> Optional[dict]:
        with self._lock:
            return self._jobs.pop(job_id, None)

    def expired_ids(self) -> list:
        cutoff = time.time() - self.ttl_seconds
        with self._lock:
            return [
                jid
                for jid, job in self._jobs.items()
                if job["updated_at"] < cutoff and job["status"] in ("completed", "failed")
            ]

    def list_recent(self, limit: int = 20) -> list:
        with self._lock:
            items = sorted(self._jobs.items(), key=lambda kv: kv[1]["created_at"], reverse=True)
            return [public_view(jid, job) for jid, job in items[:limit]]


def public_view(job_id: str, job: dict) -> dict:
    """What the API exposes: no filesystem paths or internal flags."""
    view = {k: v for k, v in job.items() if k not in _PRIVATE_KEYS}
    view["job_id"] = job_id
    view["has_file"] = bool(job.get("file") and os.path.exists(job["file"]))
    return view


def remove_job_files(job: Optional[dict]) -> None:
    if not job:
        return
    paths = [job.get("file"), job.get("srt_file")] + list(job.get("input_paths") or [])
    for p in paths:
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass
