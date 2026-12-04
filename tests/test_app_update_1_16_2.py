"""1.16.2 in-app update: GitHub release lookup, SHA-256 check, /api/app/update routes, the silent installer helper,
stopping the running studio before files are replaced, default folder in %LOCALAPPDATA%, and the header button.

No network: the GitHub answers and the release files are fake objects. Windows parts are mocked."""
from __future__ import annotations

import hashlib
import io
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from flowbatch import launcher, updater, web_server
from flowbatch.web_server import FlowBatchHandler, WebState

ROOT = Path(__file__).resolve().parents[1]
GOOD_EXE = b"MZ" + b"\x00" * (1024 * 1024 + 10)  # passes the «too small» check


class _Body(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _json_opener(payload, status: int = 200):
    def opener(request, timeout=None):
        return _Body(json.dumps(payload).encode("utf-8"))
    return opener


def _release(tag="v1.16.3", *, with_exe=True, with_sha=False, body="Новое в версии"):
    assets = []
    if with_exe:
        assets.append({"name": "FlowBatchStudio.exe", "size": len(GOOD_EXE),
                       "browser_download_url": "https://github.com/owner/repo/releases/download/v1/FlowBatchStudio.exe"})
    if with_sha:
        assets.append({"name": "FlowBatchStudio.exe.sha256",
                       "browser_download_url": "https://github.com/owner/repo/releases/download/v1/FlowBatchStudio.exe.sha256"})
    return {"tag_name": tag, "html_url": "https://github.com/owner/repo/releases/tag/v1", "body": body, "assets": assets}


# ---------------------------------------------------------------- versions and repository name

@pytest.mark.parametrize("latest,current,expected", [
    ("1.16.3", "1.16.2", True),
    ("1.16.2", "1.16.2", False),
    ("1.16.1", "1.16.2", False),
    ("1.10.0", "1.9.9", True),          # numeric, not text, comparison
    ("v2.0.0", "1.99.99", True),
    ("junk", "1.16.2", False),
])
def test_is_newer_compares_numbers(latest, current, expected):
    assert updater.is_newer(latest, current) is expected


def test_configured_repo_accepts_owner_and_name_only(monkeypatch):
    monkeypatch.delenv("FLOWBATCH_UPDATE_REPO", raising=False)
    assert updater.configured_repo({"update_repo": "acme/flowbatch"}) == "acme/flowbatch"
    assert updater.configured_repo({"update_repo": "https://evil.example/x"}) == ""
    assert updater.configured_repo({"update_repo": "a/b/c"}) == ""
    assert updater.configured_repo({"update_repo": "a b/c"}) == ""
    assert updater.DEFAULT_UPDATE_REPO == "DenShifter/FlowBatch-Studio"
    assert updater.configured_repo({}) == "DenShifter/FlowBatch-Studio"
    monkeypatch.setattr(updater, "DEFAULT_UPDATE_REPO", "")
    assert updater.configured_repo({}) == ""


def test_environment_overrides_settings(monkeypatch):
    monkeypatch.setenv("FLOWBATCH_UPDATE_REPO", "me/other")
    assert updater.configured_repo({"update_repo": "acme/flowbatch"}) == "me/other"


# ---------------------------------------------------------------- release answer

def test_release_picks_the_exe_and_the_checksum():
    info = updater.release_from_json(_release(with_sha=True), "acme/flowbatch")
    assert info["version"] == "1.16.3"
    assert info["exe_url"].endswith("/FlowBatchStudio.exe")
    assert info["sha_url"].endswith(".sha256")
    assert info["notes"] == "Новое в версии"


def test_release_without_exe_is_a_readable_error():
    with pytest.raises(updater.UpdateError, match="нет файла FlowBatchStudio.exe"):
        updater.release_from_json(_release(with_exe=False), "acme/flowbatch")


def test_release_without_version_in_tag_is_rejected():
    with pytest.raises(updater.UpdateError, match="нет номера версии"):
        updater.release_from_json(_release(tag="latest"), "acme/flowbatch")


def test_release_asset_must_come_from_https():
    data = _release()
    data["assets"][0]["browser_download_url"] = "http://insecure.example/FlowBatchStudio.exe"
    with pytest.raises(updater.UpdateError):
        updater.release_from_json(data, "acme/flowbatch")


def test_check_without_repository_explains_what_to_set(monkeypatch):
    monkeypatch.delenv("FLOWBATCH_UPDATE_REPO", raising=False)
    result = updater.check_for_update("")
    assert result["configured"] is False and result["available"] is False
    assert "update_repo" in result["error"]


def test_check_reports_a_newer_release(monkeypatch):
    result = updater.check_for_update("acme/flowbatch", opener=_json_opener(_release("v1.16.3")), current="1.16.2")
    assert result["available"] is True and result["latest"] == "1.16.3" and result["error"] == ""


def test_check_reports_when_already_current():
    result = updater.check_for_update("acme/flowbatch", opener=_json_opener(_release("v1.16.2")), current="1.16.2")
    assert result["available"] is False and result["latest"] == "1.16.2"


def test_check_turns_network_failures_into_a_message():
    def offline(request, timeout=None):
        raise OSError("no route to host")

    result = updater.check_for_update("acme/flowbatch", opener=offline, current="1.16.2")
    assert result["available"] is False
    assert "Не удалось проверить обновления" in result["error"]


def test_check_turns_broken_json_into_a_message():
    def garbage(request, timeout=None):
        return _Body(b"<html>rate limited</html>")

    result = updater.check_for_update("acme/flowbatch", opener=garbage, current="1.16.2")
    assert result["error"] and result["available"] is False


def test_the_api_request_identifies_the_app_and_asks_for_json():
    seen: list = []

    def opener(request, timeout=None):
        seen.append(request)
        return _Body(json.dumps(_release()).encode("utf-8"))

    updater.check_for_update("acme/flowbatch", opener=opener, current="1.16.2")
    assert seen[0].full_url == "https://api.github.com/repos/acme/flowbatch/releases/latest"
    assert seen[0].get_header("User-agent") == updater.USER_AGENT
    assert seen[0].get_header("Accept") == "application/vnd.github+json"


# ---------------------------------------------------------------- download and checksum

def _bytes_opener(payload: bytes, checksum: str | None = None):
    def opener(request, timeout=None):
        if request.full_url.endswith(".sha256"):
            return _Body(f"{checksum}  FlowBatchStudio.exe\n".encode("utf-8"))
        return _Body(payload)
    return opener


def _release_info(sha=True):
    return updater.release_from_json(_release(with_sha=sha), "acme/flowbatch")


def test_download_with_matching_checksum_is_kept(tmp_path):
    digest = hashlib.sha256(GOOD_EXE).hexdigest()
    target = updater.download_update(_release_info(), tmp_path / "new.exe", opener=_bytes_opener(GOOD_EXE, digest))
    assert target.read_bytes() == GOOD_EXE


def test_download_with_wrong_checksum_is_deleted(tmp_path):
    target = tmp_path / "new.exe"
    with pytest.raises(updater.UpdateError, match="Контрольная сумма не совпала"):
        updater.download_update(_release_info(), target, opener=_bytes_opener(GOOD_EXE, "0" * 64))
    assert not target.exists()


def test_download_without_checksum_file_still_works_but_is_marked(tmp_path):
    target = updater.download_update(_release_info(sha=False), tmp_path / "new.exe", opener=_bytes_opener(GOOD_EXE))
    assert target.stat().st_size == len(GOOD_EXE)


def test_a_damaged_checksum_file_is_refused(tmp_path):
    with pytest.raises(updater.UpdateError, match="повреждён"):
        updater.download_update(_release_info(), tmp_path / "new.exe", opener=_bytes_opener(GOOD_EXE, "not-a-hash"))


def test_tiny_download_is_refused(tmp_path):
    with pytest.raises(updater.UpdateError, match="слишком мал"):
        updater.download_update(_release_info(sha=False), tmp_path / "new.exe", opener=_bytes_opener(b"<html>"))


def test_oversize_download_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "MAX_DOWNLOAD_BYTES", 2 * 1024 * 1024)
    big = b"\x00" * (3 * 1024 * 1024)
    with pytest.raises(updater.UpdateError, match="слишком большой"):
        updater.download_update(_release_info(sha=False), tmp_path / "new.exe", opener=_bytes_opener(big))


def test_helper_command_installs_silently_into_the_installed_folder(tmp_path):
    new_exe = tmp_path / "new" / "FlowBatchStudio.exe"
    install_dir = tmp_path / "Programs" / "FlowBatchStudio"
    assert updater.helper_args(new_exe, install_dir) == [
        str(new_exe), "--silent-install", "--target", str(install_dir), "--relaunch",
    ]


def test_installed_exe_comes_from_the_launcher_environment(tmp_path, monkeypatch):
    exe = tmp_path / "FlowBatchStudio.exe"
    monkeypatch.delenv("FLOWBATCH_INSTALLED_EXE", raising=False)
    assert updater.installed_exe() is None
    monkeypatch.setenv("FLOWBATCH_INSTALLED_EXE", str(exe))
    assert updater.installed_exe() is None  # the file must exist
    exe.write_bytes(b"x")
    assert updater.installed_exe() == exe


# ---------------------------------------------------------------- HTTP routes

def _serve(state: WebState):
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _call(base: str, path: str, *, method="GET", headers=None, body=None):
    request = Request(f"{base}{path}", data=json.dumps(body or {}).encode("utf-8") if method == "POST" else None,
                      method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


UPDATE_ACTION = {"X-FlowBatch-Action": "update"}


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.delenv("FLOWBATCH_UPDATE_REPO", raising=False)
    monkeypatch.delenv("FLOWBATCH_INSTALLED_EXE", raising=False)
    state = WebState(tmp_path / "workspace")
    httpd, base = _serve(state)
    yield state, base
    httpd.shutdown()
    httpd.server_close()


def test_status_route_says_when_updates_are_not_configured(server, monkeypatch):
    monkeypatch.setattr(updater, "DEFAULT_UPDATE_REPO", "")
    _state, base = server
    status, data = _call(base, "/api/app/update")
    assert status == 200
    assert data["configured"] is False and "update_repo" in data["error"]


def test_status_route_uses_the_repository_and_caches_the_answer(server, monkeypatch):
    state, base = server
    calls: list = []

    def fake_check(repo, opener=None, current=None):
        calls.append(repo)
        return {"current": "1.16.2", "repo": repo, "configured": True, "available": True, "latest": "1.16.3",
                "notes": "", "page_url": None, "error": ""}

    monkeypatch.setattr(state, "_load_app_settings", lambda: {"update_repo": "acme/flowbatch"})
    monkeypatch.setattr(web_server.updater, "check_for_update", fake_check)
    _call(base, "/api/app/update")
    _call(base, "/api/app/update")
    assert calls == ["acme/flowbatch"]          # second call is served from the cache
    _call(base, "/api/app/update?refresh=1")
    assert calls == ["acme/flowbatch", "acme/flowbatch"]


def test_install_route_refuses_requests_without_the_action_header(server):
    _state, base = server
    status, data = _call(base, "/api/app/update/install", method="POST", body={"confirm": True})
    assert status == 403 and data["ok"] is False


def test_install_route_refuses_the_shutdown_header(server):
    _state, base = server
    status, _data = _call(base, "/api/app/update/install", method="POST", headers={"X-FlowBatch-Action": "shutdown"})
    assert status == 403


def test_install_route_asks_first_when_work_is_running(server, monkeypatch):
    state, base = server
    monkeypatch.setattr(state, "shutdown_blockers", lambda: ["рендер"])
    status, data = _call(base, "/api/app/update/install", method="POST", headers=UPDATE_ACTION, body={})
    assert status == 200
    assert data == {"ok": False, "needs_confirmation": True, "busy": ["рендер"]}


def test_install_route_outside_the_installed_program_explains_why(server, monkeypatch):
    state, base = server
    monkeypatch.setattr(state, "shutdown_blockers", lambda: [])
    status, data = _call(base, "/api/app/update/install", method="POST", headers=UPDATE_ACTION, body={"confirm": True})
    assert status == 400
    assert "установленной через FlowBatchStudio.exe" in data["error"]


def test_install_route_downloads_stops_and_starts_the_helper(server, monkeypatch, tmp_path):
    state, base = server
    installed = tmp_path / "Installed" / "FlowBatchStudio.exe"
    installed.parent.mkdir()
    installed.write_bytes(b"old")
    monkeypatch.setenv("FLOWBATCH_INSTALLED_EXE", str(installed))
    monkeypatch.setattr(state, "shutdown_blockers", lambda: [])
    monkeypatch.setattr(state, "_load_app_settings", lambda: {"update_repo": "acme/flowbatch"})
    monkeypatch.setattr(web_server.updater, "fetch_latest_release", lambda repo, opener=None: _release_info(sha=False))
    monkeypatch.setattr(web_server.updater, "check_for_update", lambda repo, opener=None, current=None: {
        "current": "1.16.2", "repo": repo, "configured": True, "available": True, "latest": "1.16.3",
        "notes": "", "page_url": None, "error": ""})
    monkeypatch.setattr(web_server.updater, "download_update",
                        lambda release, dest, opener=None: dest)  # pretend the download worked
    monkeypatch.setattr(web_server.updater, "update_workdir", lambda: tmp_path / "work")
    events: list = []
    monkeypatch.setattr(state, "shutdown_studio", lambda wait_seconds=8.0: events.append("stop") or {})
    monkeypatch.setattr(web_server.updater, "start_update_helper",
                        lambda new_exe, install_dir: events.append(("helper", install_dir)))
    exits: list = []
    monkeypatch.setattr(web_server.os, "_exit", lambda code: exits.append(code))

    status, data = _call(base, "/api/app/update/install", method="POST", headers=UPDATE_ACTION, body={"confirm": True})
    assert status == 200 and data["ok"] is True and data["updating"] is True and data["version"] == "1.16.3"
    assert events == ["stop", ("helper", installed.parent)]
    import time as _time
    deadline = _time.monotonic() + 3
    while not exits and _time.monotonic() < deadline:
        _time.sleep(0.05)
    assert exits == [0]


# ---------------------------------------------------------------- launcher: silent install, stop, retries

def test_default_folder_is_in_localappdata_and_needs_no_admin(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert launcher.default_install_dir() == tmp_path / "Local" / "FlowBatchStudio"


def test_wizard_shows_an_existing_version_as_an_update(tmp_path):
    (tmp_path / launcher.INSTALL_MARKER).write_text(json.dumps({"version": "1.16.1", "exe": "FlowBatchStudio.exe"}),
                                                    encoding="utf-8")
    flow = launcher.WizardFlow(tmp_path)
    assert flow.existing_version == "1.16.1"
    fresh = launcher.WizardFlow(tmp_path / "empty")
    assert fresh.existing_version is None


def test_existing_install_version_handles_broken_markers(tmp_path):
    assert launcher.existing_install_version(tmp_path) is None
    (tmp_path / launcher.INSTALL_MARKER).write_text("not json", encoding="utf-8")
    assert launcher.existing_install_version(tmp_path) is None


def test_stop_studio_does_nothing_when_nothing_runs(monkeypatch):
    monkeypatch.setattr(launcher, "find_running_studio", lambda *a, **k: None)
    monkeypatch.setattr(launcher, "post_shutdown", lambda *a, **k: pytest.fail("no request needed"))
    launcher.stop_studio_for_install()


def test_stop_studio_respects_a_refusal(monkeypatch):
    monkeypatch.setattr(launcher, "find_running_studio", lambda *a, **k: 8765)
    monkeypatch.setattr(launcher, "post_shutdown",
                        lambda port, *, confirm, timeout=1.5: {"needs_confirmation": True, "busy": ["рендер"]})
    with pytest.raises(launcher.InstallError, match="отменено"):
        launcher.stop_studio_for_install(confirm=lambda busy: False)


def test_stop_studio_after_consent_waits_until_the_port_is_free(monkeypatch):
    answers = iter([8765, 8765, None])
    monkeypatch.setattr(launcher, "find_running_studio", lambda *a, **k: next(answers))
    sent: list = []
    monkeypatch.setattr(launcher, "post_shutdown",
                        lambda port, *, confirm, timeout=1.5: sent.append(confirm) or (
                            {"needs_confirmation": True, "busy": ["flow"]} if not confirm else {"ok": True}))
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    launcher.stop_studio_for_install(confirm=lambda busy: True)
    assert sent == [False, True]


def test_stop_studio_that_never_exits_is_reported(monkeypatch):
    monkeypatch.setattr(launcher, "find_running_studio", lambda *a, **k: 8765)
    monkeypatch.setattr(launcher, "post_shutdown", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    with pytest.raises(launcher.InstallError, match="не остановилась"):
        launcher.stop_studio_for_install(wait_sec=0)


def test_exe_copy_waits_for_the_old_copy_to_be_released(tmp_path, monkeypatch):
    source = tmp_path / "new.exe"
    source.write_bytes(b"new")
    destination = tmp_path / "old.exe"
    attempts = {"n": 0}
    real_copy = launcher.shutil.copy2

    def busy_then_free(src, dst, *args, **kwargs):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError("in use")
        return real_copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(launcher.shutil, "copy2", busy_then_free)
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    launcher._copy_exe_with_retries(source, destination)
    assert destination.read_bytes() == b"new" and attempts["n"] == 3


def test_exe_copy_gives_up_with_a_readable_message(tmp_path, monkeypatch):
    def always_busy(*args, **kwargs):
        raise PermissionError("in use")

    monkeypatch.setattr(launcher.shutil, "copy2", always_busy)
    monkeypatch.setattr(launcher.time, "sleep", lambda seconds: None)
    with pytest.raises(launcher.InstallError, match="занята"):
        launcher._copy_exe_with_retries(tmp_path / "a", tmp_path / "b", attempts=3)


def test_silent_install_copies_without_shortcuts_and_relaunches(tmp_path, monkeypatch):
    seen: list = []
    monkeypatch.setattr(launcher, "install_program",
                        lambda result, source, confirm_stop=None: seen.append((result, source, confirm_stop)))
    started: list = []
    monkeypatch.setattr(launcher, "start_detached", lambda exe, cwd, args=(): started.append((exe, cwd, list(args))))
    assert launcher.run_silent_install(tmp_path / "App", tmp_path / "new.exe", relaunch=True) == 0
    result, source, _confirm = seen[0]
    assert result == launcher.WizardResult(tmp_path / "App", False, False, False)
    assert started == [(tmp_path / "App" / "FlowBatchStudio.exe", tmp_path / "App", [])]


def test_silent_install_failure_returns_an_error_code(tmp_path, monkeypatch):
    def failing(*args, **kwargs):
        raise launcher.InstallError("нет места")

    monkeypatch.setattr(launcher, "install_program", failing)
    monkeypatch.setattr(launcher, "start_detached", lambda *a, **k: pytest.fail("no start after a failure"))
    assert launcher.run_silent_install(tmp_path / "App", tmp_path / "new.exe", relaunch=True) == 1


def test_main_routes_silent_install_to_the_helper(tmp_path, monkeypatch):
    seen: list = []
    monkeypatch.setattr(launcher, "is_frozen", lambda: True)
    monkeypatch.setattr(launcher, "run_silent_install", lambda target, source, relaunch: seen.append((target, relaunch)) or 0)
    assert launcher.main(["--silent-install", "--target", str(tmp_path), "--relaunch"]) == 0
    assert seen == [(tmp_path, True)]


def test_main_refuses_silent_install_outside_the_exe(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "is_frozen", lambda: False)
    monkeypatch.setattr(launcher, "run_silent_install", lambda *a: pytest.fail("only from the frozen exe"))
    assert launcher.main(["--silent-install", "--target", str(tmp_path)]) == 1


def test_install_program_stops_the_studio_before_copying(tmp_path, monkeypatch):
    order: list = []
    monkeypatch.setattr(launcher, "stop_studio_for_install", lambda confirm=None: order.append("stop"))
    monkeypatch.setattr(launcher, "folder_writable", lambda path: True)
    monkeypatch.setattr(launcher, "run_install_job", lambda *a, **k: order.append("copy") or 0)
    monkeypatch.setattr(launcher, "register_uninstall", lambda *a: None)
    monkeypatch.setattr(launcher, "create_shortcut", lambda *a: True)
    monkeypatch.setattr(launcher, "known_folder", lambda name: tmp_path / name)
    launcher.install_program(launcher.WizardResult(tmp_path / "S", False, False, False), tmp_path / "a.exe")
    assert order == ["stop", "copy"]


def test_server_learns_where_the_installed_exe_is(tmp_path, monkeypatch):
    root = tmp_path / "Install"
    (root / "flowbatch").mkdir(parents=True)
    (root / "run.py").write_text("", encoding="utf-8")
    (root / launcher.INSTALL_MARKER).write_text(json.dumps({"version": "1.16.2"}), encoding="utf-8")
    captured: dict = {}

    class FakePopen:
        def __init__(self, argv, **kwargs):
            captured["env"] = kwargs["env"]

    monkeypatch.setattr(launcher.subprocess, "Popen", FakePopen)
    launcher.start_server(root)
    assert captured["env"]["FLOWBATCH_INSTALLED_EXE"] == str(root / launcher.INSTALLED_EXE)


def test_server_from_source_checkout_gets_no_installed_exe(tmp_path, monkeypatch):
    root = tmp_path / "Source"
    (root / "flowbatch").mkdir(parents=True)
    (root / "run.py").write_text("", encoding="utf-8")
    captured: dict = {}

    class FakePopen:
        def __init__(self, argv, **kwargs):
            captured["env"] = kwargs["env"]

    monkeypatch.setattr(launcher.subprocess, "Popen", FakePopen)
    monkeypatch.delenv("FLOWBATCH_INSTALLED_EXE", raising=False)
    launcher.start_server(root)
    assert "FLOWBATCH_INSTALLED_EXE" not in captured["env"]


# ---------------------------------------------------------------- interface

def test_header_has_the_update_button_next_to_exit():
    html = (ROOT / "webui" / "index.html").read_text(encoding="utf-8")
    assert 'id="topUpdate"' in html
    assert html.index('id="topUpdate"') < html.index('id="topShutdown"')
    assert "function requestAppUpdate" in html
    assert "'X-FlowBatch-Action':'update'" in html
    assert "fetch('/api/app/update/install'" in html
    assert "loadAppUpdate(false)" in html
