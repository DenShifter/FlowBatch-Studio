"""Local voice-over with Chatterbox Multilingual (replaces Silero).

Everything lives in the program folder, so the user never chooses an install location:

    <program>/tts_local/chatterbox/venv/          its own Python with PyTorch (CUDA) and chatterbox-tts
    <program>/tts_local/chatterbox/profiles/      voice profiles (see chatterbox_profiles.py)
    <program>/tts_local/chatterbox/installed.json
    <program>/tts_local/huggingface/              the model downloads (HF_HOME for the model process)

The model runs in a child process (flowbatch/chatterbox_worker.py) started with that venv.
A crash of the model ends only the child; FlowBatch, the browser page and AI Studio keep working.
"""

from __future__ import annotations

import atexit
import gc
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKER_SCRIPT = PROJECT_ROOT / "flowbatch" / "chatterbox_worker.py"
# The whole local voice-over lives in the program folder. FLOWBATCH_TTS_DIR moves it elsewhere;
# the tests use it so that they never write into the program folder.
ENGINE_ROOT = Path(os.environ.get("FLOWBATCH_TTS_DIR") or (PROJECT_ROOT / "tts_local"))
ENGINE_DIR = ENGINE_ROOT / "chatterbox"
MODEL_CACHE = ENGINE_ROOT / "huggingface"
DEVICE_LABELS = {"cuda": "видеокарта NVIDIA", "cpu": "процессор, это медленно", "fake": "тестовый режим"}

# Pinned versions. chatterbox-tts 0.1.7 needs torch 2.6.0; the CUDA build comes from the PyTorch index.
ENGINE_VERSION = "0.1.7"
TORCH_PACKAGES = ["torch==2.6.0", "torchaudio==2.6.0"]
TORCH_INDEX = "https://download.pytorch.org/whl/cu124"
# 1.15.52: the set that imports and synthesizes (checked on Python 3.12 and 3.13, torch 2.6.0 + CPU build).
# chatterbox-tts 0.1.7 requires transformers 5.2.0; the pin is repeated here so a later install cannot move it.
ENGINE_PACKAGES = [f"chatterbox-tts=={ENGINE_VERSION}", "transformers==5.2.0"]
STRESS_PACKAGES = ["ruaccent==1.6.0", "onnxruntime", "razdel", "num2words"]
# 1.15.53: the audio stack. soundfile needs cffi, and cffi's native module _cffi_backend must match this Python.
# Reinstalled with --force-reinstall --no-cache-dir on every install, so a damaged copy is replaced.
AUDIO_PACKAGES = ["cffi", "soundfile"]
MARKER_NAME = "installed.json"


class ChatterboxError(RuntimeError):
    """Raised with a user-facing (Russian) message. ``detail`` is the full traceback from the model process (1.15.52)."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


def engine_dir(workspace: Path | None = None) -> Path:
    """The workspace argument is kept for the callers: the engine always lives in ENGINE_DIR."""
    return ENGINE_DIR


def venv_python(workspace: Path) -> Path:
    venv = engine_dir(workspace) / "venv"
    return venv / "Scripts" / "python.exe" if os.name == "nt" else venv / "bin" / "python"


def _this_python() -> str:
    return f"{sys.version_info[0]}.{sys.version_info[1]}"


def _marker_python_matches(marker: Path) -> bool:
    """1.15.53: a venv is bound to the Python that created it. A marker without the field (1.15.52 and older) is kept."""
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    recorded = data.get("python")
    return recorded is None or recorded == _this_python()


def installed(workspace: Path) -> bool:
    marker = engine_dir(workspace) / MARKER_NAME
    return venv_python(workspace).is_file() and marker.is_file() and _marker_python_matches(marker)


def migrate_from_workspace(workspace: Path, old_hub: Path | None = None) -> list[str]:
    """Move what 1.15.44 and older put elsewhere into the program folder. Runs once: an existing target is kept.

    Returns the names of the moved things. Two moves: the engine from <data folder>/tts_local/chatterbox,
    and the Chatterbox model folders from the user's Hugging Face cache.
    """
    moved: list[str] = []
    old_engine = Path(workspace) / "tts_local" / "chatterbox"
    if old_engine.is_dir() and not ENGINE_DIR.exists():
        ENGINE_ROOT.mkdir(parents=True, exist_ok=True)
        shutil.move(str(old_engine), str(ENGINE_DIR))
        moved.append("chatterbox")
    old_hub = old_hub if old_hub is not None else Path.home() / ".cache" / "huggingface" / "hub"
    if old_hub.is_dir():
        target_hub = MODEL_CACHE / "hub"
        for folder in old_hub.glob("models--*chatterbox*"):
            target = target_hub / folder.name
            if not target.exists():
                target_hub.mkdir(parents=True, exist_ok=True)
                shutil.move(str(folder), str(target))
                moved.append(folder.name)
    return moved


_TORCH_LIB_DIR = re.compile(r"[\\/]torch[\\/]lib[\\/]?$", re.IGNORECASE)


def _clean_search_path(value: str) -> str:
    """PATH without torch\\lib folders of other installations; the venv's own torch adds its folder itself.

    On Windows a DLL from another torch build found first breaks the import (the wrapped
    "Could not import module 'LlamaModel'" error). Entries inside the engine folder are kept.
    """
    engine = str(ENGINE_DIR).lower()
    kept = []
    for entry in value.split(os.pathsep):
        if not entry:
            continue
        if _TORCH_LIB_DIR.search(entry) and not entry.lower().startswith(engine):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def worker_env(extra: dict | None = None) -> dict:
    """Environment of the model process (1.15.52).

    Only the engine's own venv may supply packages: PYTHONPATH and PYTHONHOME of the parent are dropped
    (a stale transformers or torch placed there would shadow the venv), user site-packages are off, and
    torch folders of other installs leave PATH. Model downloads go into the program folder.
    """
    env = dict(os.environ)
    for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
        env.pop(name, None)
    env["PYTHONNOUSERSITE"] = "1"
    env["PATH"] = _clean_search_path(env.get("PATH", ""))
    env["PYTHONUTF8"] = "1"
    env["HF_HOME"] = str(MODEL_CACHE)
    env.update(extra or {})
    return env


def worker_command(python: Path) -> list[str]:
    """Start the worker with the venv's Python, without the script folder or the user site on sys.path.

    Without -P the script's own folder (flowbatch/) comes first on sys.path, so a module there with a
    common name would shadow a library. -P needs Python 3.11+, which the program already requires.
    """
    flags = ["-u", "-P", "-s"] if sys.version_info >= (3, 11) else ["-u", "-s"]
    return [str(python), *flags, str(WORKER_SCRIPT)]


def _first_reply(stdout: str) -> dict | None:
    for line in (stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def verify_engine(python: Path, timeout: float = 900) -> dict:
    """Import the model stack in the engine venv without loading the model. Returns the package versions.

    Raises ChatterboxError with the real cause and the full traceback when something does not import.
    """
    payload = json.dumps({"op": "check"}) + "\n" + json.dumps({"op": "quit"}) + "\n"
    try:
        result = subprocess.run(
            worker_command(python), input=payload, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, cwd=str(PROJECT_ROOT), env=worker_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        raise ChatterboxError("Проверка Chatterbox заняла слишком много времени.") from exc
    reply = _first_reply(result.stdout)
    if reply is None:
        raise ChatterboxError(
            "Проверка Chatterbox не ответила: " + _tail(result.stderr or result.stdout),
            detail=result.stderr or "",
        )
    if not reply.get("ok"):
        raise ChatterboxError(str(reply.get("error") or "Chatterbox не импортируется."), str(reply.get("detail") or ""))
    return dict(reply.get("versions") or {})


def _tail(text: str, lines: int = 3) -> str:
    rows = [row for row in (text or "").splitlines() if row.strip()]
    return " | ".join(rows[-lines:])


class ChatterboxInstall:
    """Installs the engine in the background; the page reads the state from the snapshot.

    ``on_error(source, message, details)`` receives the full text of a failure (the error journal).
    """

    def __init__(self, on_error=None) -> None:
        self._lock = threading.Lock()
        self._state = {"state": "idle", "message": ""}
        self._on_error = on_error

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state)

    def _set(self, **values) -> None:
        with self._lock:
            self._state.update(values)

    def start(self, workspace: Path) -> None:
        with self._lock:
            if self._state["state"] == "running":
                return
            self._state = {"state": "running", "message": "Готовлю установку…"}
        threading.Thread(target=self._run, args=(Path(workspace),), name="chatterbox-install", daemon=True).start()

    def _pip(self, python: Path, *args: str) -> None:
        result = subprocess.run(
            [str(python), "-m", "pip", "install", "--disable-pip-version-check", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3600,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        if result.returncode != 0:
            raise ChatterboxError("Не удалось установить пакеты: " + _tail(result.stderr or result.stdout))

    def _run(self, workspace: Path) -> None:
        try:
            engine = engine_dir(workspace)
            engine.mkdir(parents=True, exist_ok=True)
            marker = engine / MARKER_NAME
            if marker.is_file() and not _marker_python_matches(marker):
                # 1.15.53: the venv was made by another Python version: its native modules do not match. Rebuild it.
                self._set(message="Пересоздаю окружение Chatterbox под текущую версию Python…")
                shutil.rmtree(engine / "venv", ignore_errors=True)
            python = venv_python(workspace)
            if not python.is_file():
                self._set(message="Создаю отдельное окружение для Chatterbox…")
                result = subprocess.run(
                    [sys.executable, "-m", "venv", str(engine / "venv")],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
                )
                if result.returncode != 0 or not python.is_file():
                    raise ChatterboxError("Не удалось создать окружение: " + _tail(result.stderr or result.stdout))
            (engine / MARKER_NAME).unlink(missing_ok=True)  # 1.15.52: a failed reinstall must not look installed
            self._set(message="Ставлю PyTorch с поддержкой видеокарты. Это несколько гигабайт, займёт несколько минут…")
            self._pip(python, "--index-url", TORCH_INDEX, *TORCH_PACKAGES)
            self._set(message="Ставлю Chatterbox и расстановку ударений…")
            self._pip(python, *ENGINE_PACKAGES, *STRESS_PACKAGES)
            self._set(message="Переустанавливаю аудио-зависимости (cffi, soundfile)…")
            self._pip(python, "--force-reinstall", "--no-cache-dir", *AUDIO_PACKAGES)
            self._set(message="Проверяю, что Chatterbox импортируется…")
            versions = verify_engine(python)  # 1.15.52: a broken import is an install error, not a surprise later
            (engine / MARKER_NAME).write_text(
                json.dumps(
                    {"chatterbox_tts": ENGINE_VERSION, "python": _this_python(), "installed": time.time(), "versions": versions},
                    ensure_ascii=False, indent=2,
                ),
                encoding="utf-8",
            )
            self._set(state="done", message="Chatterbox установлен. Модель скачается при первой озвучке (несколько ГБ).")
        except ChatterboxError as exc:
            self._fail(str(exc), exc.detail)
        except Exception as exc:  # keep the server alive; the page shows the message
            self._fail(f"Ошибка установки Chatterbox: {exc}", traceback.format_exc())

    def _fail(self, message: str, detail: str) -> None:
        self._set(state="error", message=message)
        if self._on_error:
            try:
                self._on_error("Chatterbox", message, detail)
            except Exception:  # noqa: BLE001 - the journal must never break the install report
                pass


_LIVE_WORKERS: set = set()


@atexit.register
def _close_live_workers() -> None:
    """Stop child processes when the server exits, so none keeps video memory after FlowBatch closes."""
    for worker in list(_LIVE_WORKERS):
        try:
            worker.close()
        except Exception:
            pass


def close_live_workers() -> int:
    """1.16.2: called by the shutdown endpoint. Returns how many Chatterbox workers were asked to close."""
    closed = 0
    for worker in list(_LIVE_WORKERS):
        try:
            worker.close()
            closed += 1
        except Exception:
            pass
    return closed


class ChatterboxWorker:
    """Talks to the Chatterbox child process: JSON lines on stdin and stdout."""

    def __init__(
        self,
        workspace: Path,
        *,
        command: list[str] | None = None,
        env_extra: dict | None = None,
        load_timeout: float = 1200,
    ) -> None:
        if command is None and not installed(workspace):
            raise ChatterboxError("Chatterbox ещё не установлен. Нажмите «Установить Chatterbox».")
        env = worker_env(env_extra)
        options = {}
        if sys.platform == "win32":
            options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            command or worker_command(venv_python(workspace)),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=str(PROJECT_ROOT), env=env, **options,
        )
        self._stderr_tail: deque[str] = deque(maxlen=30)
        threading.Thread(target=self._drain_stderr, name="chatterbox-stderr", daemon=True).start()
        self._lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read_stdout, name="chatterbox-stdout", daemon=True).start()
        _LIVE_WORKERS.add(self)
        try:
            reply = self._call({"op": "load"}, timeout=load_timeout)
        except BaseException:
            # A failed load (for example, not enough video memory) must not leave the child process holding the GPU.
            self.close()
            raise
        self.device = str(reply.get("device") or "cpu")
        free = reply.get("free_gb")
        self.free_gb = float(free) if isinstance(free, (int, float)) else None

    def _drain_stderr(self) -> None:
        for line in self._proc.stderr:
            self._stderr_tail.append(line.rstrip())

    def _read_stdout(self) -> None:
        for line in self._proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _crashed(self) -> ChatterboxError:
        try:
            self._proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        tail = [line for line in self._stderr_tail if line.strip()]
        code = self._proc.returncode
        # 1.15.52: -9 / 137 means the system killed the process, almost always out of memory while loading the model.
        memory_hint = " Похоже, системе не хватило оперативной памяти для модели." if code in (-9, 137) else ""
        return ChatterboxError(
            "Локальная озвучка аварийно остановилась" + (f" (код {code})" if code is not None else "") + "."
            + memory_hint + (f" {tail[-1]}" if tail else "") + " AI Studio при этом не затронут.",
            detail="\n".join(tail),
        )

    def _call(self, payload: dict, timeout: float) -> dict:
        try:
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except (OSError, ValueError):
            raise self._crashed()
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            self.close()
            raise ChatterboxError("Локальная озвучка не ответила вовремя. Попробуйте ещё раз.")
        if line is None:
            raise self._crashed()
        try:
            reply = json.loads(line)
        except ValueError:
            raise ChatterboxError("Локальная озвучка вернула неожиданный ответ.")
        if not reply.get("ok"):
            raise ChatterboxError(str(reply.get("error") or "Не удалось озвучить сцену."), str(reply.get("detail") or ""))
        return reply

    def synth(self, text: str, language: str, reference: Path, target: Path) -> float:
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        reply = self._call(
            {"op": "synth", "text": text, "language": language, "reference": str(reference), "path": str(target)},
            timeout=900,
        )
        return float(reply.get("seconds") or 0.0)

    def prepare_stress(self) -> None:
        # First run: ruaccent downloads its models here, so the first scene does not wait for them.
        self._call({"op": "prepare_stress"}, timeout=1800)

    def close(self) -> None:
        _LIVE_WORKERS.discard(self)
        proc = self._proc
        if proc.poll() is None:
            try:
                proc.stdin.write(json.dumps({"op": "quit"}) + "\n")
                proc.stdin.flush()
                proc.wait(timeout=5)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                proc.kill()


class ChatterboxVoice:
    """One voice (profile) for one language: what LocalVoiceJob calls synthesize() and close() on."""

    def __init__(
        self, worker: ChatterboxWorker, language: str, reference: Path, owned: bool = True, cancel_event=None
    ) -> None:
        self.worker = worker
        self.language = language
        self.reference = Path(reference)
        self.owned = owned  # a shared worker (several languages in one run) is closed by its session, not here
        self.cancel_event = cancel_event  # checked before every scene

    def synthesize(self, text: str, target: Path) -> float:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise ChatterboxError("Озвучка остановлена: следующая сцена не отправлена в модель.")
        return self.worker.synth(text, self.language, self.reference, Path(target))

    @property
    def running_note(self) -> str:
        device = getattr(self.worker, "device", "")
        label = DEVICE_LABELS.get(device, "")
        if not label:
            return "Озвучиваю сцены…"
        free = getattr(self.worker, "free_gb", None)
        if device == "cuda" and free is not None:
            label += f", свободно {free:.1f} ГБ видеопамяти"
            if free < 0.5:
                label += " — мало, возможна медленная работа"
        return f"Озвучиваю сцены ({label})"

    def close(self) -> None:
        if self.owned:
            self.worker.close()


class ChatterboxSession:
    """One Chatterbox child process for every language of one run: the model loads once."""

    def __init__(self, workspace: Path, progress=None) -> None:
        self.workspace = workspace
        self.progress = progress
        self.worker: ChatterboxWorker | None = None
        self._stress_ready = False
        self.cancel_event = None  # set by the caller; checked before every scene

    def voice(self, language: str, reference: Path) -> ChatterboxVoice:
        if self.worker is None:
            if self.progress:
                self.progress("Загружаю модель Chatterbox (при первом запуске скачивается несколько ГБ)…")
            self.worker = ChatterboxWorker(self.workspace)
        if language == "ru" and not self._stress_ready:
            if self.progress:
                self.progress("Загружаю расстановку ударений для русского (при первом запуске скачивается около минуты)…")
            self.worker.prepare_stress()
            self._stress_ready = True
        return ChatterboxVoice(self.worker, language, reference, owned=False, cancel_event=self.cancel_event)

    def close(self) -> None:
        if self.worker is not None:
            self.worker.close()
            self.worker = None
            self._stress_ready = False

    def unload(self) -> None:
        """Release the model: stop the child process (it owns the VRAM and the open files), drop references,
        collect garbage, and clear the GPU cache if this process ever loaded torch."""
        self.close()
        self.worker = None
        self._stress_ready = False
        gc.collect()
        torch = sys.modules.get("torch")  # never import torch here: the parent process does not need it
        try:
            if torch is not None and torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001 - cache cleanup is best effort
            pass


def load_voice(workspace: Path, language: str, reference: Path, progress=None) -> ChatterboxVoice:
    if progress:
        progress("Загружаю модель Chatterbox (при первом запуске скачивается несколько ГБ)…")
    worker = ChatterboxWorker(workspace)
    try:
        if language == "ru":
            if progress:
                progress("Загружаю расстановку ударений для русского (при первом запуске скачивается около минуты)…")
            worker.prepare_stress()
    except Exception:
        worker.close()
        raise
    return ChatterboxVoice(worker, language, reference)
