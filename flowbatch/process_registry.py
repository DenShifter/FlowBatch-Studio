"""Registry of child processes (FFmpeg, local voice workers) so that a shutdown can end them all.

os._exit() does not stop children on Windows: without this registry a render could leave ffmpeg.exe running
after FlowBatch Studio closes. Only the bookkeeping lives here; each caller registers its own Popen.
"""

from __future__ import annotations

import subprocess
import threading

_LOCK = threading.Lock()
_PROCESSES: set[subprocess.Popen] = set()


def register(process: subprocess.Popen) -> subprocess.Popen:
    with _LOCK:
        _PROCESSES.add(process)
    return process


def unregister(process: subprocess.Popen) -> None:
    with _LOCK:
        _PROCESSES.discard(process)


def active() -> list[subprocess.Popen]:
    with _LOCK:
        return [process for process in _PROCESSES if process.poll() is None]


def terminate_all(timeout: float = 4.0) -> int:
    """Stop every registered child that is still running. Returns how many were stopped."""
    stopped = 0
    for process in active():
        try:
            process.terminate()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=timeout)
            stopped += 1
        except OSError:
            pass
        finally:
            unregister(process)
    return stopped
