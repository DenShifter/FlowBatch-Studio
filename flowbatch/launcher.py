"""FlowBatch Studio launcher: one FlowBatchStudio.exe starts and installs everything (no console, no scripts).

The module is deliberately self-contained: standard library only, plus tkinter, pystray and Pillow,
which are needed only by the frozen build. It never imports the ``flowbatch`` package, so the program
code stays as plain .py files next to the exe and an update of the code never requires rebuilding it.

Double-click flow:
  1. a studio already answers on 127.0.0.1 -> open it in Chrome (or the default browser) and exit;
  2. find Python 3.10-3.12 (the local .venv first, then the system), or download and install 3.11.9 quietly;
  3. create .venv and install requirements.txt when the SHA-256 stamp does not match (progress window);
  4. start run.py with pythonw without a console, wait for /api/state, open the browser, show a tray icon.
"""

from __future__ import annotations

import argparse
import ctypes
import json
from ctypes import wintypes
import datetime as _dt
import hashlib
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Sequence

APP_NAME = "FlowBatch Studio"
PORT_CANDIDATES: tuple[int, ...] = (8765, 8766, 8767, 8768, 8769, 8770, 8080)
SERVER_SIGNATURE = "FlowBatchLocal"
STARTUP_TIMEOUT_SEC = 20.0
WATCH_INTERVAL_SEC = 0.5
SHUTDOWN_GRACE_SEC = 2.0  # after POST /api/shutdown the studio exits by itself in about 0.3 s
PYTHON_VERSION = "3.11.9"
PYTHON_INSTALLER_URL = f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-amd64.exe"
PYTHON_MIN: tuple[int, int] = (3, 10)
PYTHON_MAX: tuple[int, int] = (3, 12)
REQUIREMENTS = "requirements.txt"
STAMP_NAME = ".deps_sha256"
CRITICAL_PACKAGES = ("playwright", "argostranslate")
INSTALL_LOG = "install.log"
SERVER_LOG = "server_boot.log"
LAUNCHER_LOG = "launcher.log"
MUTEX_NAME = "Local\\FlowBatchStudio.Launcher"
ERROR_ALREADY_EXISTS = 183
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
# Code packed into the exe by build_exe.bat (PyInstaller --add-data). Only these items are unpacked.
BUNDLE_ITEMS: tuple[str, ...] = (
    "run.py", "flowbatch", "webui", "chrome_extension", "assets", "requirements.txt", "requirements-local-tts.txt",
)
BUNDLE_REQUIRED: tuple[str, ...] = ("run.py", "flowbatch")
APP_VERSION = "1.16.6"
INSTALLED_EXE = "FlowBatchStudio.exe"       # name of the exe inside the installed folder
INSTALL_MARKER = ".flowbatch_installed"     # written by the installer; uninstall deletes only folders that have it
LOCAL_INSTALL_DIR = "FlowBatchStudio"
DATA_FOLDER_NAME = "FlowBatchStudioData"    # default projects/settings folder (same as web_server)
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\FlowBatchStudio"
SHELL_FOLDERS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"
USERS_SID = "*S-1-5-32-545"                 # the built-in «Users» group, works in any Windows language
SHORTCUT_NAME = "FlowBatch Studio.lnk"
BTBN_API = "https://api.github.com/repos/FFmpeg-Builds/FFmpeg-Builds/releases/latest"
# Second source: the GitHub release changes its file name every build, so the link is looked up through the API.
FFMPEG_URLS: tuple[str, ...] = (
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    BTBN_API,
)
FFMPEG_FILES: tuple[str, ...] = ("ffmpeg.exe", "ffprobe.exe")

_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_VERSION_PROBE = "import sys; print('%d.%d.%d' % sys.version_info[:3])"


class InstallError(Exception):
    """A failure with a message that can be shown to the user as is."""


# ---------------------------------------------------------------- paths and stamps

def app_root() -> Path:
    """Folder of the program: the exe's folder when frozen, otherwise the project root."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def venv_dir(root: Path) -> Path:
    return root / ".venv"


def venv_python(root: Path) -> Path:
    return venv_dir(root) / "Scripts" / "python.exe"


def venv_pythonw(root: Path) -> Path:
    return venv_dir(root) / "Scripts" / "pythonw.exe"


def logs_dir(root: Path) -> Path:
    return root / "logs"


def stamp_path(root: Path) -> Path:
    return venv_dir(root) / STAMP_NAME


def requirements_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_stamp(root: Path) -> str | None:
    try:
        return stamp_path(root).read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def write_stamp(root: Path, digest: str) -> None:
    stamp_path(root).write_text(digest + "\n", encoding="ascii")


def critical_packages_present(root: Path) -> bool:
    """Cheap check without starting Python: the package folders must exist in the venv."""
    site = venv_dir(root) / "Lib" / "site-packages"
    return all((site / name).is_dir() for name in CRITICAL_PACKAGES)


def environment_ready(root: Path, digest: str) -> bool:
    """True when the venv exists, the stamp matches requirements.txt and the critical packages are there."""
    return (
        venv_python(root).is_file()
        and read_stamp(root) == digest
        and critical_packages_present(root)
    )


# ---------------------------------------------------------------- Python discovery

def parse_version(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.search(text or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def is_supported(version: tuple[int, ...] | None) -> bool:
    return version is not None and PYTHON_MIN <= tuple(version[:2]) <= PYTHON_MAX


def python_candidates(
    local_app_data: str | None,
    program_files: str | None,
    where_python: Iterable[str] = (),
    py_launcher: str | None = None,
) -> list[list[str]]:
    """Ordered list of interpreter commands to try (the py launcher first, then the system ones)."""
    result: list[list[str]] = []
    seen: set[str] = set()

    def add(argv: list[str]) -> None:
        key = "|".join(os.path.normcase(item) for item in argv)
        if key not in seen:
            seen.add(key)
            result.append(argv)

    if py_launcher:
        for minor in ("11", "10", "12"):
            add([py_launcher, f"-3.{minor}"])
    for path in where_python:
        if path.strip():
            add([path.strip()])
    if local_app_data:
        for minor in ("11", "10", "12"):
            add([os.path.join(local_app_data, "Programs", "Python", f"Python3{minor}", "python.exe")])
    if program_files:
        for minor in ("11", "10", "12"):
            add([os.path.join(program_files, f"Python3{minor}", "python.exe")])
    return result


def per_user_python_exe(local_app_data: str | None) -> str | None:
    if not local_app_data:
        return None
    return os.path.join(local_app_data, "Programs", "Python", "Python311", "python.exe")


# ---------------------------------------------------------------- subprocess helpers

def _hidden_kwargs() -> dict:
    if sys.platform == "win32":
        return {"creationflags": CREATE_NO_WINDOW}
    return {}


def child_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return env


def run_hidden(argv: Sequence[str], timeout: float | None = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        timeout=timeout, text=True, encoding="utf-8", errors="replace", env=child_env(),
        **_hidden_kwargs(),
    )


def probe_python(argv: Sequence[str]) -> tuple[int, int, int] | None:
    """Return the version of an interpreter command when it is supported, otherwise None."""
    try:
        completed = run_hidden([*argv, "-c", _VERSION_PROBE], timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    version = parse_version(completed.stdout)
    return version if is_supported(version) else None


def _where_python() -> list[str]:
    if sys.platform != "win32":
        return []
    try:
        completed = run_hidden(["where", "python"], timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in completed.stdout.splitlines() if line.strip().lower().endswith(".exe")]


def find_base_python() -> list[str] | None:
    """Look for a usable system interpreter. Returns the command prefix or None."""
    py_launcher = shutil.which("py")
    candidates = python_candidates(
        os.environ.get("LOCALAPPDATA"), os.environ.get("ProgramFiles"), _where_python(), py_launcher,
    )
    for argv in candidates:
        if probe_python(argv) is not None:
            return argv
    return None


def usable_venv(root: Path) -> bool:
    interpreter = venv_python(root)
    return interpreter.is_file() and probe_python([str(interpreter)]) is not None


# ---------------------------------------------------------------- logging and reporting

def _stamp_now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


TRACE_NAME = "flowbatch-launcher-trace.log"


def trace(text: str) -> None:
    """One line per startup step in %TEMP%\\flowbatch-launcher-trace.log. Used to find where a start hangs."""
    try:
        with open(Path(tempfile.gettempdir()) / TRACE_NAME, "a", encoding="utf-8") as handle:
            handle.write(f"{_stamp_now()} pid={os.getpid()} {text}\n")
    except OSError:
        pass


def log_launcher(root: Path, text: str) -> None:
    try:
        logs_dir(root).mkdir(parents=True, exist_ok=True)
        with open(logs_dir(root) / LAUNCHER_LOG, "a", encoding="utf-8") as handle:
            handle.write(f"{_stamp_now()} {text}\n")
    except OSError:
        pass


class Reporter:
    """Writes install progress to logs/install.log and forwards it to the UI through ``emit``."""

    def __init__(self, root: Path, emit: Callable[[str, object], None] | None = None) -> None:
        self.root = root
        self._emit = emit or (lambda kind, value: None)

    def _write(self, text: str) -> None:
        try:
            logs_dir(self.root).mkdir(parents=True, exist_ok=True)
            with open(logs_dir(self.root) / INSTALL_LOG, "a", encoding="utf-8") as handle:
                handle.write(f"{_stamp_now()} {text}\n")
        except OSError:
            pass

    def status(self, text: str) -> None:
        self._write(f"== {text}")
        self._emit("status", text)

    def log(self, text: str) -> None:
        self._write(text)
        self._emit("log", text)

    def progress(self, fraction: float | None) -> None:
        self._emit("progress", fraction)


def run_streamed(argv: Sequence[str], cwd: Path, reporter: Reporter) -> int:
    """Run a command and stream its output line by line into the install log and the window."""
    kwargs = _hidden_kwargs()
    process = subprocess.Popen(
        list(argv), cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        bufsize=1, env=child_env(), **kwargs,
    )
    assert process.stdout is not None
    for line in process.stdout:
        line = line.rstrip()
        if line:
            reporter.log(line)
    return process.wait()


def _download(url: str, destination: Path, reporter: Reporter) -> None:
    reporter.status("Скачиваем Python 3.11.9 с python.org…")
    try:
        with urllib.request.urlopen(url, timeout=60) as response, open(destination, "wb") as handle:
            total = int(response.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                reporter.progress(done / total if total else None)
    except OSError as exc:
        raise InstallError(
            f"Не удалось скачать Python {PYTHON_VERSION}: {exc}. Проверьте интернет или установите Python 3.11 "
            "вручную с python.org (отметьте «Add python.exe to PATH»), затем запустите программу снова."
        ) from exc


def install_python_quietly(root: Path, reporter: Reporter) -> list[str]:
    local = os.environ.get("LOCALAPPDATA")
    temp_dir = Path(tempfile.mkdtemp(prefix="flowbatch-python-"))
    installer = temp_dir / f"python-{PYTHON_VERSION}-amd64.exe"
    try:
        _download(PYTHON_INSTALLER_URL, installer, reporter)
        reporter.progress(None)
        reporter.status(f"Устанавливаем Python {PYTHON_VERSION} (тихо, без административных прав)…")
        try:
            completed = subprocess.run(
                [str(installer), "/quiet", "InstallAllUsers=0", "PrependPath=1", "Include_test=0"],
                stdin=subprocess.DEVNULL, timeout=1800, **_hidden_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise InstallError(f"Установщик Python не запустился: {exc}") from exc
        if completed.returncode != 0:
            raise InstallError(f"Установщик Python завершился с кодом {completed.returncode}. См. logs/install.log.")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    installed = per_user_python_exe(local)
    if installed and Path(installed).is_file() and probe_python([installed]) is not None:
        return [installed]
    found = find_base_python()
    if found is None:
        raise InstallError("Python установлен, но интерпретатор 3.10–3.12 не найден. Перезапустите программу.")
    return found


# ---------------------------------------------------------------- provisioning

def provision(root: Path, reporter: Reporter, force: bool = False) -> Path:
    """Create .venv if needed, install requirements.txt, verify it and write the stamp.

    Returns the venv python. Raises InstallError with a user-facing message on failure.
    """
    requirements = root / REQUIREMENTS
    if not requirements.is_file():
        raise InstallError(f"Не найден файл {REQUIREMENTS} в папке программы: {root}")
    digest = requirements_hash(requirements)
    reporter.log(f"requirements.txt SHA-256: {digest}")
    if not force and environment_ready(root, digest):
        reporter.status("Зависимости уже установлены")
        return venv_python(root)

    reporter.status("Ищем Python 3.10–3.12…")
    reporter.progress(None)
    if venv_dir(root).exists() and not usable_venv(root):
        reporter.log("Найдено повреждённое или неподдерживаемое .venv, создаём заново.")
        shutil.rmtree(venv_dir(root), ignore_errors=True)
    if not usable_venv(root):
        base = find_base_python()
        if base is None:
            base = install_python_quietly(root, reporter)
        reporter.status("Создаём окружение .venv…")
        completed = run_streamed([*base, "-m", "venv", str(venv_dir(root))], root, reporter)
        if completed != 0 or not usable_venv(root):
            raise InstallError("Не удалось создать .venv. См. logs/install.log.")

    interpreter = str(venv_python(root))
    reporter.status("Обновляем pip…")
    reporter.progress(None)
    if run_streamed([interpreter, "-m", "pip", "install", "--upgrade", "pip", "--no-input"], root, reporter) != 0:
        reporter.log("Предупреждение: pip не обновился, продолжаем с текущей версией.")

    reporter.status("Устанавливаем зависимости из requirements.txt (может занять несколько минут)…")
    reporter.progress(None)
    code = run_streamed([interpreter, "-m", "pip", "install", "-r", str(requirements), "--no-input"], root, reporter)
    if code != 0:
        raise InstallError(f"pip завершился с ошибкой (код {code}). Проверьте интернет и logs/install.log.")

    reporter.status("Проверяем установленные пакеты…")
    try:
        check = run_hidden([interpreter, "-c", "import " + ", ".join(CRITICAL_PACKAGES)], timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallError(f"Проверка пакетов не выполнилась: {exc}") from exc
    if check.returncode != 0:
        reporter.log(check.stdout.strip())
        raise InstallError("Пакеты установлены не полностью. См. logs/install.log.")
    write_stamp(root, digest)
    reporter.progress(1.0)
    reporter.status("Зависимости установлены")
    return venv_python(root)


# ---------------------------------------------------------------- the studio server

def studio_url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    # 127.0.0.1 must never go through a system proxy.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_studio(port: int, timeout: float = 2.0) -> bool:
    """True only for a real studio: HTTP 200 from /api/state, the FlowBatch Server signature and a JSON object."""
    request = urllib.request.Request(f"{studio_url(port)}/api/state", headers={"Accept": "application/json"})
    try:
        with _no_proxy_opener().open(request, timeout=timeout) as response:
            if response.status != 200:
                return False
            signature = response.headers.get("Server") or ""
            body = response.read()
    except (OSError, ValueError):
        return False
    if not signature.startswith(SERVER_SIGNATURE):
        return False
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return isinstance(data, dict) and ("project" in data or "version" in data)


def find_running_studio(ports: Iterable[int] = PORT_CANDIDATES, timeout: float = 2.0) -> int | None:
    for port in ports:
        if probe_studio(port, timeout=timeout):
            return port
    return None


def wait_for_studio(
    ports: Iterable[int] = PORT_CANDIDATES,
    timeout: float = STARTUP_TIMEOUT_SEC,
    process: subprocess.Popen | None = None,
) -> int | None:
    deadline = time.monotonic() + timeout
    ports = tuple(ports)
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            return None
        port = find_running_studio(ports, timeout=1.0)
        if port is not None:
            return port
        time.sleep(0.3)
    return None


def post_shutdown(port: int, *, confirm: bool, timeout: float = 1.5) -> dict | None:
    """POST /api/shutdown (1.16.2). Returns the JSON answer, or None when the studio did not answer."""
    request = urllib.request.Request(
        f"{studio_url(port)}/api/shutdown",
        data=json.dumps({"confirm": bool(confirm)}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "X-FlowBatch-Action": "shutdown"},
    )
    try:
        with _no_proxy_opener().open(request, timeout=timeout) as response:
            payload = response.read()
    except urllib.error.HTTPError as exc:  # 403 and friends still carry a JSON answer
        payload = exc.read()
    except (OSError, ValueError):
        return None
    try:
        data = json.loads(payload.decode("utf-8") or "{}")
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def wait_for_exit(process: subprocess.Popen | None, timeout: float) -> bool:
    if process is None:
        return True
    try:
        process.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def start_server(root: Path) -> subprocess.Popen:
    interpreter = venv_pythonw(root) if venv_pythonw(root).is_file() else venv_python(root)
    logs_dir(root).mkdir(parents=True, exist_ok=True)
    log = open(logs_dir(root) / SERVER_LOG, "a", encoding="utf-8")
    try:
        log.write(f"\n=== {_stamp_now()} запуск ===\n")
        log.flush()
        env = child_env()
        if has_install_marker(root):
            env["FLOWBATCH_INSTALLED_EXE"] = str(root / INSTALLED_EXE)
        return subprocess.Popen(
            [str(interpreter), str(root / "run.py"), "--no-open"],
            cwd=str(root), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            env=env,
            **({"creationflags": CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32" else {}),
        )
    finally:
        log.close()


def kill_process_tree(pid: int) -> None:
    if sys.platform == "win32":
        try:
            run_hidden(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def find_chrome(environ: dict[str, str] | None = None) -> str | None:
    env = os.environ if environ is None else environ
    relative = os.path.join("Google", "Chrome", "Application", "chrome.exe")
    for base in (env.get("ProgramFiles"), env.get("ProgramFiles(x86)"), env.get("LOCALAPPDATA")):
        if base:
            candidate = os.path.join(base, relative)
            if os.path.isfile(candidate):
                return candidate
    return shutil.which("chrome")


def open_in_browser(url: str) -> str:
    """Open the studio: Chrome first, then the default browser. Returns the way it was opened."""
    chrome = find_chrome()
    if chrome:
        try:
            subprocess.Popen([chrome, url], close_fds=True)
            return "chrome"
        except OSError:
            pass
    try:
        if webbrowser.open(url):
            return "default"
    except Exception:  # noqa: BLE001 - a broken browser registration must not crash the launcher
        pass
    return "failed"


def acquire_single_instance() -> bool:
    """True when this is the first launcher. Keeps the mutex handle for the process lifetime."""
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW(None, False, MUTEX_NAME)
    return ctypes.get_last_error() != ERROR_ALREADY_EXISTS


def show_message(title: str, text: str, yes_no: bool = False) -> bool:
    """Native message box. Returns True for Yes (or OK when yes_no is False)."""
    if sys.platform != "win32":
        sys.stderr.write(f"{title}: {text}\n")
        return False
    flags = 0x10 | (0x4 if yes_no else 0)  # MB_ICONERROR, MB_YESNO
    answer = ctypes.windll.user32.MessageBoxW(0, text, title, flags)
    return answer == 6 if yes_no else True  # IDYES == 6


def open_path(path: Path) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]  # noqa: S606 - our own log and folders
        else:
            subprocess.Popen(["xdg-open", str(path)], close_fds=True)
    except OSError:
        pass


def projects_folder() -> Path:
    folder = Path.home() / "FlowBatchStudioData"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


class StudioController:
    """Owns the server process; used by the tray menu and the startup sequence."""

    def __init__(self, root: Path, on_exit: Callable[[int], None] | None = None) -> None:
        self.root = root
        self.process: subprocess.Popen | None = None
        self.port: int | None = None
        # Called when the server ends on its own (for example after POST /api/shutdown), not when we stop it.
        self.on_exit = on_exit
        self._expected = False
        self._lock = threading.Lock()

    def start(self) -> int | None:
        with self._lock:
            self.stop_locked()
            process = start_server(self.root)
            self.process = process
            self._expected = False
            threading.Thread(target=self._watch, args=(process,), name="flowbatch-watch", daemon=True).start()
            self.port = wait_for_studio(PORT_CANDIDATES, STARTUP_TIMEOUT_SEC, process)
            if self.port is None:
                log_launcher(self.root, "server did not answer /api/state in time")
            return self.port

    def _watch(self, process: subprocess.Popen) -> None:
        # Watchdog (1.16.2): poll the server every WATCH_INTERVAL_SEC; it is a separate thread, the UI never waits on it.
        while True:
            code = process.poll()
            if code is not None:
                break
            time.sleep(WATCH_INTERVAL_SEC)
        if self._expected or process is not self.process:
            return  # we stopped it ourselves (update, restart or tray exit): nothing to report
        log_launcher(self.root, f"server ended on its own with exit code {code}")
        kill_process_tree(process.pid)  # 1.16.2: best effort, leftovers of the server tree
        callback = self.on_exit
        if callback is not None:
            callback(code)

    def stop_locked(self) -> None:
        self._expected = True
        if self.process is not None and self.process.poll() is None:
            kill_process_tree(self.process.pid)
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        self.process = None
        self.port = None

    def stop(self) -> None:
        with self._lock:
            self.stop_locked()

    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None


# ---------------------------------------------------------------- logo (used for the icon, the window and the tray)

def draw_logo(size: int):
    """Graphite rounded square with an acid-lime play mark and timeline. Requires Pillow."""
    from PIL import Image, ImageDraw

    scale = 4
    canvas = size * scale
    image = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    radius = int(canvas * 0.22)
    draw.rounded_rectangle((0, 0, canvas - 1, canvas - 1), radius=radius, fill=(23, 25, 28, 255),
                           outline=(48, 52, 58, 255), width=max(1, canvas // 64))
    lime = (198, 255, 26, 255)

    def p(x: float, y: float) -> tuple[float, float]:
        return (canvas * x, canvas * y)

    draw.polygon([p(0.33, 0.25), p(0.33, 0.59), p(0.70, 0.42)], fill=lime)
    draw.rounded_rectangle((canvas * 0.26, canvas * 0.72, canvas * 0.74, canvas * 0.77),
                           radius=int(canvas * 0.025), fill=lime)
    draw.ellipse((canvas * 0.58, canvas * 0.685, canvas * 0.66, canvas * 0.765), fill=lime)
    return image.resize((size, size), Image.LANCZOS)


# ---------------------------------------------------------------- progress window

class ProgressWindow:
    """Dark progress window. Tk is touched only on the main thread; the worker posts messages."""

    BG = "#0e0f11"
    PANEL = "#17191c"
    TEXT = "#e9ecef"
    MUTED = "#8b939c"
    LIME = "#c6ff1a"
    RED = "#ff7a7a"

    def __init__(self, root: Path, subtitle: str) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.root_path = root
        self.value: object = None
        self.succeeded = False
        self._busy = False
        self._queue: queue.Queue = queue.Queue()
        self._tk = tk
        self.win = tk.Tk()
        self.win.title(APP_NAME)
        self.win.configure(bg=self.BG)
        self.win.resizable(False, False)
        self.win.protocol("WM_DELETE_WINDOW", self._on_close)
        self._photos: list = []
        frame = tk.Frame(self.win, bg=self.BG, padx=24, pady=20)
        frame.pack(fill="both", expand=True)

        head = tk.Frame(frame, bg=self.BG)
        head.pack(fill="x")
        try:
            from PIL import ImageTk

            logo = ImageTk.PhotoImage(draw_logo(56))
            self._photos.append(logo)
            tk.Label(head, image=logo, bg=self.BG).pack(side="left", padx=(0, 14))
            icon = ImageTk.PhotoImage(draw_logo(32))
            self._photos.append(icon)
            self.win.iconphoto(True, icon)
        except Exception:  # noqa: BLE001 - the window works without the logo
            pass
        titles = tk.Frame(head, bg=self.BG)
        titles.pack(side="left", fill="x")
        tk.Label(titles, text=APP_NAME, font=("Segoe UI", 15, "bold"), fg=self.TEXT, bg=self.BG).pack(anchor="w")
        tk.Label(titles, text=subtitle, font=("Segoe UI", 9), fg=self.MUTED, bg=self.BG).pack(anchor="w")

        self.status = tk.Label(frame, text="Подготовка…", font=("Segoe UI", 10), fg=self.TEXT, bg=self.BG,
                               wraplength=460, justify="left", anchor="w")
        self.status.pack(fill="x", pady=(18, 8))

        style = ttk.Style(self.win)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("FB.Horizontal.TProgressbar", troughcolor=self.PANEL, background=self.LIME,
                        bordercolor=self.BG, lightcolor=self.LIME, darkcolor=self.LIME)
        self.bar = ttk.Progressbar(frame, style="FB.Horizontal.TProgressbar", mode="indeterminate", length=460)
        self.bar.pack(fill="x")

        self._log_visible = False
        self.log_box = tk.Text(frame, height=10, width=64, bg=self.PANEL, fg=self.MUTED, relief="flat",
                               font=("Consolas", 8), wrap="none", insertbackground=self.TEXT)
        self.toggle = tk.Button(frame, text="▸ Показать журнал", command=self._toggle_log, relief="flat", bd=0,
                                bg=self.BG, fg=self.MUTED, activebackground=self.BG, activeforeground=self.TEXT,
                                cursor="hand2", anchor="w", font=("Segoe UI", 9))
        self.toggle.pack(fill="x", pady=(10, 0))

        self.buttons = tk.Frame(frame, bg=self.BG)
        self.open_log_button = tk.Button(self.buttons, text="Открыть logs/install.log", command=self._open_log,
                                         relief="flat", bg=self.PANEL, fg=self.TEXT, activebackground=self.PANEL,
                                         padx=14, pady=6, cursor="hand2", font=("Segoe UI", 9))
        self.close_button = tk.Button(self.buttons, text="Закрыть", command=self._close_now, relief="flat",
                                      bg=self.LIME, fg=self.BG, activebackground=self.LIME, padx=14, pady=6,
                                      cursor="hand2", font=("Segoe UI", 9, "bold"))

    # --- thread-safe entry point
    def reporter_for(self, root: Path) -> Reporter:
        return Reporter(root, emit=lambda kind, value: self._queue.put((kind, value)))

    def run(self, work: Callable[[Reporter], object]) -> bool:
        reporter = self.reporter_for(self.root_path)

        def runner() -> None:
            try:
                self.value = work(reporter)
                self._queue.put(("done", None))
            except InstallError as exc:
                log_launcher(self.root_path, f"install failed: {exc}")
                self._queue.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001 - every failure must reach the user with the log
                log_launcher(self.root_path, "install crashed:\n" + traceback.format_exc())
                self._queue.put(("error", f"Неожиданная ошибка: {exc}"))

        self._busy = True
        threading.Thread(target=runner, name="flowbatch-install", daemon=True).start()
        self.win.after(80, self._pump)
        self.win.mainloop()
        return self.succeeded

    # --- main-thread internals
    def _pump(self) -> None:
        try:
            while True:
                kind, value = self._queue.get_nowait()
                if kind == "status":
                    self.status.configure(text=str(value), fg=self.TEXT)
                elif kind == "progress":
                    self._set_progress(value)
                elif kind == "log":
                    self.log_box.insert("end", f"{value}\n")
                    self.log_box.see("end")
                elif kind == "done":
                    self._busy = False
                    self.succeeded = True
                    self._set_progress(1.0)
                    self.status.configure(text="Готово", fg=self.LIME)
                    self.win.after(600, self._close_now)
                    return
                elif kind == "error":
                    self._busy = False
                    self._show_error(str(value))
                    return
        except queue.Empty:
            pass
        self.win.after(80, self._pump)

    def _set_progress(self, value: object) -> None:
        if value is None:
            self.bar.configure(mode="indeterminate")
            self.bar.start(12)
        else:
            self.bar.stop()
            self.bar.configure(mode="determinate", maximum=100, value=max(0.0, min(1.0, float(value))) * 100)

    def _show_error(self, text: str) -> None:
        self.bar.stop()
        self.bar.configure(mode="determinate", value=0)
        self.status.configure(text=text, fg=self.RED)
        if not self._log_visible:
            self._toggle_log()
        self.buttons.pack(fill="x", pady=(14, 0))
        self.open_log_button.pack(side="left")
        self.close_button.pack(side="right")

    def _toggle_log(self) -> None:
        self._log_visible = not self._log_visible
        if self._log_visible:
            self.log_box.pack(fill="both", pady=(6, 0))
            self.toggle.configure(text="▾ Скрыть журнал")
        else:
            self.log_box.pack_forget()
            self.toggle.configure(text="▸ Показать журнал")

    def _open_log(self) -> None:
        path = logs_dir(self.root_path) / INSTALL_LOG
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.touch()
        open_path(path)

    def _on_close(self) -> None:
        if not self._busy:
            self._close_now()

    def _close_now(self) -> None:
        try:
            self.win.destroy()
        except self._tk.TclError:
            pass


# ---------------------------------------------------------------- program folder: folder mode and one-file mode (1.16.2)

def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> Path | None:
    """Folder with the program code packed into the exe (PyInstaller's _MEIPASS), or None when running from source."""
    meipass = getattr(sys, "_MEIPASS", None)
    return Path(meipass) if meipass else None


def has_program(folder: Path) -> bool:
    return (folder / "run.py").is_file() and (folder / "flowbatch").is_dir()


@dataclass(frozen=True)
class StartPlan:
    """What the exe does on start (1.16.2). «folder»: program code next to the exe. «wizard»: run the installer first."""

    mode: str                 # "source" | "folder" | "wizard" | "missing"
    root: Path | None


def plan_start(*, frozen: bool, exe: Path | None, bundle: Path | None, source_root: Path) -> StartPlan:
    """Program code next to the exe is used as it is and never overwritten. Without it the installer wizard opens."""
    if not frozen:
        return StartPlan(mode="source", root=source_root)
    if exe is None:
        return StartPlan(mode="missing", root=None)
    exe_dir = exe.resolve().parent
    if has_program(exe_dir):
        return StartPlan(mode="folder", root=exe_dir)
    if bundle is None or not (bundle / "run.py").is_file():
        return StartPlan(mode="missing", root=None)
    return StartPlan(mode="wizard", root=None)


@dataclass(frozen=True)
class WizardResult:
    install_dir: Path
    desktop: bool
    start_menu: bool
    launch: bool


def default_install_dir() -> Path:
    """%LOCALAPPDATA%\\FlowBatchStudio: the default of the wizard. No administrator rights needed."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / LOCAL_INSTALL_DIR


def studio_data_dir() -> Path:
    """Projects and settings live here, outside the program folder (default location)."""
    return Path.home() / DATA_FOLDER_NAME


def folder_writable(path: Path) -> bool:
    """True when files can be created in path (or in its nearest existing parent)."""
    probe = Path(path)
    while not probe.exists():
        if probe.parent == probe:
            return False
        probe = probe.parent
    if not probe.is_dir():
        return False
    try:
        fd, name = tempfile.mkstemp(prefix=".fb-write-test-", dir=str(probe))
        os.close(fd)
        os.remove(name)
        return True
    except OSError:
        return False


def validate_install_dir(text: str) -> tuple[Path | None, str]:
    raw = str(text or "").strip().strip('"').strip()
    if not raw:
        return None, "Укажите папку для установки."
    path = Path(raw)
    if not path.is_absolute():
        return None, "Нужен полный путь, например C:\\Program Files\\FlowBatchStudio."
    if path.parent == path:
        return None, "Нельзя устанавливать прямо в корень диска. Выберите отдельную папку."
    return path, ""


def folder_step_status(text: str) -> tuple[Path | None, str]:
    """Checks the folder the user typed: the path itself and whether Windows will ask for administrator rights."""
    path, error = validate_install_dir(text)
    if path is None:
        return None, error
    if folder_writable(path):
        return path, "Папка доступна без прав администратора."
    return path, "Нужны права администратора: при установке Windows покажет запрос (UAC)."


def has_install_marker(folder: Path) -> bool:
    return (Path(folder) / INSTALL_MARKER).is_file()


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


SEE_MASK_NOCLOSEPROCESS = 0x00000040
COINIT_APARTMENTTHREADED = 0x2
ERROR_CANCELLED = 1223


def run_elevated(argv: Sequence[str]) -> int:
    """Start argv with administrator rights (UAC prompt), wait for it and return its exit code."""
    if sys.platform != "win32":
        raise InstallError("повышение прав доступно только в Windows")
    info = _SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    info.fMask = SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = str(argv[0])
    info.lpParameters = subprocess.list2cmdline([str(item) for item in argv[1:]])
    info.nShow = 0  # SW_HIDE: the child has no window of its own
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    # The copy runs on a worker thread, where COM is not initialised by default. The UAC prompt
    # (ShellExecuteEx «runas») needs COM, so the apartment is set up here and released afterwards.
    ole32 = ctypes.windll.ole32
    com_code = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    com_ready = com_code in (0, 1)  # S_OK or S_FALSE: this thread now has COM and must call CoUninitialize
    try:
        if not shell32.ShellExecuteExW(ctypes.byref(info)):
            code = ctypes.GetLastError()
            if code == ERROR_CANCELLED:
                raise InstallError("установка отменена: нужны права администратора")
            raise InstallError(f"не удалось запросить права администратора (код {code})")
        trace("UAC accepted, elevated copy is running")
        kernel32.WaitForSingleObject(info.hProcess, 0xFFFFFFFF)
        exit_code = wintypes.DWORD(0)
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code))
        kernel32.CloseHandle(info.hProcess)
        return int(exit_code.value)
    finally:
        if com_ready:
            ole32.CoUninitialize()


def extract_bundle(bundle: Path, root: Path) -> None:
    """Copy the program code from the exe into root. Only the program items are replaced; .venv, logs, tts_local stay."""
    root.mkdir(parents=True, exist_ok=True)
    for name in BUNDLE_ITEMS:
        source = bundle / name
        target = root / name
        if source.is_dir():
            if target.exists():
                try:
                    shutil.rmtree(target)  # an older copy of the code is replaced completely
                except OSError as exc:
                    raise InstallError(f"не удалось заменить {name}: закройте FlowBatch Studio и повторите ({exc})") from exc
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        elif source.is_file():
            shutil.copy2(source, target)
        elif name in BUNDLE_REQUIRED:
            raise InstallError(f"в FlowBatchStudio.exe нет файла {name}. Скачайте программу заново.")


def grant_users_modify(folder: Path) -> None:
    """Let ordinary users write into the program folder (logs, tts_local, .venv), so the studio runs without admin rights."""
    try:
        completed = run_hidden(["icacls", str(folder), "/grant", f"{USERS_SID}:(OI)(CI)M", "/T", "/C"], timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallError(f"не удалось выдать права на папку: {exc}") from exc
    if completed.returncode != 0:
        raise InstallError(f"icacls не выдал права на папку (код {completed.returncode})")


def _copy_exe_with_retries(source: Path, destination: Path, attempts: int = 60, delay: float = 0.5) -> None:
    """The old exe stays locked for a moment after the studio stops (its tray launcher is still exiting)."""
    last: OSError | None = None
    for _ in range(attempts):
        try:
            shutil.copy2(source, destination)
            return
        except PermissionError as exc:
            last = exc
            time.sleep(delay)
    raise InstallError(f"старая версия всё ещё занята, закройте FlowBatch Studio и повторите ({last})")


def existing_install_version(folder: Path) -> str | None:
    """Version written by an earlier install into folder, or None when there is no install there."""
    marker = Path(folder) / INSTALL_MARKER
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return str(data.get("version") or "?") if isinstance(data, dict) else None


def install_files(target: Path, source_exe: Path, grant_users: bool) -> None:
    """Copy the program into target. Runs in-process, or in the elevated child for protected folders."""
    bundle = bundle_dir()
    if bundle is None:
        raise InstallError("в программе нет файлов для установки")
    target.mkdir(parents=True, exist_ok=True)
    extract_bundle(bundle, target)
    exe_target = target / INSTALLED_EXE
    if Path(source_exe).resolve() != exe_target.resolve():
        _copy_exe_with_retries(Path(source_exe), exe_target)
    (target / INSTALL_MARKER).write_text(
        json.dumps({"version": APP_VERSION, "exe": INSTALLED_EXE}, ensure_ascii=False), encoding="utf-8",
    )
    if grant_users:
        grant_users_modify(target)


def run_install_job(target: Path, source_exe: Path, grant_users: bool) -> int:
    """Exit code for the file copy: 0 when everything is in place, 1 otherwise (the reason goes to logs/launcher.log)."""
    try:
        install_files(Path(target), Path(source_exe), grant_users)
        return 0
    except (OSError, InstallError):
        log_launcher(Path(target), "installation failed:\n" + traceback.format_exc())
        return 1


def stop_studio_for_install(confirm: Callable[[str], bool] | None = None, wait_sec: float = 15.0) -> None:
    """Stops a running studio before files are replaced. Asks first when work is running (confirm returns True to go on)."""
    port = find_running_studio()
    if port is None:
        return
    answer = post_shutdown(port, confirm=False)
    if answer and answer.get("needs_confirmation"):
        busy = ", ".join(answer.get("busy") or []) or "задачи"
        if confirm is not None and not confirm(busy):
            raise InstallError("обновление отменено: программа продолжает работать")
        post_shutdown(port, confirm=True)
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        if find_running_studio([port], timeout=0.5) is None:
            return
        time.sleep(0.5)
    raise InstallError("FlowBatch Studio не остановилась. Закройте её и повторите установку.")


def install_program(result: WizardResult, source_exe: Path, confirm_stop: Callable[[str], bool] | None = None) -> None:
    """Everything the wizard's «Установить» button does. Shortcuts and the uninstall entry are made by the
    normal user (not the elevated child), so they land in that user's profile."""
    target = result.install_dir
    stop_studio_for_install(confirm_stop)
    if folder_writable(target):
        trace(f"copy without UAC into {target}")
        code = run_install_job(target, source_exe, grant_users=False)
    else:
        trace(f"copy with UAC into {target}: waiting for the Windows prompt")
        code = run_elevated([str(source_exe), "--install-job", "--target", str(target),
                             "--source", str(source_exe), "--grant-users"])
    trace(f"copy finished with code {code}")
    if code != 0:
        raise InstallError(f"не удалось установить в {target}. Журнал: {Path(target) / 'logs' / LAUNCHER_LOG}")
    exe_target = target / INSTALLED_EXE
    try:
        register_uninstall(exe_target, target)
    except (OSError, ImportError) as exc:
        log_launcher(target, f"uninstall entry not written: {exc}")
    if result.desktop and not create_shortcut(exe_target, target, known_folder("Desktop") / SHORTCUT_NAME):
        log_launcher(target, "desktop shortcut was not created")
    if result.start_menu and not create_shortcut(exe_target, target, known_folder("Programs") / SHORTCUT_NAME):
        log_launcher(target, "start menu shortcut was not created")


def register_uninstall(install_exe: Path, install_dir: Path) -> None:
    """Entry in «Программы и компоненты» for the current user (HKCU, no administrator rights needed)."""
    import winreg

    values = [
        ("DisplayName", winreg.REG_SZ, APP_NAME),
        ("DisplayVersion", winreg.REG_SZ, APP_VERSION),
        ("Publisher", winreg.REG_SZ, "FlowBatch"),
        ("InstallLocation", winreg.REG_SZ, str(install_dir)),
        ("DisplayIcon", winreg.REG_SZ, f"{install_exe},0"),
        ("UninstallString", winreg.REG_SZ, f'"{install_exe}" --uninstall'),
        ("NoModify", winreg.REG_DWORD, 1),
        ("NoRepair", winreg.REG_DWORD, 1),
    ]
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY, 0, winreg.KEY_WRITE) as key:
        for name, kind, value in values:
            winreg.SetValueEx(key, name, 0, kind, value)


def unregister_uninstall() -> None:
    try:
        import winreg
    except ImportError:
        return
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except OSError:
        pass


def known_folder(name: str) -> Path:
    """Desktop or Start menu folder of the current user (Shell Folders), with a plain fallback."""
    fallback = {
        "Desktop": Path.home() / "Desktop",
        "Programs": Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    }[name]
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SHELL_FOLDERS_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, name)
        return Path(os.path.expandvars(str(value)))
    except (ImportError, OSError, KeyError, TypeError, ValueError):
        return fallback


def remove_shortcuts() -> None:
    for name in ("Desktop", "Programs"):
        try:
            (known_folder(name) / SHORTCUT_NAME).unlink()
        except OSError:
            pass


def shortcut_script(target: Path, working: Path, link_path: Path) -> str:
    """PowerShell with WScript.Shell that writes one .lnk file. Apostrophes are doubled for PowerShell."""
    def quoted(value: object) -> str:
        return str(value).replace("'", "''")

    return (
        f"$link = (New-Object -ComObject WScript.Shell).CreateShortcut('{quoted(link_path)}');"
        f"$link.TargetPath = '{quoted(target)}';"
        f"$link.WorkingDirectory = '{quoted(working)}';"
        f"$link.IconLocation = '{quoted(target)},0';"
        "$link.Save()"
    )


def create_shortcut(target: Path, working: Path, link_path: Path) -> bool:
    if sys.platform != "win32":
        return False
    try:
        completed = run_hidden(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
             shortcut_script(target, working, link_path)],
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def start_detached(exe: Path, cwd: Path | None, args: Sequence[str] = ()) -> None:
    flags = (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP) if sys.platform == "win32" else 0
    subprocess.Popen(
        [str(exe), *args], cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, creationflags=flags,
    )


def schedule_folder_removal(folder: Path) -> bool:
    """Deletes the program folder after this exe has exited (a small .cmd waits a few seconds, then rd /s /q)."""
    if not has_install_marker(folder):
        return False
    temp = Path(tempfile.gettempdir())
    script = temp / f"flowbatch-remove-{os.getpid()}.cmd"
    script.write_text(
        "@echo off\r\nchcp 65001 >nul\r\nping -n 4 127.0.0.1 >nul\r\n"
        f'rd /s /q "{folder}"\r\ndel "%~f0"\r\n',
        encoding="utf-8",
    )
    subprocess.Popen(["cmd.exe", "/c", str(script)], cwd=str(temp),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=CREATE_NO_WINDOW, close_fds=True)
    return True


def remove_install_dir(folder: Path) -> bool:
    """Refuses to touch any folder without our install marker."""
    return schedule_folder_removal(Path(folder))


def stop_running_studio(wait_sec: float = 10.0) -> None:
    port = find_running_studio()
    if port is None:
        return
    post_shutdown(port, confirm=True)
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        if find_running_studio([port], timeout=0.5) is None:
            return
        time.sleep(0.5)


def run_uninstall(exe: Path) -> int:
    """«Удалить» from «Программы и компоненты» (exe --uninstall). Asks twice; projects are kept unless the user says so."""
    install_dir = exe.parent
    if not show_message(APP_NAME, f"Удалить FlowBatch Studio из папки:\n{install_dir}?", yes_no=True):
        return 0
    remove_data = show_message(
        APP_NAME,
        f"Удалить также проекты и настройки?\n\nПапка по умолчанию: {studio_data_dir()}\n\n"
        "«Нет» сохранит их.",
        yes_no=True,
    )
    stop_running_studio()
    remove_shortcuts()
    unregister_uninstall()
    if remove_data:
        shutil.rmtree(studio_data_dir(), ignore_errors=True)
    if not has_install_marker(install_dir):
        show_message(APP_NAME, "Эта папка не похожа на установку FlowBatch Studio. Файлы программы не тронуты, "
                               "удалите папку вручную.")
        return 1
    try:
        if folder_writable(install_dir):
            removed = remove_install_dir(install_dir)
        else:
            removed = run_elevated([str(exe), "--remove-dir-job", "--target", str(install_dir)]) == 0
    except InstallError as exc:
        show_message(APP_NAME, f"Не удалось удалить папку программы: {exc}")
        return 1
    if not removed:
        show_message(APP_NAME, f"Не удалось удалить папку программы:\n{install_dir}")
        return 1
    show_message(APP_NAME, "FlowBatch Studio удалена.")
    return 0


PAGE_WELCOME, PAGE_FOLDER, PAGE_INSTALL, PAGE_DONE = range(4)


class WizardFlow:
    """Wizard logic without Tk: which page is open, what was chosen, what happens on each button.
    The Tk window (InstallWizard) only shows this state and calls these methods."""

    def __init__(self, default_dir: Path) -> None:
        self.existing_version = existing_install_version(default_dir)
        self.page = PAGE_WELCOME
        self.folder_text = str(default_dir)
        self.desktop = True
        self.start_menu = True
        self.launch = True
        self.target: Path | None = None
        self.error = ""

    def hint(self) -> str:
        return folder_step_status(self.folder_text)[1]

    def browse_result(self, chosen: str) -> str:
        """The user picked a parent folder; the program goes into a «FlowBatchStudio» folder inside it."""
        return str(Path(chosen) / "FlowBatchStudio")

    def next_from_welcome(self) -> None:
        self.page = PAGE_FOLDER

    def submit_folder(self) -> bool:
        path, error = validate_install_dir(self.folder_text)
        if path is None:
            self.error = error
            return False
        self.target = path
        self.error = ""
        self.page = PAGE_INSTALL
        return True

    def result(self) -> WizardResult:
        if self.target is None:
            raise InstallError("папка установки не выбрана")
        return WizardResult(self.target, self.desktop, self.start_menu, self.launch)

    def install_finished(self, error: str | None) -> None:
        if error:
            self.error = error
            self.page = PAGE_FOLDER  # back to the folder page, so the user can pick another one
        else:
            self.page = PAGE_DONE

    def back(self) -> None:
        if self.page == PAGE_FOLDER:
            self.page = PAGE_WELCOME


class InstallWizard:
    """Tk window for WizardFlow (1.16.2). Tk runs on this thread; the installer runs in a worker thread."""

    def __init__(self, flow: WizardFlow, installer: Callable[[WizardResult], None]) -> None:
        import tkinter as tk

        self.flow = flow
        self._installer = installer
        self._queue: queue.Queue = queue.Queue()
        self.outcome: WizardResult | None = None
        self._busy = False
        self.root = tk.Tk()  # raises TclError when there is no display
        self.root.title(f"{APP_NAME} {APP_VERSION}: установка")
        self.root.configure(bg=ProgressWindow.BG)
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self._cancel)
        self.dir_var = tk.StringVar(master=self.root, value=flow.folder_text)
        self.desktop_var = tk.BooleanVar(master=self.root, value=True)
        self.menu_var = tk.BooleanVar(master=self.root, value=True)
        self.launch_var = tk.BooleanVar(master=self.root, value=True)
        self.hint_var = tk.StringVar(master=self.root, value="")
        self.error_var = tk.StringVar(master=self.root, value="")
        self.done_var = tk.StringVar(master=self.root, value="")
        self.dir_var.trace_add("write", lambda *_: self._sync_hint())

        body = tk.Frame(self.root, bg=ProgressWindow.BG)
        body.pack(fill="both", expand=True, padx=26, pady=20)
        self._pages = {
            PAGE_WELCOME: self._page_welcome(body),
            PAGE_FOLDER: self._page_folder(body),
            PAGE_INSTALL: self._page_install(body),
            PAGE_DONE: self._page_done(body),
        }
        footer = tk.Frame(self.root, bg=ProgressWindow.BG)
        footer.pack(fill="x", padx=26, pady=(0, 18))
        self.cancel_btn = self._button(footer, "Отмена", self._cancel)
        self.cancel_btn.pack(side="right", padx=(8, 0))
        self.next_btn = self._button(footer, "Далее", self._next, primary=True)
        self.next_btn.pack(side="right")
        self.back_btn = self._button(footer, "Назад", self._back)
        self.back_btn.pack(side="left")
        self._show()

    # widgets -----------------------------------------------------------------
    def _label(self, parent, text: str = "", *, size: int = 10, color: str | None = None, variable=None, wrap: int = 480):
        import tkinter as tk
        kwargs = dict(bg=ProgressWindow.BG, fg=color or ProgressWindow.TEXT, font=("Segoe UI", size),
                      justify="left", wraplength=wrap, anchor="w")
        if variable is not None:
            return tk.Label(parent, textvariable=variable, **kwargs)
        return tk.Label(parent, text=text, **kwargs)

    def _button(self, parent, text: str, command, primary: bool = False):
        import tkinter as tk
        return tk.Button(parent, text=text, command=command, font=("Segoe UI", 10), width=12,
                         bg=ProgressWindow.LIME if primary else ProgressWindow.PANEL,
                         fg="#0e0f11" if primary else ProgressWindow.TEXT, relief="flat", activebackground=ProgressWindow.MUTED)

    def _page_welcome(self, parent):
        import tkinter as tk
        frame = tk.Frame(parent, bg=ProgressWindow.BG)
        title = f"Обновление {APP_NAME} до {APP_VERSION}" if self.flow.existing_version else f"Установка {APP_NAME} {APP_VERSION}"
        self._label(frame, title, size=16, color=ProgressWindow.LIME).pack(anchor="w", pady=(0, 12))
        if self.flow.existing_version:
            self._label(frame, f"Найдена установленная версия {self.flow.existing_version}. Файлы программы будут заменены. "
                               "Проекты, настройки, FFmpeg и окружение Python сохранятся.\n\n").pack(anchor="w")
        self._label(frame, "Программа будет скопирована в выбранную папку. Проекты и настройки хранятся отдельно, "
                           f"в папке {DATA_FOLDER_NAME} в вашем профиле.\n\nЕсли программа уже стоит в этой папке, "
                           "её файлы обновятся, а окружение Python и FFmpeg сохранятся.").pack(anchor="w")
        return frame

    def _page_folder(self, parent):
        import tkinter as tk
        frame = tk.Frame(parent, bg=ProgressWindow.BG)
        self._label(frame, "Папка установки", size=12, color=ProgressWindow.LIME).pack(anchor="w", pady=(0, 8))
        row = tk.Frame(frame, bg=ProgressWindow.BG)
        row.pack(fill="x")
        entry = tk.Entry(row, textvariable=self.dir_var, width=48, font=("Segoe UI", 10))
        entry.pack(side="left", fill="x", expand=True)
        self._button(row, "Обзор…", self._browse).pack(side="left", padx=(8, 0))
        self._label(frame, variable=self.hint_var, color=ProgressWindow.MUTED).pack(anchor="w", pady=(6, 0))
        self._label(frame, variable=self.error_var, color=ProgressWindow.RED).pack(anchor="w", pady=(6, 0))
        tk.Checkbutton(frame, text="Ярлык на рабочем столе", variable=self.desktop_var, bg=ProgressWindow.BG,
                       fg=ProgressWindow.TEXT, selectcolor=ProgressWindow.PANEL, activebackground=ProgressWindow.BG,
                       font=("Segoe UI", 10)).pack(anchor="w", pady=(16, 0))
        tk.Checkbutton(frame, text="Ярлык в меню «Пуск»", variable=self.menu_var, bg=ProgressWindow.BG,
                       fg=ProgressWindow.TEXT, selectcolor=ProgressWindow.PANEL, activebackground=ProgressWindow.BG,
                       font=("Segoe UI", 10)).pack(anchor="w")
        return frame

    def _page_install(self, parent):
        import tkinter as tk
        frame = tk.Frame(parent, bg=ProgressWindow.BG)
        self._label(frame, "Копирование файлов…", size=12, color=ProgressWindow.LIME).pack(anchor="w", pady=(0, 8))
        self._label(frame, "Если папка защищена, Windows покажет запрос администратора (UAC). Если окна запроса не видно, "
                           "проверьте панель задач: оно может быть позади. "
                           "Python-окружение и зависимости установятся при первом запуске, в окне прогресса.").pack(anchor="w")
        return frame

    def _page_done(self, parent):
        import tkinter as tk
        frame = tk.Frame(parent, bg=ProgressWindow.BG)
        self._label(frame, "Установка завершена", size=14, color=ProgressWindow.LIME).pack(anchor="w", pady=(0, 8))
        self._label(frame, variable=self.done_var).pack(anchor="w")
        tk.Checkbutton(frame, text="Запустить FlowBatch Studio сейчас", variable=self.launch_var, bg=ProgressWindow.BG,
                       fg=ProgressWindow.TEXT, selectcolor=ProgressWindow.PANEL, activebackground=ProgressWindow.BG,
                       font=("Segoe UI", 10)).pack(anchor="w", pady=(16, 0))
        return frame

    # behaviour ---------------------------------------------------------------
    def _sync_hint(self) -> None:
        self.flow.folder_text = self.dir_var.get()
        self.hint_var.set(self.flow.hint())

    def _show(self) -> None:
        for page, frame in self._pages.items():
            if page == self.flow.page:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        page = self.flow.page
        self.back_btn.configure(state="normal" if page == PAGE_FOLDER and not self._busy else "disabled")
        self.cancel_btn.configure(state="disabled" if self._busy else "normal")
        labels = {PAGE_WELCOME: "Далее", PAGE_FOLDER: "Установить", PAGE_INSTALL: "Установка…", PAGE_DONE: "Готово"}
        self.next_btn.configure(text=labels[page], state="disabled" if self._busy else "normal")
        self.error_var.set(self.flow.error)
        if page == PAGE_FOLDER:
            self._sync_hint()
        if page == PAGE_DONE:
            self.done_var.set(f"Программа установлена в папку:\n{self.flow.target}")

    def _browse(self) -> None:
        from tkinter import filedialog
        chosen = filedialog.askdirectory(parent=self.root, title="Выберите папку, внутри будет создана FlowBatchStudio")
        if chosen:
            self.dir_var.set(self.flow.browse_result(chosen))

    def _next(self) -> None:
        page = self.flow.page
        if page == PAGE_WELCOME:
            self.flow.next_from_welcome()
            self._show()
        elif page == PAGE_FOLDER:
            self.flow.desktop = self.desktop_var.get()
            self.flow.start_menu = self.menu_var.get()
            self.flow.folder_text = self.dir_var.get()
            if not self.flow.submit_folder():
                self.error_var.set(self.flow.error)
                return
            self._start_install(self.flow.result())
        elif page == PAGE_DONE:
            self.flow.launch = self.launch_var.get()
            self.outcome = self.flow.result()
            self.root.destroy()

    def _back(self) -> None:
        self.flow.back()
        self._show()

    def _cancel(self) -> None:
        if self._busy:
            return
        self.outcome = None
        self.root.destroy()

    def _start_install(self, result: WizardResult) -> None:
        self._busy = True
        self.flow.page = PAGE_INSTALL
        self._show()

        def worker() -> None:
            try:
                self._installer(result)
            except InstallError as exc:
                self._queue.put(str(exc))
            except Exception as exc:  # noqa: BLE001 - shown to the user, the log has the traceback in launcher.log
                self._queue.put(f"непредвиденная ошибка: {exc}")
            else:
                self._queue.put(None)

        threading.Thread(target=worker, name="flowbatch-install", daemon=True).start()
        self.root.after(150, self._poll)

    def _poll(self) -> None:
        try:
            error = self._queue.get_nowait()
        except queue.Empty:
            self.root.after(150, self._poll)
            return
        self._busy = False
        self.flow.install_finished(error)
        self._show()

    def run(self) -> WizardResult | None:
        self.root.mainloop()
        return self.outcome


def run_silent_install(target: Path, source_exe: Path, relaunch: bool) -> int:
    """--silent-install (in-app update): no window, no shortcuts change, the installed copy is started at the end."""
    try:
        install_program(WizardResult(target, desktop=False, start_menu=False, launch=False), source_exe)
    except InstallError as exc:
        log_launcher(target, f"silent install failed: {exc}")
        return 1
    if relaunch:
        start_detached(target / INSTALLED_EXE, target, [])
    return 0


def run_setup_wizard(exe: Path) -> int:
    """Shows the installer wizard and, when the user agrees, starts the installed copy."""
    def ask_stop(busy: str) -> bool:
        return show_message(
            APP_NAME,
            f"Сейчас выполняется: {busy}.\n\nОстановить эти задачи и обновить программу?",
            yes_no=True,
        )

    def installer(result: WizardResult) -> None:
        install_program(result, exe, confirm_stop=ask_stop)

    default = default_install_dir()
    flow = WizardFlow(default)
    try:
        trace("creating window")
        outcome = InstallWizard(flow, installer).run()
        trace(f"window closed, outcome={outcome}")
    except Exception:  # noqa: BLE001 - no display or no Tk: install with the default options, no window
        trace("window failed:\n" + traceback.format_exc())
        log_launcher(exe.parent, "setup window unavailable, installing with the default options:\n"
                                 + traceback.format_exc())
        try:
            installer(WizardResult(default, True, True, True))
        except InstallError as exc:
            show_message(APP_NAME, str(exc))
            return 1
        outcome = WizardResult(default, True, True, True)
    if outcome is None:
        return 1
    if outcome.launch:
        start_detached(outcome.install_dir / INSTALLED_EXE, outcome.install_dir, ["--first-run"])
    return 0


def ffmpeg_available(root: Path) -> bool:
    return (root / "bin" / "ffmpeg.exe").is_file() or shutil.which("ffmpeg") is not None


def download_ffmpeg(root: Path, reporter: Reporter, url: str, opener=urllib.request.urlopen, verify: bool = True) -> None:
    """Download one FFmpeg build and keep only ffmpeg.exe and ffprobe.exe from its bin folder."""
    bin_dir = root / "bin"
    reporter.status("Скачиваем FFmpeg для монтажа…")
    with tempfile.TemporaryDirectory(prefix="flowbatch-ffmpeg-") as temp:
        archive = Path(temp) / "ffmpeg.zip"
        try:
            with opener(url, timeout=60) as response, open(archive, "wb") as handle:
                total = int(response.headers.get("Content-Length") or 0)
                done = 0
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    done += len(chunk)
                    reporter.progress(done / total if total else None)
        except OSError as exc:
            raise InstallError(f"не удалось скачать FFmpeg: {exc}") from exc
        try:
            archive_zip = zipfile.ZipFile(archive)
        except zipfile.BadZipFile as exc:
            raise InstallError("архив FFmpeg повреждён") from exc
        with archive_zip:
            found: dict[str, zipfile.ZipInfo] = {}
            for info in archive_zip.infolist():
                parts = info.filename.replace("\\", "/").split("/")
                if len(parts) >= 2 and parts[-2].lower() == "bin" and parts[-1].lower() in FFMPEG_FILES:
                    found[parts[-1].lower()] = info
            if "ffmpeg.exe" not in found:
                raise InstallError("в архиве нет ffmpeg.exe")
            bin_dir.mkdir(parents=True, exist_ok=True)
            for name, info in found.items():
                # The target name is fixed: nothing from inside the archive chooses a path.
                with archive_zip.open(info) as source, open(bin_dir / name, "wb") as target:
                    shutil.copyfileobj(source, target)
    reporter.progress(None)
    if verify:
        try:
            completed = run_hidden([str(bin_dir / "ffmpeg.exe"), "-version"], timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            raise InstallError(f"ffmpeg.exe не запускается: {exc}") from exc
        if completed.returncode != 0:
            raise InstallError("ffmpeg.exe скачан, но не запускается")


def studio_settings_path() -> Path:
    """Default data folder of the studio (run.py --workspace is not used by the one-file launcher)."""
    return Path.home() / "FlowBatchStudioData" / "settings.json"


def save_ffmpeg_path(ffmpeg_exe: Path, settings_path: Path | None = None) -> bool:
    """Write ffmpeg_path into settings.json, keeping every other key. Skipped when the file cannot be read."""
    path = settings_path or studio_settings_path()
    settings: dict = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            return False  # never overwrite a settings file we could not read
        if not isinstance(loaded, dict):
            return False
        settings = loaded
    settings["ffmpeg_path"] = str(ffmpeg_exe)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        return False
    return True


def btbn_asset_url(opener=urllib.request.urlopen) -> str:
    """Download link of the current win64 GPL build from the latest release (GitHub asks for a User-Agent)."""
    request = urllib.request.Request(
        BTBN_API, headers={"User-Agent": "FlowBatchStudio", "Accept": "application/vnd.github+json"},
    )
    try:
        with opener(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallError(f"не удалось узнать адрес FFmpeg на GitHub: {exc}") from exc
    for asset in (data.get("assets") or []) if isinstance(data, dict) else []:
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if re.match(r"^ffmpeg-.*-win64-gpl\.zip$", name) and url.startswith("https://github.com/"):
            return url
    raise InstallError("на GitHub не найден архив ffmpeg win64-gpl")


def ensure_ffmpeg(root: Path, reporter: Reporter, urls: Sequence[str] = FFMPEG_URLS,
                  opener=urllib.request.urlopen, verify: bool = True,
                  settings_path: Path | None = None) -> bool:
    """Make sure FFmpeg exists. Never raises: a failed download is logged, the studio still starts."""
    if ffmpeg_available(root):
        return True
    for url in urls:
        try:
            if url == BTBN_API:
                url = btbn_asset_url(opener)
            download_ffmpeg(root, reporter, url, opener=opener, verify=verify)
            save_ffmpeg_path(root / "bin" / "ffmpeg.exe", settings_path)
            reporter.status("FFmpeg установлен")
            return True
        except InstallError as exc:
            reporter.log(f"FFmpeg: {url}: {exc}")
    reporter.log("FFmpeg не установлен автоматически. Положите ffmpeg.exe и ffprobe.exe в папку bin или установите через winget.")
    return False


def install_everything(root: Path, reporter: Reporter, force: bool = False) -> Path:
    """Python dependencies first (fatal on error), then FFmpeg (non-fatal)."""
    interpreter = provision(root, reporter, force=force)
    if not ffmpeg_available(root):
        ensure_ffmpeg(root, reporter)
    return interpreter


def ensure_dependencies(root: Path, force: bool = False) -> Path | None:
    """Return the venv python, showing the progress window only when something has to be installed."""
    requirements = root / REQUIREMENTS
    if not requirements.is_file():
        show_message(APP_NAME, f"Не найден файл {REQUIREMENTS} в папке программы:\n{root}")
        return None
    needs_deps = force or not environment_ready(root, requirements_hash(requirements))
    if not needs_deps and ffmpeg_available(root):
        return venv_python(root)
    subtitle = "Проверка и обновление зависимостей" if force else "Первый запуск: подготовка окружения"
    try:
        window = ProgressWindow(root, subtitle)
    except Exception:  # noqa: BLE001 - no display: install without a window and report on failure
        log_launcher(root, "tkinter window unavailable, installing without it")
        try:
            return install_everything(root, Reporter(root), force=force)
        except InstallError as exc:
            show_message(APP_NAME, f"{exc}\n\nЖурнал: {logs_dir(root) / INSTALL_LOG}")
            return None
    ok = window.run(lambda reporter: install_everything(root, reporter, force=force))
    return window.value if ok and isinstance(window.value, Path) else None  # type: ignore[return-value]


def _tray_icon_image():
    return draw_logo(64)


def _finish_tray(icon) -> None:
    """Remove the tray icon, give Windows a moment to repaint it, then end this process (the exe and its child)."""
    try:
        icon.stop()
    except Exception:  # noqa: BLE001 - the icon may already be gone
        pass
    time.sleep(0.5)
    os._exit(0)


def request_quit(controller: StudioController, icon, ask: Callable[[str], bool] | None = None) -> None:
    """Tray «Выход»: ask the studio to shut down cleanly, then stop the leftovers and exit."""
    if ask is None:
        ask = lambda busy: show_message(  # noqa: E731 - one-line default
            APP_NAME,
            f"Сейчас выполняется задача: {busy}.\n\nОстановить все процессы и закрыть FlowBatch Studio?",
            yes_no=True,
        )
    port = controller.port
    if controller.alive() and port is not None:
        answer = post_shutdown(port, confirm=False)
        if answer and answer.get("needs_confirmation"):
            if not ask(", ".join(answer.get("busy") or [])):
                return  # the user keeps working
            post_shutdown(port, confirm=True)
        # The studio stops FFmpeg, Chatterbox and Telegram itself; give it time before the hard stop.
        wait_for_exit(controller.process, SHUTDOWN_GRACE_SEC)
    controller.stop()
    _finish_tray(icon)


def run_tray(controller: StudioController, root: Path) -> bool:
    """Show the tray icon and block until «Выход». Returns False when pystray is unavailable."""
    try:
        import pystray
    except Exception:  # noqa: BLE001 - the studio keeps running without a tray icon
        log_launcher(root, "pystray unavailable, running without a tray icon")
        return False

    def open_studio(icon=None, item=None) -> None:
        if controller.port is not None:
            open_in_browser(studio_url(controller.port))

    def update_dependencies(icon=None, item=None) -> None:
        threading.Thread(target=_update_and_restart, args=(controller, root), daemon=True).start()

    def open_folder(icon=None, item=None) -> None:
        open_path(projects_folder())

    def exit_app(icon, item=None) -> None:
        threading.Thread(target=request_quit, args=(controller, icon), name="flowbatch-quit", daemon=True).start()

    menu = pystray.Menu(
        pystray.MenuItem("Открыть FlowBatch Studio", open_studio, default=True),
        pystray.MenuItem("Проверить и обновить зависимости", update_dependencies),
        pystray.MenuItem("Открыть папку с проектами", open_folder),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", exit_app),
    )
    icon = pystray.Icon("FlowBatchStudio", _tray_icon_image(), APP_NAME, menu)
    # 1.16.2: when the studio shuts itself down (button «Выйти»), the tray icon goes away and this exe exits.
    controller.on_exit = lambda code: _finish_tray(icon)
    icon.run()
    return True


def _self_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).resolve())]


def _update_and_restart(controller: StudioController, root: Path) -> None:
    controller.stop()
    try:
        subprocess.run([*_self_command(), "--install-only"], stdin=subprocess.DEVNULL, **_hidden_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        log_launcher(root, f"update process failed: {exc}")
    if controller.start() is None:
        show_message(APP_NAME, f"Сервер не запустился после обновления.\nЖурнал: {logs_dir(root) / SERVER_LOG}",
                     yes_no=False)


# ---------------------------------------------------------------- entry point

def _server_failed(root: Path) -> None:
    text = (
        f"Сервер FlowBatch Studio не ответил за {int(STARTUP_TIMEOUT_SEC)} с.\n\n"
        f"Открыть журнал запуска {SERVER_LOG}?"
    )
    if show_message(APP_NAME, text, yes_no=True):
        open_path(logs_dir(root) / SERVER_LOG)


def _show_first_run_notes(root: Path) -> None:
    if not ffmpeg_available(root):
        show_message(
            APP_NAME,
            "FFmpeg не удалось скачать автоматически. Программа откроется, но монтаж заработает только после того, "
            f"как в папку {root / 'bin'} появятся ffmpeg.exe и ffprobe.exe.\n\nПодробности: logs\\install.log.",
        )
    if (root / "chrome_extension").is_dir():
        extension = root / "chrome_extension"
        log_launcher(root, f"Chrome extension folder: {extension}")
        show_message(
            APP_NAME,
            f"FlowBatch Studio установлена в папку:\n{root}\n\n"
            "Если расширение Chrome ещё не подключено: откройте chrome://extensions, включите «Режим разработчика», "
            "нажмите «Загрузить распакованное» и выберите папку:\n" + str(extension),
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="FlowBatchStudio", add_help=True,
                                     description="Запуск и установка FlowBatch Studio без консоли.")
    parser.add_argument("--install-only", action="store_true",
                        help="только проверить и обновить зависимости (окно прогресса) и выйти")
    parser.add_argument("--first-run", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--uninstall", action="store_true", help="удалить программу (пункт «Программы и компоненты»)")
    parser.add_argument("--install-job", action="store_true", help=argparse.SUPPRESS)  # elevated file copy
    parser.add_argument("--remove-dir-job", action="store_true", help=argparse.SUPPRESS)  # elevated folder removal
    parser.add_argument("--target", help=argparse.SUPPRESS)
    parser.add_argument("--source", help=argparse.SUPPRESS)
    parser.add_argument("--grant-users", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--silent-install", action="store_true", help=argparse.SUPPRESS)  # in-app update helper
    parser.add_argument("--relaunch", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(list(argv) if argv is not None else None)
    trace(f"start argv={list(argv) if argv is not None else sys.argv[1:]} frozen={is_frozen()}")

    if args.install_job:
        if not args.target or not args.source:
            return 1
        return run_install_job(Path(args.target), Path(args.source), args.grant_users)
    if args.silent_install:
        if not args.target or not is_frozen():
            return 1
        return run_silent_install(Path(args.target), Path(sys.executable).resolve(), args.relaunch)
    if args.remove_dir_job:
        return 0 if args.target and remove_install_dir(Path(args.target)) else 1
    if args.uninstall:
        if not is_frozen():
            show_message(APP_NAME, "Удаление доступно только для установленной программы.")
            return 1
        return run_uninstall(Path(sys.executable).resolve())

    if not args.install_only:
        port = find_running_studio()
        trace(f"probe done, running studio port={port}")
        if port is not None:
            open_in_browser(studio_url(port))
            return 0

    exe = Path(sys.executable).resolve() if is_frozen() else None
    plan = plan_start(frozen=is_frozen(), exe=exe, bundle=bundle_dir(),
                      source_root=Path(__file__).resolve().parent.parent)
    trace(f"plan mode={plan.mode} root={plan.root} exe={exe}")
    if plan.mode == "missing":
        show_message(APP_NAME, "Не найдены файлы программы рядом с FlowBatchStudio.exe.\n\n"
                               "Запустите FlowBatchStudio.exe из скачанной папки, и программа предложит установку.")
        return 1
    if plan.mode == "wizard":
        trace("opening setup wizard")
        return run_setup_wizard(exe)  # type: ignore[arg-type] - frozen by construction here
    root = plan.root
    assert root is not None
    logs_dir(root).mkdir(parents=True, exist_ok=True)

    if args.install_only:
        return 0 if ensure_dependencies(root, force=True) is not None else 1

    if not acquire_single_instance():
        # Another launcher is installing or starting the studio: wait for it, then open the page.
        port = wait_for_studio(PORT_CANDIDATES, timeout=180)
        if port is not None:
            open_in_browser(studio_url(port))
            return 0
        return 1

    try:
        if ensure_dependencies(root) is None:
            return 1
        if args.first_run:
            _show_first_run_notes(root)
        controller = StudioController(root)
        port = controller.start()
        if port is None:
            controller.stop()
            _server_failed(root)
            return 1
        open_in_browser(studio_url(port))
        if not run_tray(controller, root):
            while controller.alive():
                time.sleep(1)
        controller.stop()
        return 0
    except Exception:  # noqa: BLE001 - last resort: keep the reason in the log and tell the user
        log_launcher(root, "launcher crashed:\n" + traceback.format_exc())
        show_message(APP_NAME, f"Непредвиденная ошибка при запуске.\nЖурнал: {logs_dir(root) / LAUNCHER_LOG}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
