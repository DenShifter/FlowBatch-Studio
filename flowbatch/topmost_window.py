"""Keep the FlowBatch Studio window above other applications (Windows).

The interface is a web page. To get a window that can be pinned, the program opens the page as an
app window (Chrome or Edge in `--app=` mode) and marks only the new window as topmost through the
Windows API. Other browser windows are not touched. On other systems, or when neither browser is
found, the page opens in the default browser exactly as before.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Callable, Iterable

APP_WINDOW_TITLE = "FlowBatch Studio"
DISCOVERY_SECONDS = 60.0  # after launch, pin new windows with the title; later only keep pinned ones on top
POLL_SECONDS = 1.0

_CHROMIUM_RELATIVE = (
    Path("Google") / "Chrome" / "Application" / "chrome.exe",
    Path("Microsoft") / "Edge" / "Application" / "msedge.exe",
)


def browser_candidates(environ: dict[str, str] | None = None) -> list[Path]:
    """Chrome first (the extension is normally installed there), then Edge. Only existing files are used."""
    env = os.environ if environ is None else environ
    roots = [env.get("LOCALAPPDATA"), env.get("ProgramFiles"), env.get("ProgramFiles(x86)")]
    candidates: list[Path] = []
    for relative in _CHROMIUM_RELATIVE:
        for root in roots:
            if root:
                candidates.append(Path(root) / relative)
    return candidates


def find_app_browser(candidates: Iterable[Path] | None = None) -> Path | None:
    if sys.platform != "win32":
        return None
    for path in (browser_candidates() if candidates is None else candidates):
        if path.is_file():
            return path
    return None


def title_matches(title: str, prefix: str = APP_WINDOW_TITLE) -> bool:
    return title.startswith(prefix)


def windows_to_pin(current: dict[int, str], baseline: set[int], pinned: set[int], *, discovering: bool) -> set[int]:
    """Which handles should be topmost now.

    `baseline` holds windows that already existed before launch: they are never pinned.
    During discovery every new matching window is pinned; afterwards only windows already pinned stay.
    """
    result = set(pinned & current.keys())
    if discovering:
        result |= {handle for handle, title in current.items() if handle not in baseline and title_matches(title)}
    return result


# ----- Windows API (ctypes); imported lazily so the module loads on any system -----

def _titled_windows() -> dict[int, str]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    found: dict[int, str] = {}

    def visit(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                found[int(hwnd)] = buffer.value
        return True

    user32.EnumWindows(callback_type(visit), 0)
    return found


def _set_topmost(handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    GWL_EXSTYLE, WS_EX_TOPMOST = -20, 0x00000008
    HWND_TOPMOST = ctypes.c_void_p(-1)
    SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
    if user32.GetWindowLongW(handle, GWL_EXSTYLE) & WS_EX_TOPMOST:
        return
    user32.SetWindowPos(handle, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


def _watch_and_pin(baseline: set[int], started: float, stop: threading.Event) -> None:
    pinned: set[int] = set()
    while not stop.is_set():
        try:
            current = _titled_windows()
            discovering = time.monotonic() - started < DISCOVERY_SECONDS
            pinned = windows_to_pin(current, baseline, pinned, discovering=discovering)
            for handle in pinned:
                _set_topmost(handle)
        except Exception:  # noqa: BLE001 - a daemon thread must survive a vanished window or an API hiccup
            pass  # a window vanished between the listing and the call; the next pass fixes it
        stop.wait(POLL_SECONDS)


def open_program_window(url: str, *, pin_on_top: bool = True, fallback: Callable[[str], object] = webbrowser.open) -> str:
    """Open the interface. Returns 'app-topmost', 'app' or 'browser' describing what happened."""
    if pin_on_top and sys.platform == "win32":
        browser = find_app_browser()
        if browser is not None:
            try:
                baseline = set(_titled_windows())
                subprocess.Popen([str(browser), f"--app={url}"], close_fds=True)
            except Exception:  # noqa: BLE001 - any launch problem falls back to the ordinary browser tab
                pass
            else:
                threading.Thread(
                    target=_watch_and_pin, args=(baseline, time.monotonic(), threading.Event()),
                    name="flowbatch-topmost", daemon=True,
                ).start()
                return "app-topmost"
    fallback(url)
    return "browser"
