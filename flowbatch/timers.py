"""Activity timers for image generation, voice generation and montage.

A timer counts only time while work is actually running. It starts from zero when a new
run begins and freezes while the queue is queued, held, stopped or finished.
Observations come from the queue snapshots, so the resolution is the polling interval.
"""

from __future__ import annotations

import time

# Statuses after which the next "queued"/"running" begins a fresh run from zero.
FRESH_STATUSES = frozenset({"idle", "done", "done_with_errors"})
# Only "running" consumes time; "queued" means waiting for the browser extension.
ACTIVE_STATUSES = frozenset({"running"})
# Statuses for which an ETA is meaningful.
ETA_STATUSES = frozenset({"running", "error_hold"})
# Longest gap between two observations that still counts as work. Snapshots arrive every ~1.6 s
# while the page or extension is open; a longer silence means nobody was watching, so it is not counted.
MAX_GAP_S = 5.0


class ActivityTimer:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.status = "idle"
        self.active_ms = 0.0
        self.resume_at: float | None = None
        self.last_seen: float | None = None
        self.done = 0
        self.total = 0
        self.run_key: str | None = None

    def observe(self, status: str, done: int, total: int, run_key: str | None = None, now: float | None = None) -> dict:
        now = time.monotonic() if now is None else now
        status = str(status or "idle")
        if run_key is not None and run_key != self.run_key:
            self.reset()
            self.run_key = run_key
        elif run_key is None and status in {"queued", "running"} and self.status in FRESH_STATUSES:
            self.reset()
        # Close the open active period. If the queue has stopped since the last poll, the stop
        # time is unknown, so credit only up to the last observation that still saw it running.
        if self.resume_at is not None:
            if status in ACTIVE_STATUSES:
                end = now if self.last_seen is None else min(now, self.last_seen + MAX_GAP_S)
            else:
                end = self.last_seen if self.last_seen is not None else now
            self.active_ms += max(0.0, end - self.resume_at) * 1000.0
            self.resume_at = None
        if status in ACTIVE_STATUSES:
            self.resume_at = now
        self.last_seen = now
        self.status = status
        self.done = max(0, int(done))
        self.total = max(0, int(total))
        return self.snapshot(now)

    def snapshot(self, now: float | None = None) -> dict:
        now = time.monotonic() if now is None else now
        elapsed = self.active_ms + (max(0.0, now - self.resume_at) * 1000.0 if self.resume_at is not None else 0.0)
        remaining = max(0, self.total - self.done)
        average = elapsed / self.done if self.done else None
        if self.total and remaining == 0 and self.done:
            eta = 0.0
        elif average is not None and remaining and self.status in ETA_STATUSES:
            eta = average * remaining
        else:
            eta = None
        return {
            "status": self.status,
            "active": self.resume_at is not None,
            "elapsed_ms": round(elapsed),
            "done": self.done,
            "total": self.total,
            "average_ms": round(average) if average is not None else None,
            "eta_ms": round(eta) if eta is not None else None,
        }
