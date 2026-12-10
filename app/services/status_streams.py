"""Bound administrator status streams while reserving normal request capacity."""

import os
import threading

# Each process reserves at least two request threads for ordinary requests.
# Small deployments use the existing JSON fallback instead of holding streams.
_slots = threading.BoundedSemaphore(
    max(0, min(2, int(os.getenv("GUNICORN_THREADS", "4")) - 2))
)


def acquire():
    if not _slots.acquire(blocking=False):
        return None
    released = False
    release_lock = threading.Lock()

    def release():
        nonlocal released
        with release_lock:
            if not released:
                released = True
                _slots.release()

    return release
