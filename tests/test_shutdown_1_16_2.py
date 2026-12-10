"""1.16.2: the «Выйти» button, POST /api/shutdown, child-process cleanup, launcher auto-exit, build_exe.bat checks."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from flowbatch import launcher, process_registry, web_server
from flowbatch.ffmpeg import run_command
from flowbatch.web_server import FlowBatchHandler, WebState

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- HTTP helpers

def _serve(state: WebState):
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _post_shutdown(base: str, *, headers: dict | None = None, body: dict | None = None) -> tuple[int, dict]:
    request = Request(
        f"{base}/api/shutdown",
        data=json.dumps(body or {}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


ACTION = {"X-FlowBatch-Action": "shutdown"}


@pytest.fixture
def exits(monkeypatch):
    """Record os._exit calls instead of ending the test process."""
    calls: list[int] = []
    monkeypatch.setattr(web_server.os, "_exit", lambda code: calls.append(code))
    return calls


@pytest.fixture
def server_state(tmp_path):
    state = WebState(tmp_path / "workspace")
    stopped: list[bool] = []
    state.shutdown_studio = lambda wait_seconds=8.0: stopped.append(True) or {"pipeline": "ok"}  # type: ignore[assignment]
    state._shutdown_stopped = stopped  # type: ignore[attr-defined]
    return state


# ---------------------------------------------------------------- POST /api/shutdown

def test_shutdown_is_refused_without_the_custom_header(server_state, exits):
    server, base = _serve(server_state)
    try:
        status, payload = _post_shutdown(base)
    finally:
        server.shutdown()
        server.server_close()
    assert status == 403 and payload["ok"] is False
    assert server_state._shutdown_stopped == []
    time.sleep(0.5)
    assert exits == []


def test_shutdown_is_refused_for_a_foreign_origin(server_state, exits):
    server, base = _serve(server_state)
    try:
        status, payload = _post_shutdown(base, headers={**ACTION, "Origin": "http://evil.example"})
    finally:
        server.shutdown()
        server.server_close()
    assert status == 403 and payload["ok"] is False
    assert server_state._shutdown_stopped == []


def test_shutdown_with_busy_work_only_reports_until_confirmed(server_state, exits):
    server_state.flow_status = "running"
    server, base = _serve(server_state)
    try:
        status, payload = _post_shutdown(base, headers=ACTION, body={})
        assert status == 200
        assert payload["ok"] is False and payload["needs_confirmation"] is True
        assert "очередь Google Flow" in payload["busy"]
        assert server_state._shutdown_stopped == []  # nothing was stopped yet
        time.sleep(0.5)
        assert exits == []

        status, payload = _post_shutdown(base, headers=ACTION, body={"confirm": True})
    finally:
        server.shutdown()
        server.server_close()
    assert status == 200 and payload["ok"] is True
    assert server_state._shutdown_stopped == [True]
    time.sleep(0.8)
    assert exits == [0]  # the process ends about 300 ms after the answer


def test_idle_shutdown_needs_no_confirmation_and_ends_the_process(server_state, exits):
    server, base = _serve(server_state)
    try:
        status, payload = _post_shutdown(base, headers=ACTION, body={})
    finally:
        server.shutdown()
        server.server_close()
    assert status == 200 and payload == {"ok": True, "stopped": {"pipeline": "ok"}}
    time.sleep(0.8)
    assert exits == [0]


def test_shutdown_blockers_follow_the_real_work(server_state):
    assert server_state.shutdown_blockers() == []
    server_state.pipeline.status = "running"
    server_state.voice_status = "running"
    server_state.local_voice._set(state="running")
    names = server_state.shutdown_blockers()
    assert "автоматический режим" in names
    assert "очередь Google AI Studio" in names
    assert "локальная озвучка Chatterbox" in names


def test_shutdown_studio_goes_on_when_one_step_fails(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")

    def broken() -> dict:
        raise RuntimeError("boom")

    monkeypatch.setattr(state, "stop_flow_queue", broken)
    report = state.shutdown_studio(wait_seconds=0.5)
    assert report["flow_queue"].startswith("ошибка")
    # the steps after the failing one still ran
    assert report["voice_queue"] == "ok"
    assert report["chatterbox"] == "ok"
    assert report["ffmpeg"] == "ok"


# ---------------------------------------------------------------- child processes

def test_registry_terminates_registered_children():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    process_registry.register(child)
    try:
        assert child in process_registry.active()
        assert process_registry.terminate_all(timeout=5) >= 1
        assert child.poll() is not None
        assert child not in process_registry.active()
    finally:
        if child.poll() is None:
            child.kill()


def test_ffmpeg_runner_registers_its_process_while_running_and_cleans_up():
    before = set(process_registry._PROCESSES)  # noqa: SLF001 - the test checks the bookkeeping itself
    seen_while_running: list[int] = []
    script = "import time; print('line one', flush=True); time.sleep(0.3); print('line two', flush=True)"
    output = run_command(
        [sys.executable, "-c", script],
        log=lambda line: seen_while_running.append(len(process_registry.active())),
        timeout=30,
    )
    assert "line two" in output
    assert seen_while_running and seen_while_running[0] >= 1
    assert set(process_registry._PROCESSES) == before  # noqa: SLF001


# ---------------------------------------------------------------- launcher auto-exit

def test_launcher_ends_when_the_server_exits_on_its_own(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "start_server", lambda root: subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.exit(3)"]))
    monkeypatch.setattr(launcher, "wait_for_studio", lambda *args, **kwargs: None)
    exits: list[int] = []
    controller = launcher.StudioController(tmp_path, on_exit=exits.append)
    controller.start()
    deadline = time.monotonic() + 10
    while not exits and time.monotonic() < deadline:
        time.sleep(0.05)
    assert exits == [3]


def test_launcher_does_not_report_when_it_stopped_the_server(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "start_server", lambda root: subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"]))
    monkeypatch.setattr(launcher, "wait_for_studio", lambda *args, **kwargs: 8765)
    exits: list[int] = []
    controller = launcher.StudioController(tmp_path, on_exit=exits.append)
    controller.start()
    controller.stop()
    time.sleep(0.5)
    assert exits == []


# ---------------------------------------------------------------- build_exe.bat

def bat_problems(text: str) -> list[str]:
    """Checks that catch the two build errors of 1.16.1 without running cmd.exe:
    unbalanced parentheses in blocks, parentheses inside echo lines, and goto targets that do not exist."""
    problems: list[str] = []
    labels = set()
    gotos = []
    depth = 0
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        lower = line.lower()
        if not line or lower.startswith("rem ") or lower == "rem" or line.startswith("::"):
            continue
        if line.startswith(":"):
            labels.add(line[1:].split()[0].lower())
            continue
        code = re.sub(r'"[^"]*"', '""', line)  # quoted text does not count
        for match in re.finditer(r"goto\s+:?(\w+)", code, re.I):
            gotos.append((number, match.group(1).lower()))
        if lower.startswith("echo") and depth > 0 and re.search(r"[()]", code):
            problems.append(f"line {number}: parenthesis inside an echo within a block: {line}")
        if lower.startswith("echo"):
            continue
        depth += code.count("(") - code.count(")")
        if depth < 0:
            problems.append(f"line {number}: unexpected ')'")
            depth = 0
    if depth != 0:
        problems.append(f"unclosed block at the end: depth {depth}")
    for number, target in gotos:
        if target not in labels and target != "eof":
            problems.append(f"line {number}: goto :{target} has no label")
    return problems


def test_build_exe_bat_has_no_syntax_problems_we_can_detect():
    text = (ROOT / "build_exe.bat").read_text(encoding="ascii")
    assert bat_problems(text) == []


def test_bat_checker_flags_the_parenthesis_that_broke_the_build():
    broken = "@echo off\r\nif errorlevel 1 (\r\n  echo Installing build tools (PyInstaller, pystray, Pillow)...\r\n)\r\n"
    problems = bat_problems(broken)
    assert problems and "parenthesis inside an echo" in problems[0]


def test_bat_checker_flags_a_goto_without_a_label():
    assert bat_problems("@echo off\r\ngoto :missing\r\n")


def test_build_exe_icon_path_is_absolute_and_quoted():
    text = (ROOT / "build_exe.bat").read_text(encoding="ascii")
    assert '--icon "%~dp0assets\\flowbatch.ico"' in text
    assert "--icon assets" not in text
    assert "Installing build tools: PyInstaller, pystray, Pillow..." in text


def test_build_exe_bat_keeps_the_pyinstaller_contract():
    text = (ROOT / "build_exe.bat").read_text(encoding="ascii")
    for flag in ("--onefile", "--noconsole", "--name FlowBatchStudio", '--specpath "%~dp0build"', "flowbatch\\launcher.py"):
        assert flag in text
    assert 'rd /s /q "%~dp0build"' in text and 'rd /s /q "%~dp0dist"' in text


# ---------------------------------------------------------------- version and UI

def test_version_1_16_2_everywhere_it_is_shown():
    from flowbatch import __version__

    assert __version__ == "1.16.6"
    assert web_server.FlowBatchHandler.server_version == f"FlowBatchLocal/{__version__}"
    html = (ROOT / "webui" / "index.html").read_text(encoding="utf-8")
    assert f"<span>v{__version__}</span>" in html
    assert "<span>v1.16.2</span>" not in html


def test_exit_button_is_next_to_the_connect_button_and_talks_to_the_server():
    html = (ROOT / "webui" / "index.html").read_text(encoding="utf-8")
    connect = html.index('id="topConnect"')
    shutdown = html.index('id="topShutdown"')
    assert connect < shutdown < html.index("</div>", connect + 1) + 1
    assert "&#9211; Выйти" in html  # ⏻
    assert 'onclick="requestShutdown()"' in html
    assert "'X-FlowBatch-Action':'shutdown'" in html
    assert "FlowBatch Studio остановлена. Эту вкладку можно закрыть" in html
    assert "window.close()" in html
    assert ".shutdown-btn:hover" in html
