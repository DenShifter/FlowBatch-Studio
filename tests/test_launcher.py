"""Logic of flowbatch/launcher.py that can be checked without Windows: versions, paths, stamp, port probe."""
from __future__ import annotations

import ast
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from flowbatch import launcher

ROOT = Path(__file__).resolve().parents[1]


def _make_server(server_version: str, payload: dict | None = None, status: int = 200):
    answer = {"ok": True} if payload is None else payload

    class Handler(BaseHTTPRequestHandler):
        # Same mechanism as FlowBatchHandler: send_response() writes the Server header from server_version.
        def do_GET(self):  # noqa: N802 - http.server API
            body = json.dumps(answer).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # keep test output quiet
            pass

    Handler.server_version = server_version
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ---------------------------------------------------------------- Python versions

@pytest.mark.parametrize(
    "text, expected",
    [("Python 3.11.9", (3, 11, 9)), ("Python 3.10.0\r\n", (3, 10, 0)), ("", None), ("no version", None)],
)
def test_parse_version(text, expected):
    assert launcher.parse_version(text) == expected


@pytest.mark.parametrize(
    "version, supported",
    [((3, 9, 18), False), ((3, 10, 0), True), ((3, 11, 9), True), ((3, 12, 7), True), ((3, 13, 0), False), (None, False)],
)
def test_supported_range_is_3_10_to_3_12(version, supported):
    assert launcher.is_supported(version) is supported


def test_python_candidates_order_and_dedupe():
    candidates = launcher.python_candidates(
        local_app_data=r"C:\Users\u\AppData\Local",
        program_files=r"C:\Program Files",
        where_python=[r"C:\Python312\python.exe", r"C:\Python312\python.exe"],
        py_launcher=r"C:\Windows\py.exe",
    )
    assert candidates[:3] == [[r"C:\Windows\py.exe", "-3.11"], [r"C:\Windows\py.exe", "-3.10"], [r"C:\Windows\py.exe", "-3.12"]]
    assert candidates[3] == [r"C:\Python312\python.exe"]
    assert candidates.count([r"C:\Python312\python.exe"]) == 1
    local_311 = os.path.join(r"C:\Users\u\AppData\Local", "Programs", "Python", "Python311", "python.exe")
    assert [local_311] in candidates
    # the py launcher and `where python` results go before the per-user default install
    assert candidates.index([local_311]) > candidates.index([r"C:\Python312\python.exe"])


def test_python_candidates_without_anything_is_empty():
    assert launcher.python_candidates(None, None, [], None) == []


def test_per_user_python_path():
    assert launcher.per_user_python_exe(None) is None
    path = launcher.per_user_python_exe(r"C:\Users\u\AppData\Local")
    assert path == os.path.join(r"C:\Users\u\AppData\Local", "Programs", "Python", "Python311", "python.exe")


# ---------------------------------------------------------------- stamp and readiness

def _fake_env(root: Path, requirements: str = "playwright==1\nargostranslate==1\n") -> str:
    (root / "requirements.txt").write_text(requirements, encoding="utf-8")
    (root / ".venv" / "Scripts").mkdir(parents=True)
    (root / ".venv" / "Scripts" / "python.exe").write_bytes(b"")
    site = root / ".venv" / "Lib" / "site-packages"
    (site / "playwright").mkdir(parents=True)
    (site / "argostranslate").mkdir(parents=True)
    return launcher.requirements_hash(root / "requirements.txt")


def test_environment_ready_when_stamp_matches(tmp_path):
    digest = _fake_env(tmp_path)
    assert launcher.environment_ready(tmp_path, digest) is False  # no stamp yet
    launcher.write_stamp(tmp_path, digest)
    assert launcher.read_stamp(tmp_path) == digest
    assert launcher.environment_ready(tmp_path, digest) is True


def test_environment_not_ready_after_requirements_change(tmp_path):
    digest = _fake_env(tmp_path)
    launcher.write_stamp(tmp_path, digest)
    (tmp_path / "requirements.txt").write_text("playwright==2\nargostranslate==1\n", encoding="utf-8")
    new_digest = launcher.requirements_hash(tmp_path / "requirements.txt")
    assert new_digest != digest
    assert launcher.environment_ready(tmp_path, new_digest) is False


def test_environment_not_ready_when_critical_package_is_missing(tmp_path):
    digest = _fake_env(tmp_path)
    launcher.write_stamp(tmp_path, digest)
    (tmp_path / ".venv" / "Lib" / "site-packages" / "argostranslate").rmdir()
    assert launcher.environment_ready(tmp_path, digest) is False


def test_environment_not_ready_without_venv_python(tmp_path):
    digest = _fake_env(tmp_path)
    launcher.write_stamp(tmp_path, digest)
    (tmp_path / ".venv" / "Scripts" / "python.exe").unlink()
    assert launcher.environment_ready(tmp_path, digest) is False


def test_stamp_reader_ignores_garbage(tmp_path):
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / launcher.STAMP_NAME).write_bytes(b"\xff\xfe\x00bad")
    assert launcher.read_stamp(tmp_path) is None


def test_provision_returns_without_pip_when_ready(tmp_path, monkeypatch):
    digest = _fake_env(tmp_path)
    launcher.write_stamp(tmp_path, digest)

    def must_not_run(*args, **kwargs):
        raise AssertionError("pip must not run when the stamp matches")

    monkeypatch.setattr(launcher, "run_streamed", must_not_run)
    monkeypatch.setattr(launcher, "run_hidden", must_not_run)
    result = launcher.provision(tmp_path, launcher.Reporter(tmp_path))
    assert result == launcher.venv_python(tmp_path)


def test_provision_without_requirements_is_a_clear_error(tmp_path):
    with pytest.raises(launcher.InstallError, match="requirements.txt"):
        launcher.provision(tmp_path, launcher.Reporter(tmp_path))


def test_reporter_writes_install_log(tmp_path):
    seen = []
    reporter = launcher.Reporter(tmp_path, emit=lambda kind, value: seen.append((kind, value)))
    reporter.status("Шаг")
    reporter.log("строка pip")
    text = (tmp_path / "logs" / launcher.INSTALL_LOG).read_text(encoding="utf-8")
    assert "== Шаг" in text and "строка pip" in text
    assert seen == [("status", "Шаг"), ("log", "строка pip")]


# ---------------------------------------------------------------- finding a running studio

def test_probe_recognises_flowbatch_by_server_header():
    # 1.16.2: the probe reads the real /api/state answer; it must contain "project" or "version".
    httpd = _make_server("FlowBatchLocal/1.16.2 Python/3.11.9", payload={"project": None, "queues": {}})
    try:
        port = httpd.server_address[1]
        assert launcher.probe_studio(port) is True
        assert launcher.find_running_studio([_closed_port(), port]) == port
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_probe_rejects_other_server_on_the_port():
    httpd = _make_server("nginx/1.25")
    try:
        assert launcher.probe_studio(httpd.server_address[1]) is False
        assert launcher.find_running_studio([httpd.server_address[1]]) is None
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_probe_handles_closed_port():
    assert launcher.probe_studio(_closed_port(), timeout=0.3) is False


def test_port_candidates_match_the_server_defaults():
    from flowbatch import web_server

    assert launcher.PORT_CANDIDATES[0] == 8765
    assert tuple(web_server.LOCAL_PORTS) == launcher.PORT_CANDIDATES


def test_studio_url_is_loopback():
    assert launcher.studio_url(8765) == "http://127.0.0.1:8765"


def test_find_chrome_prefers_program_files(tmp_path):
    chrome = tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    chrome.parent.mkdir(parents=True)
    chrome.write_bytes(b"")
    assert launcher.find_chrome({"ProgramFiles": str(tmp_path)}) == str(chrome)


# ---------------------------------------------------------------- packaging contracts

def test_launcher_is_self_contained():
    tree = ast.parse((ROOT / "flowbatch" / "launcher.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "launcher.py must not use relative imports (it is also a PyInstaller script)"
            imported.add((node.module or "").split(".")[0])
    assert "flowbatch" not in imported
    assert not {"torch", "transformers", "chatterbox", "numpy"} & imported


def test_ico_has_the_expected_sizes():
    Image = pytest.importorskip("PIL.Image")
    ico = ROOT / "assets" / "flowbatch.ico"
    assert ico.is_file()
    with Image.open(ico) as image:
        sizes = set(image.info.get("sizes", set()))
    assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= sizes


def test_draw_logo_size():
    pytest.importorskip("PIL")
    assert launcher.draw_logo(64).size == (64, 64)


def test_old_bat_launchers_are_gone_from_the_project():
    # 1.16.2: FlowBatchStudio.exe replaces them; only build_exe.bat remains as a script.
    assert not (ROOT / "run.bat").exists()
    assert not (ROOT / "install.bat").exists()
    assert (ROOT / "build_exe.bat").is_file()


def test_build_script_uses_the_required_pyinstaller_flags():
    text = (ROOT / "build_exe.bat").read_text(encoding="ascii")
    for flag in ("--onefile", "--noconsole", '--icon "%~dp0assets\\flowbatch.ico"', "--name FlowBatchStudio",
                 "flowbatch\\launcher.py"):
        assert flag in text
    assert 'rd /s /q "%~dp0build"' in text and 'rd /s /q "%~dp0dist"' in text
    assert "--hidden-import pystray._win32" in text


def test_build_script_echo_lines_have_no_parentheses():
    # A ')' inside an echo that sits in an `if (...)` block closes the block early and cmd.exe fails
    # with "... was unexpected at this time." Keep parentheses out of echo lines.
    for line in (ROOT / "build_exe.bat").read_text(encoding="ascii").splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("echo"):
            assert "(" not in stripped and ")" not in stripped, stripped
