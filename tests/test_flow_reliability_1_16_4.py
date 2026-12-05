"""Tests for v1.16.4 reliable Google Flow batch image generation launch."""
from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest

from flowbatch import browser
from flowbatch.models import SceneSpec
from flowbatch.web_server import WebState


class _FakeLocator:
    def __init__(self, items: list["_FakeElement"] | None = None):
        self._items = list(items or [])

    async def count(self) -> int:
        return len(self._items)

    def nth(self, idx: int) -> "_FakeElement":
        return self._items[idx]

    @property
    def first(self) -> "_FakeElement":
        return self._items[0]

    def filter(self, **_kwargs) -> "_FakeLocator":
        return self

    async def inner_text(self, timeout: int = 1000) -> str:
        return " ".join(el.text for el in self._items)


class _FakeElement:
    def __init__(
        self,
        *,
        visible: bool = True,
        enabled: bool = True,
        aria_disabled: str | None = None,
        text: str = "",
        value: str = "",
        box: dict | None = None,
        on_click=None,
    ):
        self.visible = visible
        self.enabled = enabled
        self.aria_disabled = aria_disabled
        self.text = text
        self.value = value
        self.box = box or {"x": 100, "y": 100, "width": 80, "height": 36}
        self.scrolled = 0
        self.clicks = 0
        self.fills: list[str] = []
        self._on_click = on_click

    async def is_visible(self) -> bool:
        return self.visible

    async def is_enabled(self) -> bool:
        return self.enabled

    async def get_attribute(self, name: str):
        if name == "aria-disabled":
            return self.aria_disabled
        if name == "contenteditable":
            return None
        return None

    async def bounding_box(self):
        return self.box if self.visible else None

    async def scroll_into_view_if_needed(self, timeout: int = 5000):
        self.scrolled += 1

    async def click(self, timeout: int = 5000):
        self.clicks += 1
        if self._on_click:
            self._on_click(self)

    async def fill(self, text: str, timeout: int = 5000):
        self.value = text
        self.fills.append(text)

    async def inner_text(self, timeout: int = 500) -> str:
        return self.text

    async def evaluate(self, expr: str):
        if "HTMLInputElement" in expr:
            return self.value
        return self.text

    def locator(self, _sel: str) -> _FakeLocator:
        return _FakeLocator([])


class _FakePage:
    def __init__(self, field: _FakeElement, button: _FakeElement):
        self.field = field
        self.button = button
        self.modals: list[_FakeElement] = []
        self.spinners: list[_FakeElement] = []
        self.statuses: list[_FakeElement] = []
        self.waits: list[int] = []
        self.url = "https://labs.google/fx/tools/flow"
        self.images: list[dict] = []

    async def wait_for_timeout(self, ms: int):
        self.waits.append(ms)

    def locator(self, selector: str) -> _FakeLocator:
        if "dialog" in selector:
            return _FakeLocator(self.modals)
        if "progressbar" in selector:
            return _FakeLocator(self.spinners)
        if "role='status'" in selector:
            return _FakeLocator(self.statuses)
        if selector == "body":
            return _FakeLocator([_FakeElement(text="Google Flow Studio")])
        return _FakeLocator([])

    async def screenshot(self, path: str, full_page: bool = False, timeout: int = 8000):
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nfake")

    async def content(self) -> str:
        return "<html><body><div>Flow composer snapshot</div></body></html>"


def test_playwright_flow_retries_ignored_click_and_confirms_start(monkeypatch):
    field = _FakeElement(box={"x": 100, "y": 200, "width": 500, "height": 60})
    click_count = {"n": 0}

    def handle_submit_click(btn: _FakeElement):
        click_count["n"] += 1
        if click_count["n"] == 1:
            # Simulate Flow ignoring the 1st click: prompt stays in field, button stays enabled, no spinner
            return
        # On 2nd attempt Flow accepts submission: disables button and shows spinner
        btn.enabled = False
        page.spinners = [_FakeElement(visible=True, text="Generating...")]

    button = _FakeElement(
        text="Generate image",
        box={"x": 520, "y": 210, "width": 70, "height": 36},
        on_click=handle_submit_click,
    )
    page = _FakePage(field, button)

    async def fake_find_input(_page, _purpose):
        return field

    async def fake_find_btn(_page, _field, _purpose, *, require_enabled: bool = True):
        if require_enabled and not button.enabled:
            return None, ""
        return button, "Generate image"

    async def fake_snapshots(_page):
        return list(page.images)

    monkeypatch.setattr(browser, "_find_text_input", fake_find_input)
    monkeypatch.setattr(browser, "_find_submit_button", fake_find_btn)
    monkeypatch.setattr(browser, "_image_snapshots", fake_snapshots)

    logs: list[str] = []

    async def run():
        # Force confirm window short so attempt 1 times out fast in unit test
        return await browser._launch_flow_scene_with_retries(
            page,
            1,
            "Cinematic sunrise over mountains",
            set(),
            max_retries=3,
            settle_ms=10,
            start_confirm_sec=2.0,
            log=logs.append,
        )

    started, signal = asyncio.run(run())
    assert started is True
    assert "disabled" in signal or "прогресса" in signal
    assert click_count["n"] == 2
    assert button.scrolled >= 2
    assert len(field.fills) >= 2
    assert any("попытка запуска 1/3" in m for m in logs)
    assert any("попытка запуска 2/3" in m for m in logs)
    assert any("старт подтверждён" in m for m in logs)


def test_playwright_flow_batch_saves_diagnostics_and_continues_when_one_scene_never_starts(tmp_path, monkeypatch):
    scenes = [
        SceneSpec(number=1, start_sec=0.0, end_sec=5.0, duration_sec=5.0, prompt="Broken scene", narration="one"),
        SceneSpec(number=2, start_sec=5.0, end_sec=10.0, duration_sec=5.0, prompt="Working scene", narration="two"),
    ]
    field = _FakeElement(box={"x": 100, "y": 200, "width": 500, "height": 60})
    button = _FakeElement(text="Generate", box={"x": 520, "y": 210, "width": 70, "height": 36})
    page = _FakePage(field, button)

    def on_click(_btn: _FakeElement):
        if field.value == "Working scene":
            page.images = [{"src": "https://flow.example/2.png", "w": 1024, "h": 1024, "i": 1}]

    button._on_click = on_click

    async def fake_new_task_page(_profile_dir, _url, _headed, _log):
        return "mgr", "ctx", page

    async def fake_close_task_page(_mgr, _ctx):
        return None

    async def fake_find_input(_page, _purpose):
        return field

    async def fake_find_btn(_page, _field, _purpose, *, require_enabled: bool = True):
        return button, "Generate"

    async def fake_snapshots(_page):
        return list(page.images)

    async def fake_download(_page, _ctx, _src):
        return b"\x89PNG\r\n\x1a\nvalid-image-bytes", "image/png"

    monkeypatch.setattr(browser, "_new_task_page", fake_new_task_page)
    monkeypatch.setattr(browser, "_close_task_page", fake_close_task_page)
    monkeypatch.setattr(browser, "_find_text_input", fake_find_input)
    monkeypatch.setattr(browser, "_find_submit_button", fake_find_btn)
    monkeypatch.setattr(browser, "_image_snapshots", fake_snapshots)
    monkeypatch.setattr(browser, "_download_page_asset", fake_download)

    out_dir = tmp_path / "images_flow"
    diag_dir = tmp_path / "flow_diagnostics"
    logs: list[str] = []

    created = browser.generate_flow_images(
        scenes,
        out_dir,
        tmp_path / "profile",
        log=logs.append,
        scene_pause_sec=0.2,
        max_submit_retries=2,
        start_confirm_sec=2.0,
        diagnostics_dir=diag_dir,
    )

    # Scene 2 succeeded even though Scene 1 failed both initial and requeued passes!
    assert [p.name for p in created] == ["002.png"]
    diag_files = sorted(p.name for p in diag_dir.iterdir())
    assert any(name.startswith("scene_001_launch_failed_") and name.endswith(".png") for name in diag_files)
    assert any(name.startswith("scene_001_launch_failed_") and name.endswith(".html") for name in diag_files)
    assert any("поставлена в конец очереди" in m for m in logs)
    assert any("сохранено 002.png" in m for m in logs)


def test_web_server_flow_pacing_pause_and_diagnostics(tmp_path):
    state = WebState(tmp_path / "data")
    master = (
        "SCENE 001 | 00:00–00:05 | 5 sec\nPROMPT: First prompt.\n"
        "SCENE 002 | 00:05–00:10 | 5 sec\nPROMPT: Second prompt.\n"
    )
    state.save_upload("master", "master.txt", master.encode("utf-8"))

    snap = state.start_flow_queue({"scene_pause_sec": 2.5})
    assert snap["scene_pause_seconds"] == pytest.approx(2.5)

    first = state.next_flow_prompt()
    assert first["state"] == "prompt" and first["number"] == 1
    # Sequential guard: while scene 1 holds lease, next_flow_prompt returns busy
    assert state.next_flow_prompt()["state"] == "busy"

    # Save valid image for scene 1 and complete it
    png_1x1 = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="
    )
    state.save_flow_image(1, png_1x1, "image/png", first["lease_id"])
    state.report_flow_result(1, "done", lease_id=first["lease_id"])

    # Immediately after scene 1 completes, pacing pause prevents back-to-back click race
    pacing = state.next_flow_prompt()
    assert pacing["state"] == "pacing"
    assert pacing["next_number"] == 2

    # Advance pause timer and verify scene 2 dispatches cleanly
    state.flow_pause_until = 0.0
    second = state.next_flow_prompt()
    assert second["state"] == "prompt" and second["number"] == 2

    # Diagnostic save writes both screenshot and HTML snapshot
    data_url = "data:image/png;base64," + base64.b64encode(png_1x1).decode("ascii")
    diag = state.save_flow_diagnostic(
        2,
        "launch_failed",
        reason="Click ignored",
        screenshot_data_url=data_url,
        dom_summary="<div>composer</div>",
        page_url="https://labs.google/fx/tools/flow",
    )
    assert len(diag["saved"]) == 2
    diag_folder = Path(diag["folder"])
    assert any(p.suffix == ".png" for p in diag_folder.iterdir())
    assert any(p.suffix == ".html" for p in diag_folder.iterdir())


def test_chrome_extension_flow_reliability_contract():
    root = Path(__file__).resolve().parents[1]
    content = (root / "chrome_extension" / "content.js").read_text(encoding="utf-8")
    worker = (root / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")

    assert "function blockingOverlayReason()" in content
    assert "if (flowActivityVisible())" in content
    assert "err.clickIgnored = Boolean(" in content
    assert "error?.clickIgnored" in content
    assert "await saveFlowDiagnostic(" in content
    assert 'next.state === "pacing"' in content
    assert '"FLOW_DIAGNOSTIC"' in worker and '"/api/flow/diagnostic"' in worker
    assert '"FLOW_LOG"' in worker and '"/api/flow/log"' in worker
