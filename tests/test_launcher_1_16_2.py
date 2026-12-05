"""1.16.2 launcher: two start modes, FFmpeg download, watchdog, tray exit, POST /api/shutdown client, build script.

Everything Windows-only (taskkill, PowerShell, pystray, os._exit) is checked with mocks, never run for real."""
from __future__ import annotations

import io
import json
import re
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

import flowbatch
from flowbatch import ffmpeg as ff
from flowbatch import launcher

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- helpers

def _make_program(folder: Path) -> None:
    (folder / "flowbatch").mkdir(parents=True, exist_ok=True)
    (folder / "run.py").write_text("print('run')\n", encoding="utf-8")
    (folder / "flowbatch" / "__init__.py").write_text("", encoding="utf-8")


def _make_bundle(folder: Path) -> Path:
    """A fake PyInstaller _MEIPASS folder with every item the exe must carry."""
    _make_program(folder)
    (folder / "flowbatch" / "__pycache__").mkdir()
    (folder / "flowbatch" / "__pycache__" / "x.cpython-311.pyc").write_bytes(b"pyc")
    (folder / "webui").mkdir()
    (folder / "webui" / "index.html").write_text("<html></html>", encoding="utf-8")
    (folder / "chrome_extension").mkdir()
    (folder / "chrome_extension" / "manifest.json").write_text("{}", encoding="utf-8")
    (folder / "assets").mkdir()
    (folder / "assets" / "flowbatch.ico").write_bytes(b"ico")
    (folder / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    (folder / "requirements-local-tts.txt").write_text("cffi\n", encoding="utf-8")
    (folder / "DATA").mkdir()  # not in the bundle list: must not be unpacked
    (folder / "DATA" / "secret.txt").write_text("no", encoding="utf-8")
    return folder


class _Response(io.BytesIO):
    def __init__(self, payload: bytes):
        super().__init__(payload)
        self.headers = {"Content-Length": str(len(payload))}


def _ffmpeg_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("ffmpeg-7.1-essentials_build/bin/ffmpeg.exe", b"FFMPEG-BIN")
        archive.writestr("ffmpeg-7.1-essentials_build/bin/ffprobe.exe", b"FFPROBE-BIN")
        archive.writestr("ffmpeg-7.1-essentials_build/bin/ffplay.exe", b"NOT-NEEDED")
        archive.writestr("ffmpeg-7.1-essentials_build/doc/ffmpeg.txt", b"docs")
    return path


class _Reporter:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.statuses: list[str] = []

    def status(self, text: str) -> None:
        self.statuses.append(text)

    def log(self, text: str) -> None:
        self.lines.append(text)

    def progress(self, fraction) -> None:
        pass


class _FakeProcess:
    """Stands in for subprocess.Popen: poll() returns the scripted codes, then keeps the last one."""

    def __init__(self, codes=(None,), pid: int = 4242):
        self.codes = list(codes)
        self.pid = pid
        self.waited = 0

    def poll(self):
        if len(self.codes) > 1:
            return self.codes.pop(0)
        return self.codes[0]

    def wait(self, timeout=None):
        self.waited += 1
        return 0


# ---------------------------------------------------------------- plan_start: scenario A and B

def _plan(tmp_path, **overrides):
    values = dict(frozen=True, exe=None, bundle=None, source_root=tmp_path / "source")
    values.update(overrides)
    return launcher.plan_start(**values)


def test_plan_source_run_uses_the_source_folder(tmp_path):
    plan = _plan(tmp_path, frozen=False)
    assert plan.mode == "source" and plan.root == tmp_path / "source"


def test_plan_without_program_next_to_exe_opens_the_wizard(tmp_path):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    exe = downloads / "FlowBatchStudio.exe"
    exe.write_bytes(b"exe")
    plan = _plan(tmp_path, exe=exe, bundle=_make_bundle(tmp_path / "meipass"))
    assert plan.mode == "wizard" and plan.root is None


def test_plan_scenario_a_folder_mode_never_touches_local_code(tmp_path):
    folder = tmp_path / "Studio"
    _make_program(folder)
    exe = folder / "FlowBatchStudio.exe"
    plan = _plan(tmp_path, exe=exe, bundle=_make_bundle(tmp_path / "meipass"))
    assert plan.mode == "folder"
    assert plan.root == folder


def test_plan_missing_when_no_code_and_no_bundle(tmp_path):
    folder = tmp_path / "Lonely"
    folder.mkdir()
    plan = _plan(tmp_path, exe=folder / "FlowBatchStudio.exe", bundle=None)
    assert plan.mode == "missing" and plan.root is None


def test_plan_missing_when_bundle_has_no_run_py(tmp_path):
    folder = tmp_path / "Lonely"
    folder.mkdir()
    empty_bundle = tmp_path / "meipass-empty"
    empty_bundle.mkdir()
    plan = _plan(tmp_path, exe=folder / "FlowBatchStudio.exe", bundle=empty_bundle)
    assert plan.mode == "missing"


# ---------------------------------------------------------------- unpacking the bundle

def test_extract_bundle_copies_only_the_program_items(tmp_path):
    bundle = _make_bundle(tmp_path / "meipass")
    target = tmp_path / "out"
    launcher.extract_bundle(bundle, target)
    for name in ("run.py", "flowbatch", "webui", "chrome_extension", "assets", "requirements.txt",
                 "requirements-local-tts.txt"):
        assert (target / name).exists(), name
    assert not (target / "DATA").exists()
    assert not (target / "flowbatch" / "__pycache__").exists()


def test_extract_bundle_replaces_older_program_code_only(tmp_path):
    bundle = _make_bundle(tmp_path / "meipass")
    target = tmp_path / "out"
    (target / "flowbatch").mkdir(parents=True)
    (target / "flowbatch" / "stale_module.py").write_text("old", encoding="utf-8")
    (target / ".venv").mkdir()
    (target / "logs").mkdir()
    (target / "logs" / "launcher.log").write_text("keep", encoding="utf-8")
    launcher.extract_bundle(bundle, target)
    assert not (target / "flowbatch" / "stale_module.py").exists()   # old code is replaced completely
    assert (target / ".venv").is_dir() and (target / "logs" / "launcher.log").read_text(encoding="utf-8") == "keep"


def test_extract_bundle_without_flowbatch_is_an_error(tmp_path):
    bundle = tmp_path / "meipass"
    bundle.mkdir()
    (bundle / "run.py").write_text("x", encoding="utf-8")
    with pytest.raises(launcher.InstallError):
        launcher.extract_bundle(bundle, tmp_path / "out")


# ---------------------------------------------------------------- probe, shutdown client

def _state_server(server_version: str, payload, status: int = 200):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    Handler.server_version = server_version
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    import threading
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def test_probe_needs_status_200(tmp_path):
    httpd = _state_server("FlowBatchLocal/1.16.2", {"project": None}, status=500)
    try:
        assert launcher.probe_studio(httpd.server_address[1]) is False
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_probe_needs_version_or_project_key_in_json(tmp_path):
    httpd = _state_server("FlowBatchLocal/1.16.2", {"something": 1})
    try:
        assert launcher.probe_studio(httpd.server_address[1]) is False
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_probe_accepts_version_key(tmp_path):
    httpd = _state_server("FlowBatchLocal/1.16.2", {"version": "1.16.2"})
    try:
        assert launcher.probe_studio(httpd.server_address[1]) is True
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_probe_rejects_a_json_array(tmp_path):
    httpd = _state_server("FlowBatchLocal/1.16.2", ["project"])
    try:
        assert launcher.probe_studio(httpd.server_address[1]) is False
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_post_shutdown_sends_header_and_confirm_flag(tmp_path):
    seen: list = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            seen.append((self.path, self.headers.get("X-FlowBatch-Action"), body))
            answer = {"ok": True, "stopped": {}} if self.headers.get("X-FlowBatch-Action") == "shutdown" else {"ok": False}
            data = json.dumps(answer).encode("utf-8")
            self.send_response(200 if answer["ok"] else 403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    import threading
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        answer = launcher.post_shutdown(httpd.server_address[1], confirm=True)
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert answer == {"ok": True, "stopped": {}}
    assert seen == [("/api/shutdown", "shutdown", {"confirm": True})]


def test_post_shutdown_reads_403_answer(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            data = json.dumps({"ok": False, "error": "forbidden"}).encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    import threading
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        assert launcher.post_shutdown(httpd.server_address[1], confirm=False) == {"ok": False, "error": "forbidden"}
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_post_shutdown_returns_none_when_nobody_answers(tmp_path):
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert launcher.post_shutdown(port, confirm=False, timeout=0.5) is None


# ---------------------------------------------------------------- watchdog

def test_watchdog_polls_every_half_second_and_reports_exit(tmp_path, monkeypatch):
    assert launcher.WATCH_INTERVAL_SEC == 0.5
    sleeps: list[float] = []
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: sleeps.append(seconds))
    killed: list[int] = []
    monkeypatch.setattr(launcher, "kill_process_tree", lambda pid: killed.append(pid))
    reported: list[int] = []

    controller = launcher.StudioController(tmp_path, on_exit=lambda code: reported.append(code))
    process = _FakeProcess(codes=[None, None, 3], pid=777)
    controller.process = process
    controller._watch(process)

    assert sleeps == [0.5, 0.5]          # two polls with no exit, then the exit is seen
    assert reported == [3]               # the tray is told the server ended on its own
    assert killed == [777]               # leftovers of the server tree are removed (taskkill /T /F on Windows)


def test_watchdog_stays_silent_when_we_stopped_the_server(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    killed: list[int] = []
    monkeypatch.setattr(launcher, "kill_process_tree", lambda pid: killed.append(pid))
    reported: list[int] = []
    controller = launcher.StudioController(tmp_path, on_exit=lambda code: reported.append(code))
    process = _FakeProcess(codes=[1], pid=5)
    controller.process = process
    controller._expected = True          # set by stop_locked() during an update or a tray exit
    controller._watch(process)
    assert reported == [] and killed == []


def test_watchdog_ignores_a_process_that_is_no_longer_current(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    reported: list[int] = []
    controller = launcher.StudioController(tmp_path, on_exit=lambda code: reported.append(code))
    old = _FakeProcess(codes=[2], pid=1)
    controller.process = _FakeProcess(codes=[None], pid=2)  # a newer server replaced the old one
    controller._watch(old)
    assert reported == []


def test_kill_process_tree_uses_taskkill_tree_and_force_quietly(monkeypatch):
    calls: list = []
    monkeypatch.setattr(launcher, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(launcher, "run_hidden", lambda argv, timeout=60: calls.append((list(argv), timeout)))
    launcher.kill_process_tree(4321)
    assert calls == [(["taskkill", "/PID", "4321", "/T", "/F"], 30)]


# ---------------------------------------------------------------- tray «Выход» and the final exit

def test_tray_quit_asks_only_when_work_is_running(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(launcher, "kill_process_tree", lambda pid: None)
    finished: list = []
    monkeypatch.setattr(launcher, "_finish_tray", lambda icon: finished.append(icon))
    posts: list[tuple[int, bool]] = []
    answers = [{"needs_confirmation": True, "busy": ["render"]}, {"ok": True, "stopped": {}}]

    def fake_post(port, *, confirm, timeout=1.5):
        posts.append((port, confirm))
        return answers.pop(0)

    monkeypatch.setattr(launcher, "post_shutdown", fake_post)
    controller = launcher.StudioController(tmp_path)
    controller.process = _FakeProcess(codes=[None], pid=9)
    controller.port = 8765
    asked: list[str] = []

    launcher.request_quit(controller, icon="ICON", ask=lambda busy: asked.append(busy) or True)
    assert asked == ["render"]
    assert posts == [(8765, False), (8765, True)]
    assert finished == ["ICON"]


def test_tray_quit_keeps_running_when_user_declines(tmp_path, monkeypatch):
    finished: list = []
    monkeypatch.setattr(launcher, "_finish_tray", lambda icon: finished.append(icon))
    posts: list = []
    monkeypatch.setattr(launcher, "post_shutdown",
                        lambda port, *, confirm, timeout=1.5: posts.append(confirm) or {"needs_confirmation": True, "busy": ["flow"]})
    controller = launcher.StudioController(tmp_path)
    controller.process = _FakeProcess(codes=[None], pid=9)
    controller.port = 8765
    launcher.request_quit(controller, icon="ICON", ask=lambda busy: False)
    assert posts == [False]
    assert finished == []


def test_tray_quit_when_idle_needs_no_question(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(launcher, "kill_process_tree", lambda pid: None)
    finished: list = []
    monkeypatch.setattr(launcher, "_finish_tray", lambda icon: finished.append(icon))
    posts: list = []
    monkeypatch.setattr(launcher, "post_shutdown",
                        lambda port, *, confirm, timeout=1.5: posts.append(confirm) or {"ok": True})
    controller = launcher.StudioController(tmp_path)
    controller.process = _FakeProcess(codes=[None], pid=9)
    controller.port = 8765

    def must_not_ask(busy):
        raise AssertionError("no question when nothing is running")

    launcher.request_quit(controller, icon="ICON", ask=must_not_ask)
    assert posts == [False] and finished == ["ICON"]


def test_tray_quit_with_dead_server_just_exits(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "kill_process_tree", lambda pid: None)
    finished: list = []
    monkeypatch.setattr(launcher, "_finish_tray", lambda icon: finished.append(icon))
    monkeypatch.setattr(launcher, "post_shutdown", lambda *a, **k: pytest.fail("no request to a dead server"))
    controller = launcher.StudioController(tmp_path)
    launcher.request_quit(controller, icon="ICON", ask=lambda busy: True)
    assert finished == ["ICON"]


def test_finish_tray_stops_icon_then_exits_zero(monkeypatch):
    exits: list[int] = []
    order: list[str] = []

    class Icon:
        def stop(self):
            order.append("icon.stop")

    fake_os = SimpleNamespace(_exit=lambda code: (order.append(f"exit {code}"), exits.append(code)))
    monkeypatch.setattr(launcher, "os", fake_os)
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: order.append("sleep"))
    launcher._finish_tray(Icon())
    assert order == ["icon.stop", "sleep", "exit 0"]
    assert exits == [0]


# ---------------------------------------------------------------- FFmpeg

def test_download_ffmpeg_keeps_only_ffmpeg_and_ffprobe(tmp_path):
    archive = _ffmpeg_zip(tmp_path / "build.zip")
    payload = archive.read_bytes()
    root = tmp_path / "program"
    root.mkdir()
    launcher.download_ffmpeg(root, _Reporter(), "https://example.invalid/ffmpeg.zip",
                             opener=lambda url, timeout=None: _Response(payload), verify=False)
    bin_dir = root / "bin"
    assert (bin_dir / "ffmpeg.exe").read_bytes() == b"FFMPEG-BIN"
    assert (bin_dir / "ffprobe.exe").read_bytes() == b"FFPROBE-BIN"
    assert not (bin_dir / "ffplay.exe").exists()
    assert sorted(p.name for p in root.rglob("*") if p.is_file()) == ["ffmpeg.exe", "ffprobe.exe"]


def test_download_ffmpeg_rejects_a_broken_archive(tmp_path):
    root = tmp_path / "program"
    with pytest.raises(launcher.InstallError, match="повреждён"):
        launcher.download_ffmpeg(root, _Reporter(), "https://example.invalid/x.zip",
                                 opener=lambda url, timeout=None: _Response(b"not a zip"), verify=False)
    assert not (root / "bin").exists()


def test_download_ffmpeg_rejects_archive_without_ffmpeg(tmp_path):
    empty = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty, "w") as archive:
        archive.writestr("readme.txt", b"hi")
    with pytest.raises(launcher.InstallError, match="нет ffmpeg.exe"):
        launcher.download_ffmpeg(tmp_path / "p", _Reporter(), "https://example.invalid/x.zip",
                                 opener=lambda url, timeout=None: _Response(empty.read_bytes()), verify=False)


def test_download_ffmpeg_network_error_becomes_install_error(tmp_path):
    def broken(url, timeout=None):
        raise OSError("network down")

    with pytest.raises(launcher.InstallError, match="не удалось скачать"):
        launcher.download_ffmpeg(tmp_path / "p", _Reporter(), "https://example.invalid/x.zip", opener=broken, verify=False)


def test_download_ffmpeg_verifies_the_binary_runs(tmp_path, monkeypatch):
    archive = _ffmpeg_zip(tmp_path / "build.zip")
    payload = archive.read_bytes()
    monkeypatch.setattr(launcher, "run_hidden", lambda argv, timeout=60: SimpleNamespace(returncode=1, stdout="bad"))
    with pytest.raises(launcher.InstallError, match="не запускается"):
        launcher.download_ffmpeg(tmp_path / "p", _Reporter(), "https://example.invalid/x.zip",
                                 opener=lambda url, timeout=None: _Response(payload), verify=True)


def test_ensure_ffmpeg_falls_back_to_the_second_url_and_saves_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher.shutil, "which", lambda name: None)
    archive = _ffmpeg_zip(tmp_path / "build.zip")
    payload = archive.read_bytes()
    asked: list[str] = []

    def opener(url, timeout=None):
        asked.append(url)
        if "gyan" in url:
            raise OSError("gyan.dev is down")
        return _Response(payload)

    root = tmp_path / "program"
    root.mkdir()
    settings = tmp_path / "data" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"data_dir": "C:/Videos", "theme": "dark"}), encoding="utf-8")
    urls = ("https://www.gyan.dev/ffmpeg/ffmpeg-release-essentials.zip", "https://github.com/BtbN/x.zip")
    assert launcher.ensure_ffmpeg(root, _Reporter(), urls=urls, opener=opener, verify=False,
                                  settings_path=settings) is True
    assert asked == list(urls)
    assert (root / "bin" / "ffmpeg.exe").is_file()
    saved = json.loads(settings.read_text(encoding="utf-8"))
    assert saved["ffmpeg_path"] == str(root / "bin" / "ffmpeg.exe")
    assert saved["data_dir"] == "C:/Videos" and saved["theme"] == "dark"  # other keys survive


def test_ensure_ffmpeg_gives_up_without_failing_the_studio(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher.shutil, "which", lambda name: None)
    reporter = _Reporter()

    def opener(url, timeout=None):
        raise OSError("offline")

    assert launcher.ensure_ffmpeg(tmp_path, reporter, urls=("https://a.invalid/x.zip",), opener=opener,
                                  verify=False, settings_path=tmp_path / "s.json") is False
    assert any("не установлен автоматически" in line for line in reporter.lines)
    assert not (tmp_path / "s.json").exists()


def test_ensure_ffmpeg_does_nothing_when_bin_is_already_there(tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "ffmpeg.exe").write_bytes(b"x")

    def opener(url, timeout=None):
        pytest.fail("no download when ffmpeg.exe is already in bin")

    assert launcher.ensure_ffmpeg(tmp_path, _Reporter(), opener=opener) is True


def test_save_ffmpeg_path_never_overwrites_an_unreadable_settings_file(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text("{broken", encoding="utf-8")
    assert launcher.save_ffmpeg_path(tmp_path / "bin" / "ffmpeg.exe", settings) is False
    assert settings.read_text(encoding="utf-8") == "{broken"


def test_save_ffmpeg_path_creates_settings_when_missing(tmp_path):
    settings = tmp_path / "new" / "settings.json"
    assert launcher.save_ffmpeg_path(tmp_path / "bin" / "ffmpeg.exe", settings) is True
    assert json.loads(settings.read_text(encoding="utf-8")) == {"ffmpeg_path": str(tmp_path / "bin" / "ffmpeg.exe")}


def test_studio_settings_default_is_the_web_data_folder():
    assert launcher.studio_settings_path() == Path.home() / "FlowBatchStudioData" / "settings.json"


def test_ffmpeg_urls_are_the_two_agreed_sources():
    assert launcher.FFMPEG_URLS[0] == "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
    assert launcher.FFMPEG_URLS[1] == launcher.BTBN_API
    assert "FFmpeg-Builds/FFmpeg-Builds" in launcher.BTBN_API


def _release_json(*names: str) -> bytes:
    assets = [{"name": n, "browser_download_url": f"https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/t/{n}"}
              for n in names]
    return json.dumps({"tag_name": "autobuild-test", "assets": assets}).encode("utf-8")


def test_btbn_asset_url_picks_the_win64_gpl_zip_and_sends_user_agent(tmp_path):
    seen: list = []

    def opener(request, timeout=None):
        seen.append(request)
        return _Response(_release_json("ffmpeg-N-1-win64-lgpl.zip", "ffmpeg-N-1-linux64-gpl.tar.xz",
                                       "ffmpeg-N-1-win64-gpl.zip"))

    url = launcher.btbn_asset_url(opener)
    assert url.endswith("/ffmpeg-N-1-win64-gpl.zip")
    assert seen[0].full_url == launcher.BTBN_API
    assert seen[0].get_header("User-agent") == "FlowBatchStudio"


def test_btbn_asset_url_without_matching_asset_is_an_install_error():
    with pytest.raises(launcher.InstallError, match="win64-gpl"):
        launcher.btbn_asset_url(lambda request, timeout=None: _Response(_release_json("source.tar.gz")))


def test_btbn_asset_url_network_error_is_an_install_error():
    def offline(request, timeout=None):
        raise OSError("no route")

    with pytest.raises(launcher.InstallError, match="не удалось узнать адрес"):
        launcher.btbn_asset_url(offline)


def test_ensure_ffmpeg_resolves_the_api_source_before_downloading(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher.shutil, "which", lambda name: None)
    archive = _ffmpeg_zip(tmp_path / "build.zip")
    payload = archive.read_bytes()
    asked: list[str] = []

    def opener(target, timeout=None):
        url = getattr(target, "full_url", target)
        asked.append(url)
        if url == launcher.BTBN_API:
            return _Response(_release_json("ffmpeg-N-9-win64-gpl.zip"))
        if "gyan" in url:
            raise OSError("gyan.dev is down")
        return _Response(payload)

    root = tmp_path / "program"
    root.mkdir()
    assert launcher.ensure_ffmpeg(root, _Reporter(), opener=opener, verify=False,
                                  settings_path=tmp_path / "s.json") is True
    assert asked[0].startswith("https://www.gyan.dev/")
    assert asked[1] == launcher.BTBN_API
    assert asked[2].endswith("/ffmpeg-N-9-win64-gpl.zip")
    assert (root / "bin" / "ffmpeg.exe").is_file()


def test_ffmpeg_module_checks_bin_next_to_the_program_first(monkeypatch):
    candidates = ff._windows_ffmpeg_candidates()
    assert candidates[0] == ROOT / "bin" / "ffmpeg.exe"
    assert Path(ff.__file__).resolve().parents[1] == ROOT


def test_find_ffmpeg_returns_the_first_existing_candidate(tmp_path, monkeypatch):
    # find_ffmpeg searches the Windows candidates only when os.name is "nt"; the real list is checked above.
    first = tmp_path / "bin" / "ffmpeg.exe"
    first.parent.mkdir()
    first.write_bytes(b"x")
    later = tmp_path / "other" / "ffmpeg.exe"
    later.parent.mkdir()
    later.write_bytes(b"y")
    monkeypatch.setattr(ff.shutil, "which", lambda name: None)
    monkeypatch.setattr(ff, "os", SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(ff, "_windows_ffmpeg_candidates", lambda: [tmp_path / "missing" / "ffmpeg.exe", first, later])
    assert ff.find_ffmpeg(None) == str(first)


def test_chrome_extension_path_is_logged_on_first_run(tmp_path, monkeypatch):
    (tmp_path / "chrome_extension").mkdir()
    shown: list[str] = []
    monkeypatch.setattr(launcher, "show_message", lambda title, text, yes_no=False: shown.append(text) or True)
    monkeypatch.setattr(launcher, "ffmpeg_available", lambda root: True)
    launcher._show_first_run_notes(tmp_path)
    assert shown and str(tmp_path / "chrome_extension") in shown[0]
    log = (tmp_path / "logs" / launcher.LAUNCHER_LOG).read_text(encoding="utf-8")
    assert str(tmp_path / "chrome_extension") in log


# ---------------------------------------------------------------- build_exe.bat

def _bat_text() -> str:
    return (ROOT / "build_exe.bat").read_text(encoding="ascii")


def test_build_script_is_ascii_with_crlf_line_endings():
    raw = (ROOT / "build_exe.bat").read_bytes()
    raw.decode("ascii")  # raises if not ASCII
    assert b"\r\n" in raw
    assert raw.count(b"\n") == raw.count(b"\r\n"), "every line must end with CRLF"


def test_build_script_stages_only_program_files():
    text = _bat_text()
    assert 'set "STAGE=%~dp0build\\bundle_data"' in text
    assert 'copy /y "run.py" "%STAGE%\\run.py"' in text
    assert 'copy /y "requirements.txt"' in text and 'copy /y "requirements-local-tts.txt"' in text
    for folder in ("flowbatch", "webui", "chrome_extension", "assets"):
        assert re.search(rf'robocopy "%~dp0{folder}" "%STAGE%\\{folder}"', text), folder
    for excluded in ("__pycache__", "DATA", "logs", ".venv", ".build_venv", "tests", ".git"):
        assert f" {excluded}" in text, excluded
    assert "/XF *.pyc" in text


def test_build_script_packs_the_staging_folder_as_data():
    text = _bat_text()
    assert '--add-data "%STAGE%;."' in text


def test_build_script_excludes_the_heavy_modules():
    text = _bat_text()
    for module in ("torch", "torchaudio", "transformers", "chatterbox", "numpy", "pytest", "matplotlib"):
        assert f"--exclude-module {module}" in text, module


def test_build_script_cleans_build_and_dist_at_the_end():
    text = _bat_text()
    lines = [line.strip() for line in text.splitlines()]
    copy_index = next(i for i, line in enumerate(lines) if line.startswith('copy /y "dist\\FlowBatchStudio.exe"'))
    rd_build = next(i for i, line in enumerate(lines) if line == 'rd /s /q "%~dp0build" 2>nul')
    rd_dist = next(i for i, line in enumerate(lines) if line == 'rd /s /q "%~dp0dist" 2>nul')
    assert copy_index < rd_build and copy_index < rd_dist
    assert text.rstrip().endswith("exit /b 0")
    # Staging is wiped before the build, so PyInstaller never sees leftovers; --clean would also delete it.
    assert "--clean" not in text


def test_build_script_has_no_parentheses_in_echo_lines_and_balanced_blocks():
    lines = _bat_text().splitlines()
    for line in lines:
        stripped = line.strip()
        if stripped.lower().startswith("echo "):
            assert "(" not in stripped and ")" not in stripped, stripped
    openers = sum(1 for line in lines if line.rstrip().endswith("("))
    closers = sum(1 for line in lines if line.strip() == ")")
    assert openers == closers


def test_build_script_labels_are_defined_before_use():
    text = _bat_text()
    assert ":have_python" in text
    assert "goto :have_python" in text


def test_build_script_has_no_legacy_pyinstaller_build_lines():
    text = _bat_text()
    assert "--specpath build" not in text  # now quoted with %~dp0


def test_build_script_source_contains_no_bat_launchers_reference():
    assert "install.bat" not in _bat_text() and "run.bat" not in _bat_text()


# ---------------------------------------------------------------- version

def test_version_is_1_16_2():
    assert flowbatch.__version__ == "1.16.3"
    assert launcher.APP_VERSION == flowbatch.__version__
    assert launcher.PYTHON_VERSION == "3.11.9"
