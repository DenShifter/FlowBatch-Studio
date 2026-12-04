from __future__ import annotations

import asyncio
import threading

from flowbatch import browser


def test_launch_uses_installed_browser_and_keeps_sandbox(monkeypatch, tmp_path):
    class Context:
        pass

    class Chromium:
        def __init__(self):
            self.options = None

        async def launch_persistent_context(self, **options):
            self.options = options
            return Context()

    class Manager:
        def __init__(self):
            self.chromium = Chromium()

        async def stop(self):
            pass

    manager = Manager()

    class Starter:
        async def start(self):
            return manager

    monkeypatch.setattr(browser, "_load_playwright", lambda: (lambda: Starter()))
    monkeypatch.setenv("FLOWBATCH_BROWSER", "chrome")

    returned_manager, context = asyncio.run(browser._launch_context(tmp_path / "browser-profile"))
    assert returned_manager is manager
    assert isinstance(context, Context)
    assert manager.chromium.options["channel"] == "chrome"
    assert manager.chromium.options["ignore_default_args"] == ["--no-sandbox"]
    assert (tmp_path / "browser-profile" / "chrome").is_dir()


def test_closing_manual_sign_in_window_releases_browser_lock(monkeypatch, tmp_path):
    class Page:
        closed = False

        async def goto(self, url, **kwargs):
            self.url = url

        def is_closed(self):
            return True

    class Context:
        def __init__(self):
            self.pages = [Page()]
            self.closed = False

        async def close(self):
            self.closed = True

    class Manager:
        def __init__(self):
            self.stopped = False

        async def stop(self):
            self.stopped = True

    manager, context = Manager(), Context()

    async def fake_launch(profile_dir, minimized=False):
        return manager, context

    monkeypatch.setattr(browser, "_launch_context", fake_launch)
    logs = []
    asyncio.run(
        browser._sign_in_window(
            tmp_path / "profile",
            "flow",
            threading.Event(),
            ready_callback=None,
            log=logs.append,
        )
    )

    assert context.closed and manager.stopped
    assert any("можно открыть снова" in item for item in logs)
    assert browser._BROWSER_LOCK.acquire(blocking=False)
    browser._BROWSER_LOCK.release()
