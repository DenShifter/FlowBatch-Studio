"""Offline voice-over on this computer: an alternative to the Google AI Studio queue (Chatterbox).

The result is the same per-scene WAV files the AI Studio queue writes
(audio_ai_studio/NNN.wav for English, audio_ai_studio/<lang>/NNN.wav for the rest),
so the renderer, subtitles and word alignment work unchanged. Scenes that already
have audio are never overwritten; delete a scene's audio first to regenerate it.

Nothing here talks to Google. Voice models are downloaded once from Hugging Face
(rhasspy/piper-voices) into the workspace; after that synthesis runs on this computer.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import queue
import shutil
import ssl
import subprocess
import sys
import threading
import traceback
import time
import time
import urllib.request
from collections import deque
from pathlib import Path
from typing import Callable, Iterable

from . import process_registry
from .voice import clean_narration_for_tts

PIPER_PACKAGE = "piper-tts"
REQUIREMENTS_FILE = "requirements-local-tts.txt"
VOICES_CATALOG_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/voices.json"
VOICE_FILES_BASE_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
CATALOG_NAME = "voices.json"
PROJECT_ROOT = Path(__file__).resolve().parents[1]

QUALITY_RANK = {"high": 3, "medium": 2, "low": 1, "x_low": 0}

# A known good voice per language. Other languages get the best single-speaker voice of their family.
PREFERRED_VOICES = {
    "en": "en_US-lessac-high",
    "ru": "ru_RU-irina-medium",
    "uk": "uk_UA-tetiana-high",
    "de": "de_DE-thorsten-high",
}


class LocalVoiceError(RuntimeError):
    """Raised with a Russian, user-facing message."""


def piper_installed() -> bool:
    importlib.invalidate_caches()
    return importlib.util.find_spec("piper") is not None


def read_catalog(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LocalVoiceError("Список голосов повреждён. Нажмите «Загрузить список голосов» ещё раз.") from exc
    if not isinstance(data, dict) or not data:
        raise LocalVoiceError("Список голосов пуст. Нажмите «Загрузить список голосов» ещё раз.")
    return data


def _family(code: str) -> str:
    return str(code or "").split("_")[0].split("-")[0].casefold()


def voice_choices(catalog: dict, code: str) -> list[dict]:
    """Single-speaker voices for one language, best quality first."""
    family = _family(code)
    rows = []
    for key, meta in catalog.items():
        if not isinstance(meta, dict):
            continue
        language = meta.get("language") or {}
        if _family(language.get("family") or language.get("code")) != family:
            continue
        if int(meta.get("num_speakers") or 1) != 1:
            continue
        quality = str(meta.get("quality") or "")
        rows.append({
            "key": key,
            "name": str(meta.get("name") or key.split("-", 1)[-1]),
            "quality": quality,
            "label": f"{str(meta.get('name') or key.split('-', 1)[-1]).replace('_', ' ').title()} · {quality}",
        })
    rows.sort(key=lambda row: (-QUALITY_RANK.get(row["quality"], -1), row["key"]))
    return rows


def default_voice_key(catalog: dict, code: str) -> str | None:
    preferred = PREFERRED_VOICES.get(code)
    if preferred and preferred in catalog:
        return preferred
    rows = voice_choices(catalog, code)
    return rows[0]["key"] if rows else None


def _voice_files(meta: dict) -> tuple[str, str]:
    """Relative paths of the model (.onnx) and its config (.onnx.json) inside the catalog."""
    model = config = ""
    for rel in (meta.get("files") or {}):
        if rel.endswith(".onnx.json"):
            config = rel
        elif rel.endswith(".onnx"):
            model = rel
    if not model or not config:
        raise LocalVoiceError("В каталоге голосов нет файлов модели.")
    return model, config


def _is_certificate_error(exc: BaseException) -> bool:
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, ssl.SSLError) or "certificate" in str(exc).casefold()


def _copy_response(response, temporary: Path, expected_size: int, name: str, progress) -> None:
    with temporary.open("wb") as out:
        copied = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
            copied += len(chunk)
            if progress and expected_size:
                progress(f"Скачиваю голос {name}: {copied * 100 // expected_size}%")


def _curl_executable() -> str | None:
    """curl.exe ships with Windows 10/11 and checks certificates against the Windows certificate store."""
    found = shutil.which("curl.exe") or shutil.which("curl")
    if found:
        return found
    system_root = os.environ.get("SystemRoot")
    if system_root:
        candidate = Path(system_root) / "System32" / "curl.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _download_fallbacks(url: str, temporary: Path, expected_size: int, name: str, progress, first_error: Exception) -> None:
    """Used only after a certificate error: the Python trust store on this computer is out of date.

    1. certifi's bundle (newer roots than an old Python install);
    2. Windows' own curl.exe (uses the Windows certificate store).
    """
    try:
        import certifi

        context = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(url, timeout=60, context=context) as response:
            _copy_response(response, temporary, expected_size, name, progress)
        return
    except Exception as exc:  # noqa: BLE001 - try the next way
        if not _is_certificate_error(exc) and not isinstance(exc, ImportError):
            raise
    curl = _curl_executable()
    if curl:
        if progress:
            progress(f"Скачиваю {name} через системную загрузку Windows…")
        result = subprocess.run(
            [curl, "-fL", "--retry", "2", "--connect-timeout", "30", "-o", str(temporary), url],
            capture_output=True,
            text=True,
            timeout=3600,
        )
        if result.returncode == 0 and temporary.is_file():
            return
        tail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or [""]
        raise LocalVoiceError(f"Не удалось скачать {name}: {tail[0]}")
    raise LocalVoiceError(
        f"Не удалось скачать {name}: сертификат сайта не принят этой версией Python ({first_error}). "
        "Обновите Windows и повторите; если не помогает, переустановите программу через FlowBatchStudio.exe (в трее «Проверить и обновить зависимости»)."
    )


def _download(url: str, target: Path, expected_size: int = 0, progress: Callable[[str], None] | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".part")
    try:
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                _copy_response(response, temporary, expected_size, target.name, progress)
        except Exception as exc:
            if not _is_certificate_error(exc):
                raise
            _download_fallbacks(url, temporary, expected_size, target.name, progress, exc)
        if expected_size and temporary.stat().st_size != expected_size:
            raise LocalVoiceError(f"Файл {target.name} скачан не полностью. Попробуйте ещё раз.")
        os.replace(temporary, target)
    except LocalVoiceError:
        temporary.unlink(missing_ok=True)
        raise
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        raise LocalVoiceError(f"Не удалось скачать {target.name}: {exc}") from exc


def download_catalog(path: Path) -> None:
    _download(VOICES_CATALOG_URL, Path(path))


def ensure_voice_model(catalog: dict, key: str, models_dir: Path, progress: Callable[[str], None] | None = None) -> tuple[Path, Path]:
    meta = catalog.get(key)
    if not isinstance(meta, dict):
        raise LocalVoiceError(f"Голос {key} не найден в каталоге.")
    model_rel, config_rel = _voice_files(meta)
    result = []
    for rel in (model_rel, config_rel):
        size = int((meta.get("files") or {}).get(rel, {}).get("size_bytes") or 0)
        target = Path(models_dir) / Path(rel).name
        if not (target.is_file() and (not size or target.stat().st_size == size)):
            _download(VOICE_FILES_BASE_URL + rel, target, size, progress)
        result.append(target)
    return result[0], result[1]


class PiperWorker:
    """Piper runs in a child process (flowbatch/local_tts_worker.py).

    The native espeak-ng code can end the process it runs in. In a child that ends only the voice:
    the parent gets a clear message and FlowBatch Studio, the browser page and AI Studio keep working.
    """

    def __init__(
        self,
        model: Path,
        config: Path | None,
        command: list[str] | None = None,
        load_timeout: float = 240,
        engine: str = "piper",
        speaker: str = "",
    ) -> None:
        if command is None and engine == "piper" and not piper_installed():
            raise LocalVoiceError("Пакет piper-tts не установлен. Нажмите «Установить локальный голос».")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        options = {}
        if sys.platform == "win32":
            options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env["PYTHONUTF8"] = "1"  # the child reads and writes UTF-8 whatever the Windows console code page is
        self._proc = subprocess.Popen(
            command or [sys.executable, "-u", "-m", "flowbatch.local_tts_worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=str(PROJECT_ROOT), env=env, **options,
        )
        process_registry.register(self._proc)  # 1.16.2: ended by a shutdown even if close() is never reached
        self._stderr_tail: deque[str] = deque(maxlen=30)
        self._stderr_thread = threading.Thread(target=self._drain_stderr, name="local-voice-stderr", daemon=True)
        self._stderr_thread.start()
        self._lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read_stdout, name="local-voice-stdout", daemon=True).start()
        self._call(
            {"op": "load", "engine": engine, "speaker": speaker, "model": str(model), "config": str(config or "")},
            timeout=load_timeout,
        )

    def _drain_stderr(self) -> None:
        for line in self._proc.stderr:
            self._stderr_tail.append(line.rstrip())

    def _read_stdout(self) -> None:
        for line in self._proc.stdout:
            self._lines.put(line)
        self._lines.put(None)  # end of output: the child has finished

    def _crashed(self) -> LocalVoiceError:
        try:
            self._proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        self._stderr_thread.join(timeout=1)
        tail = [line for line in self._stderr_tail if line.strip()]
        text = " ".join(tail[-6:])
        if "phontab" in text or "espeak" in text.casefold():
            return LocalVoiceError(
                "Локальный голос не запустился: установленный piper-tts не может прочитать данные espeak-ng "
                "(файл phontab). AI Studio при этом не затронут. Попробуйте переустановить: "
                "«.venv\\Scripts\\python.exe -m pip install --force-reinstall piper-tts», либо озвучьте через AI Studio."
            )
        last = tail[-1] if tail else ""
        code = self._proc.returncode
        return LocalVoiceError(
            "Локальный голос аварийно остановился" + (f" (код {code})" if code is not None else "") + "."
            + (f" {last}" if last else "") + " AI Studio при этом не затронут."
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
            raise LocalVoiceError("Локальный голос не ответил вовремя. Попробуйте ещё раз.")
        if line is None:
            raise self._crashed()
        try:
            reply = json.loads(line)
        except ValueError:
            raise LocalVoiceError("Локальный голос вернул неожиданный ответ.")
        if not reply.get("ok"):
            raise LocalVoiceError(str(reply.get("error") or "Локальный голос не смог озвучить сцену."))
        return reply

    def synthesize(self, text: str, target: Path) -> float:
        """Write one scene to target (atomically in the child). Returns the length in seconds."""
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        reply = self._call({"op": "synth", "text": text, "path": str(target)}, timeout=300)
        return float(reply.get("seconds") or 0.0)

    def close(self) -> None:
        proc = self._proc
        process_registry.unregister(proc)
        if proc.poll() is None:
            try:
                proc.stdin.write(json.dumps({"op": "quit"}) + "\n")
                proc.stdin.flush()
                proc.wait(timeout=5)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                proc.kill()


def load_voice(model: Path, config: Path) -> PiperWorker:
    return PiperWorker(Path(model), Path(config))


def local_voice_timer_status(state: str) -> str:
    """Maps the local job state to the statuses of the generation timer (same card as AI Studio)."""
    return {
        "preparing": "running",
        "running": "running",
        "stopping": "running",
        "done": "done",
        "stopped": "stopped",
        "error": "done_with_errors",
    }.get(str(state or ""), "idle")


class LocalVoiceJob:
    """Runs one language in a background thread and reports progress for the page."""

    def __init__(self, on_error=None) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._on_error = on_error  # on_error(source, message, details): the error journal (1.15.52)
        self._state = {"state": "idle", "language": "", "voice": "", "total": 0, "done": 0, "current": None, "message": "", "error": ""}

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state)

    def running(self) -> bool:
        with self._lock:
            return self._state["state"] in {"preparing", "running", "stopping"}

    def _set(self, **values) -> None:
        with self._lock:
            self._state.update(values)

    def report(self, message: str) -> None:
        self._set(message=message)

    def start(
        self,
        *,
        language: str,
        voice_key: str,
        build_items: Callable[[], tuple[list[tuple[int, str, Path]], str]],
        load: Callable[[str], object],
    ) -> None:
        """build_items() -> ([(scene_number, text, target_path)], note) runs inside the thread."""
        self.start_tracks([(language, voice_key, build_items, load)])

    def start_tracks(self, tracks: list, close: Callable[[], None] | None = None) -> None:
        """Several languages in one run, one after another.

        tracks = [(language, voice_key, build_items, load)]. close() runs once at the end, after every
        language: this is how one loaded model serves all of them.
        """
        if not tracks:
            raise LocalVoiceError("Не выбран ни один язык.")
        with self._lock:
            if self._state["state"] in {"preparing", "running", "stopping"}:
                raise LocalVoiceError("Локальная озвучка уже идёт.")
            self._stop.clear()
            # run_id tells the activity timer that this is a new run (it starts from zero).
            self._state = {
                "state": "preparing",
                "run_id": str(time.monotonic_ns()),
                "language": tracks[0][0],
                "voice": tracks[0][1],
                "languages": [item[0] for item in tracks],
                "track_index": 0,
                "track_count": len(tracks),
                "total": 0,
                "done": 0,
                "current": None,
                "message": "Готовлю сцены…",
                "error": "",
            }
        self._thread = threading.Thread(
            target=self._run_tracks,
            args=(list(tracks), close),
            name="local-voice",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            if self._state["state"] in {"preparing", "running"}:
                self._state["state"] = "stopping"
                self._state["message"] = "Останавливаю после текущей сцены…"

    def _run_tracks(self, tracks: list, close: Callable[[], None] | None) -> None:
        note = ""
        produced = False
        try:
            for index, (language, voice_key, build_items, load) in enumerate(tracks, 1):
                if self._stop.is_set():
                    self._set(state="stopped", message="Остановлено.", current=None)
                    return
                self._set(
                    language=language,
                    voice=voice_key,
                    track_index=index,
                    total=0,
                    done=0,
                    current=None,
                    message=f"Язык {index} из {len(tracks)}: готовлю сцены…",
                )
                items, note = build_items()
                self._set(total=len(items), message=note or "")
                if not items:
                    continue
                produced = True
                self._set(state="running", message="Загружаю голос…")
                voice = load(voice_key)
                self._set(message=getattr(voice, "running_note", "") or "Озвучиваю сцены…")
                try:
                    for position, (number, text, target) in enumerate(items, 1):
                        if self._stop.is_set():
                            self._set(
                                state="stopped",
                                message=f"Остановлено. Готово сцен: {position - 1} из {len(items)}.",
                                current=None,
                            )
                            return
                        self._set(current=number)
                        voice.synthesize(text, target)
                        self._set(done=position, current=None, message=f"Готово {position} из {len(items)}")
                finally:
                    voice_close = getattr(voice, "close", None)
                    if voice_close:
                        voice_close()
            self._set(state="done", message="Готово." if produced else (note or "Все сцены уже озвучены."))
        except LocalVoiceError as exc:
            self._set(state="error", error=str(exc), message=str(exc), current=None)
        except Exception as exc:  # keep the server alive; the page shows the message
            message = f"Ошибка локальной озвучки: {exc}"
            self._set(state="error", error=message, message=message, current=None)
            if self._on_error:
                # 1.15.52: the full traceback of the model process goes to the error journal, not only the summary
                details = getattr(exc, "detail", "") or traceback.format_exc()
                try:
                    self._on_error("Chatterbox", message, details)
                except Exception:  # noqa: BLE001 - the journal must never break the work it records
                    pass
        finally:
            if close:
                try:
                    close()
                except Exception:
                    pass



def scene_items(
    scenes: Iterable,
    existing_numbers: set[int],
    target_root: Path,
    text_for: Callable[[object], str],
) -> list[tuple[int, str, Path]]:
    """Scenes that still need audio: (number, text, target). Zero-length and empty scenes are skipped."""
    items = []
    for scene in scenes:
        number = int(scene.number)
        if number in existing_numbers:
            continue
        duration = getattr(scene, "resolved_duration", None)
        if duration is not None and duration <= 0:
            continue
        text = clean_narration_for_tts(str(text_for(scene) or ""))
        if not text:
            continue
        items.append((number, text, Path(target_root) / f"{number:03d}.wav"))
    return items
