from __future__ import annotations

import argparse
import base64
import secrets
import binascii
import hashlib
import io
import json
import math
import mimetypes
import os
import re
import shutil
import threading
import time
import tempfile
import uuid
import zipfile
from collections import deque
from dataclasses import replace
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import parse_qs, quote, urlparse

from .topmost_window import open_program_window
from .assets import (
    AUDIO_EXTENSIONS,
    IMAGE_EXTENSIONS,
    _number_from_name,
    find_audio_files,
    find_images,
    match_scene_audio,
    match_scene_audio_from_paths,
    match_scene_audio_language_from_paths,
    match_scene_images,
    match_scene_images_from_paths,
)
from .browser import default_profile_dir
from .claude_export import claude_export_status, export_claude_package
from .error_journal import ErrorJournal
from .ffmpeg import FFmpegError, VIDEO_ENCODERS, check_ffmpeg, find_ffmpeg, validate_video_encoder
from .prompt_parser import (
    decode_master_text,
    extract_character_design_bible_prompt,
    extract_docx_text,
    has_native_narration,
    has_native_russian_narration,
    load_master_prompt,
    native_narration_languages,
)
from .renderer import (
    DEFAULT_AUDIO_PAD_TAIL_SEC,
    DEFAULT_CROSSFADE_SEC,
    DEFAULT_FALLBACK_SCENE_SEC,
    DEFAULT_KEN_BURNS_ZOOM,
    RenderError,
    build_timeline_plan,
    render_project,
)
from .models import (
    BG_MUSIC_PRESET_LABELS, SHORTS_FPS, SHORTS_HEIGHT, SHORTS_WIDTH,
    validate_aspect_ratio, validate_bg_music_options, validate_framing_preset, validate_shorts_options,
)
from .shorts import load_cues, slice_shorts
from .music import MusicError, library_track, list_library_tracks, preview_wav
from .pipeline import AutoPipeline, STEP_LABELS
from .telegram_bot import TOKEN_PATTERN, TelegramApi, TelegramBot, TelegramError, format_duration
from .timers import ActivityTimer
from .languages import VOICE_LANGUAGES, audio_folder, is_translated, known_codes, language_name, normalize_languages
from .translations import (
    TranslationError, install_language_package, is_language_installed, offline_translator_available, translate_english,
)
from . import word_align, updater
from .updater import UpdateError
from . import chatterbox_engine, chatterbox_profiles, edge_tts_engine, local_tts
from .local_tts import LocalVoiceError, LocalVoiceJob
from .tts_normalizer import normalize_text_for_tts
from .voice import (
    DEFAULT_VOICE_DIRECTION,
    VOICE_MODEL_ID,
    VOICE_MODELS,
    VOICE_MODEL_IDS,
    VOICE_OPTIONS,
    add_random_short_pause_cues,
    clean_narration_for_tts,
)

UI_PATH = Path(__file__).resolve().parent.parent / "webui" / "index.html"
MAX_UPLOAD_BYTES = 1_500 * 1024 * 1024
MAX_MASTER_BYTES = 30 * 1024 * 1024
MAX_FLOW_IMAGE_BYTES = 24 * 1024 * 1024
FLOW_AUTO_RETRY_LIMIT = 1
FLOW_RETRY_DELAY_SECONDS = 60  # 1.15.54: the one automatic retry of a scene waits 60 s on its own timer
FLOW_MAX_REQUEUE_PASSES = 3  # 1.15.54: a scene that still fails goes to the end of the queue at most 3 times
DEFAULT_FLOW_SCENE_PAUSE_SECONDS = 0.0  # configurable inter-scene pacing pause (0-30 s); 0 keeps immediate unit-test behavior
VOICE_MAX_REQUEUE_PASSES = 3  # 1.15.54: a voice group the extension gives up on goes to the end at most 3 times
TELEGRAM_SHOT_WAIT_SECONDS = 3.0  # 1.15.54: how long a quota alert waits for the extension's picture
TELEGRAM_SHOT_MAX_WIDTH = 1920
TELEGRAM_SHOT_JPEG_QUALITY = 85
# A scene is leased to one Chrome tab. The extension waits up to ~315 s for a result (controls 90 s,
# submission 45 s, generation 180 s), so the lease is longer than that. After it expires the scene goes back.
FLOW_LEASE_SECONDS = 420



def telegram_jpeg(source) -> bytes | None:
    """JPEG for Telegram: width at most TELEGRAM_SHOT_MAX_WIDTH, quality TELEGRAM_SHOT_JPEG_QUALITY.

    `source` is bytes (PNG/JPEG from the extension) or a PIL image. Returns None when Pillow is missing.
    """
    if source is None:
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    image = source if isinstance(source, Image.Image) else Image.open(io.BytesIO(source))
    image = image.convert("RGB")
    if image.width > TELEGRAM_SHOT_MAX_WIDTH:
        height = max(1, round(image.height * TELEGRAM_SHOT_MAX_WIDTH / image.width))
        image = image.resize((TELEGRAM_SHOT_MAX_WIDTH, height), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=TELEGRAM_SHOT_JPEG_QUALITY, optimize=True)
    return buffer.getvalue()


def grab_local_screen():
    """This PC's screen as a PIL image: Pillow first, mss second. None when neither works."""
    try:
        from PIL import ImageGrab

        return ImageGrab.grab(all_screens=True)
    except Exception:
        pass
    try:
        import mss
        from PIL import Image

        with mss.mss() as shots:
            shot = shots.grab(shots.monitors[0])
            return Image.frombytes("RGB", shot.size, shot.rgb)
    except Exception:
        return None


class FlowLeaseError(ValueError):
    code = "flow_lease_mismatch"
VOICE_BATCH_TARGET_SCENES = 20
VOICE_BATCH_MAX_SCENES = 25
VOICE_BATCH_MAX_TEXT_BYTES = 4_800
VOICE_BATCH_MAX_WORDS = 420
VOICE_BATCH_MAX_ESTIMATED_SECONDS = 190.0
VOICE_BATCH_PAUSE_SECONDS_PER_SENTENCE = 0.22


def _voice_text_metrics(text: str) -> dict:
    value = str(text or "").strip()
    words = len(re.findall(r"[\w’'-]+", value, flags=re.UNICODE))
    sentences = max(1, len(re.findall(r"[.!?…]+(?:[’'\"])?(?:\s|$)", value)))
    text_bytes = len(value.encode("utf-8"))
    estimated_seconds = words * 60.0 / 138.0 + sentences * VOICE_BATCH_PAUSE_SECONDS_PER_SENTENCE
    return {"bytes": text_bytes, "words": words, "seconds": estimated_seconds}


def _voice_batch_ranges(numbers: list[int]) -> str:
    values = sorted({int(number) for number in numbers})
    if not values:
        return ""
    ranges = []
    start = previous = values[0]
    for number in values[1:]:
        if number == previous + 1:
            previous = number
            continue
        ranges.append((start, previous))
        start = previous = number
    ranges.append((start, previous))
    return ", ".join(f"{start:03d}" if start == end else f"{start:03d}–{end:03d}" for start, end in ranges)


def _partition_voice_scene_groups(items: list[dict]) -> list[list[dict]]:
    """Create balanced, contiguous scene groups within conservative TTS text/time caps."""
    if not items:
        return []
    ordered = sorted(items, key=lambda item: int(item["number"]))
    contiguous_runs: list[list[dict]] = []
    run: list[dict] = []
    for item in ordered:
        if run and int(item["number"]) != int(run[-1]["number"]) + 1:
            contiguous_runs.append(run)
            run = []
        run.append(item)
    if run:
        contiguous_runs.append(run)

    output: list[list[dict]] = []
    for segment in contiguous_runs:
        desired_batches = max(1, (len(segment) + VOICE_BATCH_TARGET_SCENES - 1) // VOICE_BATCH_TARGET_SCENES)
        target_size = max(1, (len(segment) + desired_batches - 1) // desired_batches)
        current: list[dict] = []
        totals = {"bytes": 0, "words": 0, "seconds": 0.0}

        def flush() -> None:
            nonlocal current, totals
            if current:
                output.append(current)
            current = []
            totals = {"bytes": 0, "words": 0, "seconds": 0.0}

        for item in segment:
            metrics = item.get("metrics") or _voice_text_metrics(item.get("batch_text", item.get("narration", "")))
            number = int(item["number"])
            if (
                metrics["bytes"] > VOICE_BATCH_MAX_TEXT_BYTES
                or metrics["words"] > VOICE_BATCH_MAX_WORDS
                or metrics["seconds"] > VOICE_BATCH_MAX_ESTIMATED_SECONDS
            ):
                raise ValueError(
                    f"Narration сцены {number:03d} слишком длинная для безопасного TTS-запроса "
                    f"({metrics['bytes']} байт, {metrics['words']} слов, около {metrics['seconds']:.0f} сек.). "
                    "Сократите или разделите narration этой сцены в мастер-промпте."
                )
            would_exceed = current and (
                len(current) >= VOICE_BATCH_MAX_SCENES
                or totals["bytes"] + metrics["bytes"] + 2 > VOICE_BATCH_MAX_TEXT_BYTES
                or totals["words"] + metrics["words"] > VOICE_BATCH_MAX_WORDS
                or totals["seconds"] + metrics["seconds"] > VOICE_BATCH_MAX_ESTIMATED_SECONDS
            )
            if would_exceed:
                flush()
            current.append(item)
            totals["bytes"] += metrics["bytes"] + (2 if len(current) > 1 else 0)
            totals["words"] += metrics["words"]
            totals["seconds"] += metrics["seconds"]
            if len(current) >= target_size:
                flush()
        flush()
    return output


def voice_batch_limits() -> dict:
    """Current batch limits. A saved voice hold is valid only while these match (1.15.51)."""
    return {
        "target_scenes": VOICE_BATCH_TARGET_SCENES,
        "max_scenes": VOICE_BATCH_MAX_SCENES,
        "max_text_bytes": VOICE_BATCH_MAX_TEXT_BYTES,
        "max_words": VOICE_BATCH_MAX_WORDS,
        "max_estimated_seconds": VOICE_BATCH_MAX_ESTIMATED_SECONDS,
    }


def voice_batch_stale_reason(item: dict, scene_numbers: list[int]) -> str:
    """Empty string when the held scenes still form part of a batch group under the current limits.

    A hold saved before 1.15.51 has no partition data: nothing can be re-checked, and the content
    hash still guards its text, so such a hold is kept as before.
    """
    saved_limits = item.get("batch_limits")
    if saved_limits is not None and saved_limits != voice_batch_limits():
        return "лимиты батча изменились"
    candidates = item.get("batch_candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    try:
        rebuilt = _partition_voice_scene_groups([
            {"number": int(candidate["number"]), "metrics": dict(candidate["metrics"])}
            for candidate in candidates
        ])
    except (KeyError, TypeError, ValueError):
        return "не удалось пересчитать группы батча"
    groups = [{int(entry["number"]) for entry in group} for group in rebuilt]
    wanted = {int(number) for number in scene_numbers}
    if not any(wanted <= group for group in groups):
        return "состав сцен не совпадает ни с одной актуальной группой батча"
    return ""


def _safe_slug(name: str) -> str:
    clean = re.sub(r"[^\w.-]+", "-", str(name or "").strip(), flags=re.UNICODE).strip(".-_")
    return clean[:72] or "my-project"


def final_video_name(code: str) -> str:
    """File name of the finished video: EN keeps the original name, other languages get a suffix."""
    return "final_video.mp4" if code == "en" else f"final_video_{code}.mp4"


def _add_named_copy(source: Path, target: Path, log) -> None:
    """Writes a second, readable name next to the finished video (a real copy, not a hard link:
    a re-render that truncates final_video.mp4 in place must not change the named file). The original
    final_video*.mp4 names stay for the assembly and skip_existing."""
    try:
        shutil.copy2(source, target)
        log(f"Копия с понятным именем: {target.name}")
    except OSError as exc:
        log(f"Не удалось создать копию {target.name}: {exc}")


def _safe_relative(name: str) -> Path:
    normalized = str(name or "").replace("\\", "/").strip()
    pure = PurePosixPath(normalized)
    if pure.is_absolute() or re.match(r"^[A-Za-z]:", normalized) or not pure.parts or any(part in {"..", "."} for part in pure.parts):
        raise ValueError("Некорректный путь файла.")
    return Path(*[part for part in pure.parts if part])


def _flow_image_extension(data: bytes, mime: str = "") -> str:
    if not data:
        raise ValueError("Flow вернул пустое изображение.")
    declared_mime = str(mime or "").split(";", 1)[0].strip().lower()
    if declared_mime and not declared_mime.startswith("image/") and declared_mime not in {"application/octet-stream", "binary/octet-stream"}:
        raise ValueError("Flow вернул медиа, которое не является изображением.")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"BM"):
        return ".bmp"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return ".tif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if len(data) >= 16 and data[4:8] == b"ftyp":
        brands = data[8:40]
        if b"avif" in brands or b"avis" in brands:
            return ".avif"
        if any(brand in brands for brand in (b"heic", b"heix", b"hevc", b"hevx")):
            return ".heic"
    raise ValueError("Не удалось определить поддерживаемый формат Flow-изображения (PNG, JPEG, WebP, AVIF, HEIC, GIF, BMP или TIFF).")


_IMAGE_PROMPT_HEADER = re.compile(
    r"^\s*(?:(?:image|visual)\s+prompt|prompt\s+(?:for\s+)?(?:image|photo)|промпт\s+(?:для\s+)?(?:изображени[яе]|фото))"
    r"\s*(?:[-—–]\s*(?:english|en|английский|англ\.?)\s*)?[:：]\s*(?P<inline>.*)$",
    re.I,
)
_GENERIC_PROMPT_HEADER = re.compile(r"^\s*(?:prompt|промпт)\s*[:：]\s*(?P<inline>.*)$", re.I)
_DESCRIPTION_HEADER = re.compile(r"^\s*(?:описание изображения|visual description)\s*(?:\([^)]*\))?\s*[:：]\s*(?P<inline>.*)$", re.I)
_METADATA_LINE = re.compile(
    r"^\s*(?:narration(?:\s+(?:excerpt|fragment|text))?|voice[- ]?over|озвучка|озвучення|диктор(?:ський\s+текст)?|spreker|verteller|sprecher(?:text)?|"
    r"описание изображения|опис зображення|монтаж|текст на экране|текст на екрані|on[- ]screen text|editing notes?)"
    r"(?:\s*\([^)]*\))?\s*[:：—-]",
    re.I,
)
_END_DOCUMENT_SECTION = re.compile(
    r"^\s*\d{1,2}\.\s+(?:полный\s+(?:русский|украинский|нидерландский|голландский|немецкий)\s+текст\s+озвучки|"
    r"повний\s+український\s+текст\b|volledige\s+nederlandse\b|vollst[aä]ndiger\s+deutscher\b|"
    r"расч[её]т хронометража|розрахунок хронометражу|"
    r"последовательный список промптов|инструкци(?:я|и) по генерации изображений|"
    r"инструкци(?:я|и) по монтажу|финальный контроль качества|"
    r"итоговые(?:\s+производственные)? показатели)\b",
    re.I,
)


def _image_prompt(text: str) -> str:
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    marker_index = None
    marker_inline = ""
    for matcher in (_IMAGE_PROMPT_HEADER, _GENERIC_PROMPT_HEADER):
        for index, line in enumerate(lines):
            match = matcher.match(line)
            if match:
                marker_index = index
                marker_inline = match.group("inline") or ""
                break
        if marker_index is not None:
            break
    if marker_index is None:
        for index, line in enumerate(lines):
            match = _DESCRIPTION_HEADER.match(line)
            if match:
                return match.group("inline").strip()
    if marker_index is not None:
        content = [marker_inline] if marker_inline.strip() else []
        for line in lines[marker_index + 1:]:
            if _END_DOCUMENT_SECTION.match(line) or _METADATA_LINE.match(line):
                break
            numbered_title = re.match(r"^\s*\d{1,2}\.\s+(.{5,100})\s*$", line)
            if numbered_title and numbered_title.group(1).strip().isupper():
                break
            content.append(line)
        value = "\n".join(content).strip()
        # Production packages often add a long dashed separator after each prompt.
        return re.sub(r"(?:\s*[-=_]{8,})+\s*$", "", value).strip()

    clean = []
    for line in lines:
        if _END_DOCUMENT_SECTION.match(line):
            break
        if _METADATA_LINE.match(line):
            continue
        clean.append(line)
    value = "\n".join(clean).strip()
    value = re.sub(r"^\s*(?:(?:image|visual)\s+)?prompt\s*[:：]\s*", "", value, count=1, flags=re.I)
    return value.strip()


class ApiError(ValueError):
    """Expected request error with its own HTTP status (400 unless a subclass says otherwise)."""

    status = 400
    code = ""


class ConflictError(ApiError, RuntimeError):  # RuntimeError too: callers that expected it keep working
    """The request clashes with work that is running now (HTTP 409)."""

    status = 409
    code = "conflict"


_API_VALIDATION_ERRORS = (ValueError, RuntimeError, KeyError, TypeError, PermissionError, FileNotFoundError)


def api_error_payload(exc: BaseException) -> tuple[int, dict]:
    """HTTP status and JSON body for a failed API call. Expected errors are 400/409; anything else is 500."""
    if isinstance(exc, ApiError):
        status = exc.status
    elif isinstance(exc, _API_VALIDATION_ERRORS):
        status = 400
    else:
        status = 500
    payload: dict = {"ok": False, "error": str(exc) or type(exc).__name__}
    code = getattr(exc, "code", "")
    if code:
        payload["code"] = code
    return status, payload


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Write through a temporary file in the same folder, flush and fsync, then replace.

    A crash or a power cut leaves either the old file or the new one, never half of a file.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding=encoding) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload, indent: int = 2) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=indent))


def voice_hold_content_hash(rows: list, voice_id: str, language: str) -> str:
    """sha256 over (scene_id, source text, voice_id, language). The source text is the English scene narration,
    so a translation change never looks like a content change, but an edited scene always does."""
    entries = [
        [int(row.get("number", 0)), str(row.get("source_narration") or row.get("narration") or "").strip(),
         str(voice_id), str(language)]
        for row in rows
    ]
    encoded = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


STALE_VOICE_BUTTON_TEXT = "Кнопка устарела"


class JobManager:
    def __init__(self):
        self.on_error: Callable[[str, BaseException], None] | None = None
        self.lock = threading.RLock()
        self.current: dict = {
            "running": False,
            "status": "idle",
            "name": "",
            "phase": "",
            "progress": 0,
            "error": "",
            "started_at": None,
            "finished_at": None,
        }
        self.cancel_event: threading.Event | None = None
        self.logs: deque[dict] = deque(maxlen=240)

    def log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self.logs.append({"time": stamp, "message": str(message)})

    def progress(self, phase: str, percent: float) -> None:
        with self.lock:
            self.current["phase"] = str(phase)
            self.current["progress"] = max(0, min(100, round(float(percent), 1)))

    def is_running(self) -> bool:
        with self.lock:
            return bool(self.current.get("running"))

    def start(self, name: str, function: Callable[[Callable[[str], None], Callable[[str, float], None], threading.Event], object]) -> None:
        with self.lock:
            if self.current["running"]:
                if self.current.get("name") == name:
                    return  # the same task is already running: a second start changes nothing
                raise RuntimeError("Уже выполняется другая задача.")
            cancel = threading.Event()
            self.cancel_event = cancel
            self.current = {
                "running": True,
                "status": "running",
                "name": name,
                "phase": "Подготовка…",
                "progress": 0,
                "error": "",
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": None,
            }
        self.log(f"Запущено: {name}")

        def worker() -> None:
            try:
                function(self.log, self.progress, cancel)
                with self.lock:
                    if cancel.is_set():
                        self.current["status"] = "stopped"
                        self.current["phase"] = "Остановлено"
                    else:
                        self.current["status"] = "done"
                        self.current["phase"] = "Готово"
                        self.current["progress"] = 100
                    self.current["running"] = False
                    self.current["finished_at"] = datetime.now().isoformat(timespec="seconds")
                self.log("Задача завершена." if not cancel.is_set() else "Задача остановлена.")
            except Exception as exc:
                if not cancel.is_set() and self.on_error:
                    try:
                        self.on_error(name, exc)
                    except Exception:
                        pass
                with self.lock:
                    if cancel.is_set():
                        self.current["status"] = "stopped"
                        self.current["error"] = ""
                        self.current["phase"] = "Остановлено"
                    else:
                        self.current["status"] = "error"
                        self.current["error"] = str(exc)
                        self.current["phase"] = "Ошибка"
                    self.current["running"] = False
                    self.current["finished_at"] = datetime.now().isoformat(timespec="seconds")
                self.log("Задача остановлена." if cancel.is_set() else f"Ошибка: {exc}")

        threading.Thread(target=worker, name="FlowBatch-web-job", daemon=True).start()

    def stop(self) -> None:
        with self.lock:
            cancel = self.cancel_event
            running = self.current.get("running", False)
        if running and cancel:
            cancel.set()
            self.log("Запрошена остановка. Текущий шаг может завершиться перед остановкой.")

    def snapshot(self) -> dict:
        with self.lock:
            return {"job": dict(self.current), "logs": list(self.logs)}


class PipelineConfigError(ValueError):
    """A start request that needs an action from the user; `code` tells the UI which one."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _new_pair_code() -> str:
    return f"{secrets.randbelow(10 ** 6):06d}"


def _voice_signature(voice: dict) -> str:
    return json.dumps({key: voice[key] for key in sorted(voice)}, ensure_ascii=False, sort_keys=True)


def _voice_is_local(voice: dict) -> bool:
    return str((voice or {}).get("engine") or "ai") == "local"


def _voice_is_edge(voice: dict) -> bool:
    return str((voice or {}).get("engine") or "ai") == "edge"


_FOLDER_DIALOG_CODE = r"""
import sys
import tkinter as tk
from tkinter import filedialog

initial = sys.argv[1] or None
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
chosen = filedialog.askdirectory(parent=root, initialdir=initial, mustexist=False,
                                 title="Выберите папку для всех файлов FlowBatch")
root.destroy()
sys.stdout.buffer.write((chosen or "").encode("utf-8"))
"""


def choose_folder_dialog(initial: str = "") -> str:
    """Open the system folder picker on this computer. Returns the chosen folder, or '' if cancelled.

    The picker runs in its own short-lived Python process so the web server keeps answering while it is open.
    """
    import subprocess
    import sys

    start = initial if initial and Path(initial).is_dir() else str(Path.home())
    try:
        result = subprocess.run(
            [sys.executable, "-c", _FOLDER_DIALOG_CODE, start],
            capture_output=True, timeout=900,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Окно выбора папки не ответило за 15 минут. Попробуйте ещё раз.") from exc
    except OSError as exc:
        raise ValueError(f"Не удалось открыть окно выбора папки: {exc}.") from exc
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        reason = f" ({detail[-1]})" if detail else ""
        raise ValueError(
            "Не удалось открыть окно выбора папки" + reason + ". "
            "Проверьте, что Python установлен с компонентом tkinter (в установщике Python он включён по умолчанию)."
        )
    return result.stdout.decode("utf-8", "replace").strip()


def _mask_token(token: str) -> str:
    return f"{token[:6]}…{token[-4:]}" if len(token) > 12 else ""


class WebState:
    def __init__(self, workspace: Path):
        self.workspace = workspace.expanduser().resolve()
        self.settings_path = self.workspace / "settings.json"
        from . import __version__ as app_version
        self.errors = ErrorJournal(self.workspace / "logs" / "errors.log", app_version)
        self._settings_lock = threading.RLock()
        self.projects_root = self._projects_root_for(self._load_app_settings().get("data_dir"))
        self.pipeline = AutoPipeline(self, self.workspace / "pipeline_state.json", notify=self._notify_chat)
        self._last_plan: dict = {}
        self._local_auto: dict | None = None
        self._local_auto_stop = threading.Event()
        self._seen_errors: set = set()
        self.telegram: TelegramBot | None = None
        # Screenshot requests from the Telegram bot, answered by the Chrome extension.
        self.screenshot_lock = threading.Lock()
        self.screenshot_request_id = 0
        self.screenshot_answered_id = 0
        self.screenshot_requested_at = 0.0
        self._shot_waiters: dict[int, threading.Event] = {}  # 1.15.54: alert requests waiting for the extension
        self._shot_bytes: dict[int, bytes] = {}
        self._shot_expired: set[int] = set()
        self.extension_seen_at = float("-inf")  # never seen: must not look 'recent' after a reboot
        self.telegram_pair_code = _new_pair_code()
        self.telegram_api_factory = lambda token: TelegramApi(token)
        self.projects_root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.media_operation_lock = threading.RLock()
        self.current_slug = "my-project"
        self.current_name = "Мой проект"
        self.master_source_name = ""
        self.jobs = JobManager()
        # Local voice-over (Chatterbox, on this computer): an alternative to the AI Studio queue.
        self.local_voice = LocalVoiceJob(on_error=self.record_error)  # 1.15.52: full traceback to the journal
        try:
            moved = chatterbox_engine.migrate_from_workspace(self.workspace)  # 1.15.45: once, from the old place
            if moved:
                self.errors.record("Chatterbox", "Установка перенесена в папку программы: " + ", ".join(moved), "")
        except OSError as exc:
            self.errors.record("Chatterbox", f"Не удалось перенести установку в папку программы: {exc}", "")
        self.local_install = chatterbox_engine.ChatterboxInstall(on_error=self.record_error)
        self.local_voice_timer = ActivityTimer()
        self.jobs.on_error = lambda name, exc: self.errors.record_exception("задача", exc, f"Задача: {name}")
        self.profile_dir = default_profile_dir()
        self.auth_done: threading.Event | None = None
        self.auth_thread: threading.Thread | None = None
        self.auth_service = ""
        self.flow_lock = threading.RLock()
        self.flow_pending: list[dict] = []
        self.flow_current: dict | None = None
        self.flow_completed: list[int] = []
        self.flow_errors: list[dict] = []
        self.flow_retry_history: list[dict] = []
        self.flow_reported_attempts: set[tuple[int, int, str]] = set()
        self.flow_pause_until = 0.0
        self.flow_scene_pause_seconds = DEFAULT_FLOW_SCENE_PAUSE_SECONDS
        self.flow_requeued: list[dict] = []  # 1.15.54: scenes moved to the end of the queue, with their pass number
        self.flow_status = "idle"
        self.flow_last_seen = 0.0
        self.flow_lease_id: str | None = None
        self.flow_lease_expires = 0.0
        self.voice_lock = threading.RLock()
        self.translation_lock = threading.RLock()
        self.language_lock = threading.Lock()
        self.language_jobs: dict[str, dict] = {}
        self.voice_pending: list[dict] = []
        self.voice_current: dict | None = None
        self.voice_completed: list[str] = []
        self.voice_errors: list[dict] = []
        self.voice_batches: list[dict] = []
        self.voice_status = "idle"
        self.voice_total = 0
        self.voice_request_total = 0
        self.voice_skipped_existing = 0
        self.voice_last_seen = 0.0
        self.voice_skipped_zero_duration: list[int] = []
        self.voice_name = "Charon"
        self.voice_direction = DEFAULT_VOICE_DIRECTION
        self.voice_model = VOICE_MODEL_ID
        self.voice_models_used: list[str] = []  # models this queue run has already tried (quota switches)
        self.voice_languages = ["en"]
        self._ffmpeg_checked_at = 0.0
        self._ffmpeg_status_cache: dict | None = None
        self.flow_timer = ActivityTimer()
        self.voice_timer = ActivityTimer()
        self.montage_timer = ActivityTimer()
        self.select_project(self.current_name)
        self._telegram_restart()

    @property
    def project_dir(self) -> Path:
        return self.projects_root / self.current_slug

    @property
    def music_dir(self) -> Path:
        """Music folder in the data directory: the user's own tracks (1.15.47)."""
        return self.workspace / "music"

    @property
    def music_cache_dir(self) -> Path:
        return self.music_dir / "cache"

    @property
    def assets_dir(self) -> Path:
        return self.project_dir / "assets"

    @property
    def output_dir(self) -> Path:
        return self.project_dir / "output"

    @property
    def master_path(self) -> Path:
        return self.project_dir / "master_prompt.txt"

    @property
    def voice_hold_path(self) -> Path:
        return self.project_dir / ".voice_queue_hold.json"

    def translation_cache_path(self, language: str = "ru") -> Path:
        # One file per language, so Ukrainian never overwrites the Russian cache.
        return self.project_dir / f"narration_{language}.json"

    def _load_cached_translations(self, scenes, language: str = "ru") -> dict[int, str]:
        try:
            saved = json.loads(self.translation_cache_path(language).read_text(encoding="utf-8"))
            records = saved.get("scenes", {}) if saved.get("schema") == 1 else {}
        except (OSError, ValueError, TypeError):
            records = {}
        result: dict[int, str] = {}
        for scene in scenes:
            native_val = (
                scene.native_narration(language)
                if hasattr(scene, "native_narration")
                else (getattr(scene, f"narration_{language}", "") or "").strip()
            )
            if native_val:
                result[scene.number] = native_val
                continue
            narration = scene.narration.strip()
            record = records.get(str(scene.number), {}) if isinstance(records, dict) else {}
            digest = hashlib.sha256(narration.encode("utf-8")).hexdigest()
            if narration and isinstance(record, dict) and record.get("source_sha256") == digest:
                translated = str(record.get("translation") or "").strip()
                if translated:
                    result[scene.number] = translated
        return result

    @staticmethod
    def _parse_use_ready_text(options: dict | None) -> bool:
        if not options:
            return False
        raw = options.get("use_ready_text", False)
        if isinstance(raw, str):
            return raw.strip().lower() in {"1", "true", "yes", "on", "native", "direct"}
        return bool(raw)

    def _script_native_languages(self, scenes: list | None = None) -> list[str]:
        if scenes is None:
            if not self.master_path.is_file():
                return []
            try:
                _, scenes = load_master_prompt(self.master_path)
            except Exception:
                return []
        return native_narration_languages(scenes or [])

    def _script_has_native_language(self, language: str, scenes: list | None = None) -> bool:
        code = str(language or "").strip().lower()
        if not code:
            return False
        return code in self._script_native_languages(scenes)

    def _script_has_native_russian(self, scenes: list | None = None) -> bool:
        return self._script_has_native_language("ru", scenes)

    def _ensure_translated_narrations(
        self,
        scenes,
        language: str = "ru",
        *,
        use_ready_text: bool = False,
    ) -> dict[int, str]:
        if not is_translated(language):
            raise TranslationError("Для английского перевод не нужен.")
        name = language_name(language)
        with self.translation_lock:
            cached: dict[int, str] = {}
            for scene in scenes:
                native_val = (
                    scene.native_narration(language)
                    if hasattr(scene, "native_narration")
                    else (getattr(scene, f"narration_{language}", "") or "").strip()
                )
                if native_val:
                    cached[scene.number] = native_val
            if use_ready_text:
                for scene in scenes:
                    if scene.number not in cached and scene.narration.strip():
                        cached[scene.number] = scene.narration.strip()
                return cached
            loaded_cache = self._load_cached_translations(scenes, language)
            for num, val in loaded_cache.items():
                cached.setdefault(num, val)
            missing = [scene for scene in scenes if scene.narration.strip() and scene.number not in cached]
            if not missing:
                return cached
            try:
                translated = translate_english((scene.narration.strip() for scene in missing), language)
            except TranslationError:
                raise
            except Exception as exc:
                raise TranslationError(f"Не удалось подготовить текст narration ({name}): {exc}") from exc
            if len(translated) != len(missing):
                raise TranslationError(f"Переводчик вернул не все варианты narration ({name}).")
            path = self.translation_cache_path(language)
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                records = saved.get("scenes", {}) if saved.get("schema") == 1 else {}
            except (OSError, ValueError, TypeError):
                records = {}
            if not isinstance(records, dict):
                records = {}
            for scene, text in zip(missing, translated):
                source = scene.narration.strip()
                text = str(text or "").strip()
                if not text:
                    raise TranslationError(f"Пустой перевод ({name}) для сцены {scene.number:03d}; очередь не запущена.")
                records[str(scene.number)] = {
                    "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                    "source": source,
                    "translation": text,
                }
                cached[scene.number] = text
            payload = {"schema": 1, "engine": f"Argos Translate · English → {name} (local)", "scenes": records}
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, payload)
            return cached

    def _notify_voice_hold(self) -> None:
        """Send the held voice group to the paired Telegram chat with Continue / Retry buttons."""
        bot = getattr(self, "telegram", None)
        current = self.voice_current or {}
        if bot is None or not current:
            return
        if self.voice_errors and self.voice_errors[-1].get("hold_state") == "quota_hold":
            return  # the quota alert (with a picture) is sent by _send_quota_alert
        scene_numbers = list(current.get("scene_numbers") or [current.get("number", 0)])
        ranges = str(current.get("range_label") or _voice_batch_ranges(scene_numbers))
        language = str(current.get("language_label") or current.get("language") or "en").upper()
        reason = str(self.voice_errors[-1].get("message", "")) if self.voice_errors else ""
        text = (
            f"⚠️ Озвучка удержана: сцены {ranges} ({language})\n{reason[:400]}\n\n"
            "▶️ Продолжить — заберу уже готовое аудио со страницы AI Studio, новый запрос не отправляется.\n"
            "🔁 Повторить — сгенерирую группу заново (тратит квоту).\n"
            "📸 Скрин — пришлю снимок вкладки AI Studio кнопкой в расширении."
        )
        hold_id = str(current.get("hold_id") or "")
        bot.notify_with_buttons(text, [[("▶️ Продолжить", f"voice_hold:continue:{hold_id}"), ("🔁 Повторить", f"voice_hold:retry:{hold_id}")]])

    def _persist_voice_hold(self) -> None:
        path = self.voice_hold_path
        if self.voice_current:
            self._stamp_voice_hold(self.voice_current)
        # One Telegram message per held group: notify when the hold appears, reset once it is gone.
        if self.voice_status == "error_hold" and self.voice_current:
            key = str(self.voice_current.get("batch_id") or self.voice_current.get("number") or "")
            if key and key != getattr(self, "_voice_hold_notified", ""):
                self._voice_hold_notified = key
                self.voice_current["hold_id"] = uuid.uuid4().hex  # each new hold gets its own id: old buttons go stale
                self._notify_voice_hold()
        elif self.voice_status != "error_hold":
            self._voice_hold_notified = ""
        if not self.voice_current:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"current": self.voice_current, "updated_at": datetime.now().isoformat(timespec="seconds")}
        try:
            atomic_write_json(path, payload)
        except OSError as exc:
            self.jobs.log(f"Не удалось сохранить защиту от повтора TTS-сцены: {exc}")

    def _restore_voice_hold(self) -> None:
        with self.voice_lock:
            if self.voice_current is not None or self.voice_status in {"queued", "running"}:
                return
        path = self.voice_hold_path
        if not path.is_file():
            return
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            item = saved.get("current") or {}
            number = int(item.get("number", item.get("start_number", 0)))
            language = str(item.get("language") or "en").lower()
            if language not in known_codes():
                language = "en"
            scene_rows = list(item.get("scenes") or [])
            if not scene_rows:
                narration = str(item.get("narration") or "").strip()
                if not narration:
                    raise ValueError("invalid held voice task")
                if not item.get("speech_text"):
                    legacy_prompt = str(item.get("prompt") or "")
                    divider = "\n\nNarration:\n"
                    if divider in legacy_prompt:
                        legacy_direction, legacy_speech = legacy_prompt.split(divider, 1)
                        item["direction"] = str(item.get("direction") or legacy_direction)
                        item["speech_text"] = legacy_speech
                    else:
                        item["direction"] = str(item.get("direction") or DEFAULT_VOICE_DIRECTION)
                        item["speech_text"] = narration
                scene_rows = [{
                    "number": number,
                    "narration": narration,
                    "source_narration": str(item.get("source_narration") or narration),
                    "speech_text": str(item.get("speech_text") or narration),
                }]
            for row in scene_rows:
                row["number"] = int(row.get("number", 0))
                row["narration"] = str(row.get("narration") or "").strip()
                row["source_narration"] = str(row.get("source_narration") or row["narration"]).strip()
                row["speech_text"] = str(row.get("speech_text") or row["narration"]).strip()
            if not scene_rows or any(int(row["number"]) < 1 or not row["narration"] for row in scene_rows):
                raise ValueError("invalid held voice scene list")
            stale_reason = self._hold_stale_reason(item, scene_rows)
            if stale_reason:
                path.unlink(missing_ok=True)
                self.jobs.log(f"AI Studio: удержанная группа сброшена ({stale_reason}); очередь будет пересчитана заново.")
                return

            saved_numbers = set()
            if self.master_path.is_file():
                _, scenes = load_master_prompt(self.master_path)
                saved_audio = match_scene_audio_language_from_paths(scenes, find_audio_files(self.assets_dir), language)
                saved_numbers = set(saved_audio)
            all_numbers = [int(row["number"]) for row in scene_rows]
            already_saved = [number for number in all_numbers if number in saved_numbers]
            scene_rows = [row for row in scene_rows if int(row["number"]) not in saved_numbers]
            if not scene_rows:
                path.unlink(missing_ok=True)
                return

            scene_numbers = [int(row["number"]) for row in scene_rows]
            held_model = str(item.get("model") or VOICE_MODEL_ID)
            item["model"] = held_model if held_model in VOICE_MODEL_IDS else VOICE_MODEL_ID
            item["voice_name"] = str(item.get("voice_name") or "Charon")
            item["direction"] = str(item.get("direction") or DEFAULT_VOICE_DIRECTION)
            item["batch_id"] = str(item.get("batch_id") or f"restored-{language}-{scene_numbers[0]:03d}-{time.time_ns():x}")
            item.update({
                "number": scene_numbers[0],
                "start_number": scene_numbers[0],
                "end_number": scene_numbers[-1],
                "scene_numbers": scene_numbers,
                "scene_count": len(scene_numbers),
                "range_label": _voice_batch_ranges(scene_numbers),
                "language": language,
                "language_label": language.upper(),
                "scenes": scene_rows,
                "narration": "\n\n".join(row["narration"] for row in scene_rows),
                "source_narration": "\n\n".join(row["source_narration"] for row in scene_rows),
                "speech_text": "\n\n".join(row["speech_text"] for row in scene_rows),
            })
            error = {
                "number": scene_numbers[0],
                "start_number": scene_numbers[0],
                "end_number": scene_numbers[-1],
                "scene_numbers": scene_numbers,
                "batch_id": item["batch_id"],
                "language": language,
                "message": "FlowBatch restarted while this scene group was active; check AI Studio before retrying.",
            }
            with self.voice_lock:
                self.voice_pending = []
                self.voice_current = item
                self.voice_completed = [self._voice_task_key(value, language) for value in already_saved]
                self.voice_errors = [error]
                self.voice_batches = [self._voice_batch_public(item, "error_hold")]
                self.voice_status = "error_hold"
                self.voice_total = len(all_numbers)
                self.voice_request_total = 1
                self.voice_skipped_existing = len(already_saved)
                self.voice_name = item["voice_name"]
                self.voice_model = item["model"]
                self.voice_languages = ["en"] if language == "en" else ["en", language]
            self.jobs.log(
                f"AI Studio: восстановлена удерживаемая группа сцен {_voice_batch_ranges(scene_numbers)} ({language.upper()}) "
                f"после перезапуска; проверьте вкладку перед повтором."
                + (f" Уже сохранённые дорожки пропущены: {_voice_batch_ranges(already_saved)}." if already_saved else "")
            )
        except Exception:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def select_project(self, name: str, *, slug_override: str | None = None) -> dict:
        with self.media_operation_lock:
            return self._select_project(name, slug_override=slug_override)

    def _select_project(self, name: str, *, slug_override: str | None = None) -> dict:
        name = re.sub(r"\s+", " ", str(name or "")).strip() or "Мой проект"
        if slug_override is None:
            slug = _safe_slug(name)
        else:
            project = next((item for item in self.project_list() if item["slug"] == str(slug_override)), None)
            if project is None:
                raise ValueError("Выбранный проект не найден.")
            slug = project["slug"]
            name = str(project["name"])
        previous_slug = getattr(self, "current_slug", "")
        if hasattr(self, "jobs") and self.jobs.snapshot()["job"]["running"] and slug != self.current_slug:
            raise RuntimeError("Дождитесь завершения текущей задачи перед переключением проекта.")
        if hasattr(self, "flow_lock") and self._flow_live() and slug != self.current_slug:
            raise RuntimeError("Очередь Flow ещё работает. Остановите её в Google Flow и повторите.")
        if hasattr(self, "voice_lock") and self._voice_live() and slug != self.current_slug:
            raise RuntimeError("Очередь озвучки ждёт решения: разрешите удержанную группу или остановите её, затем повторите.")
        if slug != previous_slug:
            for timer_name in ("flow_timer", "voice_timer", "montage_timer"):
                timer = getattr(self, timer_name, None)
                if timer is not None:
                    timer.reset()
            if hasattr(self, "flow_lock"):
                with self.flow_lock:
                    self.flow_pending = []
                    self.flow_current = None
                    self.flow_completed = []
                    self.flow_errors = []
                    self.flow_retry_history = []
                    self.flow_reported_attempts = set()
                    self.flow_pause_until = 0.0
                    self.flow_status = "idle"
                    self.flow_last_seen = 0.0
            if hasattr(self, "voice_lock"):
                with self.voice_lock:
                    self.voice_pending = []
                    self.voice_current = None
                    self.voice_completed = []
                    self.voice_errors = []
                    self.voice_batches = []
                    self.voice_status = "idle"
                    self.voice_total = 0
                    self.voice_request_total = 0
                    self.voice_skipped_existing = 0
                    self.voice_skipped_zero_duration = []
                    self.voice_languages = ["en"]
                    self.voice_last_seen = 0.0
        with self.lock:
            self.current_name = name
            self.current_slug = slug
            self.project_dir.mkdir(parents=True, exist_ok=True)
            self.assets_dir.mkdir(parents=True, exist_ok=True)
            self.output_dir.mkdir(parents=True, exist_ok=True)
            meta_path = self.project_dir / "project.json"
            self.master_source_name = ""
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    self.current_name = str(meta.get("name") or name)
                    self.master_source_name = str(meta.get("master_source_name") or "")
                except Exception:
                    pass
            if not self.master_source_name and self.master_path.is_file():
                self.master_source_name = self.master_path.name
            meta_path.write_text(json.dumps({"name": self.current_name, "slug": slug, "master_source_name": self.master_source_name}, ensure_ascii=False, indent=2), encoding="utf-8")
        if hasattr(self, "voice_lock"):
            self._restore_voice_hold()
        return {"name": self.current_name, "slug": self.current_slug}

    def project_list(self) -> list[dict]:
        items = []
        for folder in sorted(self.projects_root.iterdir(), key=lambda p: p.name.casefold()):
            if folder.is_symlink() or not folder.is_dir():
                continue
            name = folder.name
            try:
                meta = json.loads((folder / "project.json").read_text(encoding="utf-8"))
                name = meta.get("name", name)
            except Exception:
                pass
            items.append({"slug": folder.name, "name": name})
        return items

    def _flow_live(self) -> bool:
        """Only a queue that is really running (or waiting to run) blocks other work.

        A stopped queue can still hold a stale scene in memory; that must not lock the project.
        """
        return self.flow_status in {"queued", "running"}

    def _voice_live(self) -> bool:
        """A running queue or a held voice group (error_hold) blocks work; a stopped one does not."""
        return self.voice_status in {"queued", "running", "error_hold"}

    def _ensure_no_active_work(self, kind: str | None = None, number: int | None = None) -> None:
        if self.jobs.snapshot()["job"].get("running"):
            raise RuntimeError("Дождитесь завершения текущей задачи перед удалением файлов или проекта.")
        if kind in {None, "images"}:
            with self.flow_lock:
                if self._flow_live():
                    in_flight = {int(item["number"]) for item in list(self.flow_pending) + ([self.flow_current] if self.flow_current else [])}
                    # One scene can be removed while the queue works on other scenes.
                    if number is None or int(number) in in_flight:
                        raise RuntimeError("Остановите очередь Flow, затем повторите: сейчас она занята.")
        if kind in {None, "audio"}:
            with self.voice_lock:
                if self._voice_live():
                    # Like Flow: only a scene that AI Studio is working on right now is locked.
                    current = {int(item) for item in (self.voice_current or {}).get("scene_numbers") or []}
                    if self.voice_current and not current:
                        current = {int(self.voice_current["number"])}
                    if number is None:
                        raise RuntimeError("Остановите очередь AI Studio или разрешите удержанную группу, затем повторите.")
                    if int(number) in current:
                        raise RuntimeError("Эта сцена сейчас в работе в AI Studio. Дождитесь её или остановите очередь, затем повторите.")

    def create_project(self, name: str) -> dict:
        with self.media_operation_lock:
            return self._create_project(name)

    def _create_project(self, name: str) -> dict:
        name = re.sub(r"\s+", " ", str(name or "")).strip()
        if not name:
            raise ValueError("Введите имя нового проекта.")
        if len(name) > 120:
            raise ValueError("Имя проекта слишком длинное (лимит 120 символов).")
        slug = _safe_slug(name)
        if any(item["slug"] == slug or str(item["name"]).casefold() == name.casefold() for item in self.project_list()):
            raise ValueError("Проект с таким именем или путём уже существует. Выберите существующий проект или другое имя.")
        project = self.select_project(name)
        self.jobs.log(f"Создан новый проект «{project['name']}».")
        return project

    def open_project(self, slug: str) -> dict:
        with self.media_operation_lock:
            self._ensure_no_running_job("открывать проект")
            slug = str(slug or "").strip()
            project = next((item for item in self.project_list() if item["slug"] == slug), None)
            if project is None:
                raise ValueError("Выбранный проект не найден.")
            return self.select_project(project["name"], slug_override=project["slug"])

    def delete_project(self, slug: str, confirmation: str) -> dict:
        with self.media_operation_lock:
            self._ensure_no_running_job("удалять проект")
            return self._delete_project(slug, confirmation)

    def _delete_project(self, slug: str, confirmation: str) -> dict:
        slug = str(slug or "").strip()
        project = next((item for item in self.project_list() if item["slug"] == slug), None)
        if project is None:
            raise ValueError("Проект для удаления не найден.")
        name = str(project["name"])
        if str(confirmation or "") != name:
            raise ValueError("Имя подтверждения не совпадает. Проект не удалён.")
        self._ensure_no_active_work()
        root = self.projects_root.resolve()
        target = self.projects_root / slug
        if target.is_symlink():
            raise ValueError("Проект расположен по символической ссылке; безопасное удаление запрещено.")
        resolved = target.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError("Путь проекта выходит за пределы рабочей папки.") from exc
        if resolved == root or not resolved.is_dir():
            raise ValueError("Папка проекта недоступна для удаления.")
        was_current = slug == self.current_slug
        shutil.rmtree(resolved)
        self.jobs.log(f"Проект «{name}» и его файлы удалены безвозвратно.")
        if was_current:
            remaining = self.project_list()
            if remaining:
                active = self.open_project(remaining[0]["slug"])
            else:
                existing_slugs = {item["slug"] for item in self.project_list()}
                index = 1
                while True:
                    fallback_name = "Новый проект" if index == 1 else f"Новый проект {index}"
                    fallback_slug = _safe_slug(fallback_name)
                    if fallback_slug not in existing_slugs and fallback_slug != slug:
                        break
                    index += 1
                active = self.select_project(fallback_name)
        else:
            active = {"name": self.current_name, "slug": self.current_slug}
        return {"deleted": {"name": name, "slug": slug}, "project": active, "projects": self.project_list()}

    def delete_generated_media(self, kind: str, number: int | None = None) -> dict:
        with self.media_operation_lock:
            return self._delete_generated_media(kind, number)

    def _delete_generated_media(self, kind: str, number: int | None = None) -> dict:
        kind = str(kind or "").strip().lower()
        if kind not in {"images", "audio"}:
            raise ValueError("Тип медиа должен быть images или audio.")
        if number is not None:
            if isinstance(number, bool) or isinstance(number, float) and not number.is_integer():
                raise ValueError("Номер сцены должен быть целым числом.")
            try:
                number = int(number)
            except (TypeError, ValueError) as exc:
                raise ValueError("Номер сцены должен быть целым числом.") from exc
            if not 1 <= number <= 999999:
                raise ValueError("Номер сцены должен быть от 1 до 999999.")

        generated_dir = "images_flow" if kind == "images" else "audio_ai_studio"
        extensions = IMAGE_EXTENSIONS if kind == "images" else AUDIO_EXTENSIONS
        queue_lock = self.flow_lock if kind == "images" else self.voice_lock
        root = self.assets_dir / generated_dir
        with queue_lock:
            self._ensure_no_active_work(kind, number)
            assets_root = self.assets_dir.resolve()
            resolved_root = root.resolve()
            if root.is_symlink() or resolved_root.parent != assets_root:
                raise ValueError("Папка сгенерированных файлов расположена вне assets проекта.")
            files = []
            if root.is_dir():
                for path in root.rglob("*"):
                    if path.is_symlink() or not path.is_file() or path.suffix.lower() not in extensions:
                        continue
                    try:
                        resolved_file = path.resolve(strict=True)
                        resolved_file.relative_to(resolved_root)
                    except (OSError, ValueError):
                        continue
                    if number is not None and _number_from_name(path) != number:
                        continue
                    files.append(path)
            files.sort(key=lambda path: str(path).casefold())
            removed = []
            for path in files:
                path.unlink()
                removed.append(path.relative_to(self.assets_dir).as_posix())
            if root.is_dir():
                for folder in sorted((item for item in root.rglob("*") if item.is_dir() and not item.is_symlink()), key=lambda item: len(item.parts), reverse=True):
                    try:
                        folder.rmdir()
                    except OSError:
                        pass
                try:
                    root.rmdir()
                except OSError:
                    pass
            if removed and kind == "images" and number is None:
                self.flow_pending = []
                self.flow_completed = []
                self.flow_errors = []
                self.flow_retry_history = []
                self.flow_reported_attempts = set()
                self.flow_pause_until = 0.0
                self.flow_status = "idle"
                self.flow_last_seen = 0.0
            elif removed and number is None:
                self.voice_pending = []
                self.voice_current = None
                self.voice_completed = []
                self.voice_errors = []
                self.voice_batches = []
                self.voice_status = "idle"
                self.voice_total = 0
                self.voice_request_total = 0
                self.voice_skipped_existing = 0
                self.voice_skipped_zero_duration = []
                self.voice_languages = ["en"]
                self.voice_last_seen = 0.0
                self._persist_voice_hold()
        if removed:
            target_label = f"сцены {number:03d}" if number is not None else "проекта"
            media_label = "Flow-фото" if kind == "images" else "аудиофайлы AI Studio"
            self.jobs.log(f"Удалено сгенерированных файлов: {len(removed)} {media_label} · {target_label}.")
        return {"kind": kind, "number": number, "deleted": len(removed), "files": removed}

    def _load_app_settings(self) -> dict:
        """Read settings.json. A transient read error is retried; an unreadable file is kept as a copy.

        Returning {} on a failed read used to let the next save overwrite every setting (storage folder,
        Telegram, FFmpeg, auto mode) with an empty file. Now the damaged file is preserved before that can happen.
        """
        if not self.settings_path.exists():
            return {}
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                loaded = json.loads(self.settings_path.read_text(encoding="utf-8"))
                return loaded if isinstance(loaded, dict) else {}
            except OSError as exc:  # locked by another program on Windows: wait and try again
                last_error = exc
                time.sleep(0.05 * (attempt + 1))
            except ValueError as exc:  # damaged JSON: keep the damaged copy, do not silently drop it
                last_error = exc
                break
        try:
            backup = self.settings_path.with_name(f"settings.broken-{datetime.now():%Y%m%d-%H%M%S}.json")
            shutil.copy2(self.settings_path, backup)
            if last_error is not None:
                self.errors.record("настройки", f"settings.json не прочитан, копия сохранена: {backup.name} ({last_error})")
        except OSError:
            pass
        return {}

    def _update_app_settings(self, change: Callable[[dict], None]) -> dict:
        """Read-modify-write settings.json as one step, so two saves cannot overwrite each other."""
        with self._settings_lock:
            settings = self._load_app_settings()
            change(settings)
            self._write_app_settings(settings)
            return settings

    def saved_ffmpeg_path(self) -> str:
        return str(self._load_app_settings().get("ffmpeg_path") or "")

    def set_ffmpeg_path(self, path: str) -> dict:
        """Save the FFmpeg path chosen in the settings page; an empty value clears it."""
        path = str(path or "").strip().strip('"').strip()
        if path:
            candidate = Path(path).expanduser()
            if not candidate.is_file():
                raise ValueError(f"Файл не найден: {candidate}. Укажите полный путь к ffmpeg.exe, например C:\\ffmpeg\\bin\\ffmpeg.exe.")
            try:
                check_ffmpeg(str(candidate))
            except FFmpegError as exc:
                raise ValueError(f"Этот файл не подходит: {exc}") from exc
        self._update_app_settings(lambda settings: settings.__setitem__("ffmpeg_path", path))
        self.recheck_ffmpeg()
        return self._ffmpeg_status()

    def _projects_root_for(self, data_dir) -> Path:
        raw = str(data_dir or "").strip().strip('"').strip()
        if not raw:
            return self.workspace / "projects"
        return Path(raw).expanduser().resolve() / "projects"

    def data_dir_status(self) -> dict:
        raw = str(self._load_app_settings().get("data_dir") or "").strip()
        # "folder" is the one storage folder the user chose; projects live in its "projects" subfolder.
        return {"path": raw, "folder": str(self.projects_root.parent), "effective": str(self.projects_root)}

    def pick_storage_dir(self) -> dict:
        """Let the user pick the single storage folder with a folder dialog, then save and move projects there."""
        initial = str(self.projects_root.parent)
        chosen = choose_folder_dialog(initial)
        if not chosen:
            return {"cancelled": True, **self.data_dir_status()}
        return {"cancelled": False, **self.set_data_dir(chosen)}

    def _ensure_no_running_job(self, action: str) -> None:
        if self.jobs.is_running():
            raise ConflictError(f"Нельзя {action}: сначала дождитесь окончания текущей задачи или остановите её.")

    def set_data_dir(self, path: str) -> dict:
        """Move every project folder into a new data folder and keep working from there."""
        with self.media_operation_lock:
            self._ensure_no_running_job("менять папку данных")
            return self._set_data_dir(path)

    def _set_data_dir(self, path: str) -> dict:
        raw = str(path or "").strip().strip('"').strip()
        self._ensure_no_active_work()
        if raw:
            folder = Path(raw).expanduser()
            if folder.exists() and not folder.is_dir():
                raise ValueError(f"Это не папка: {folder}. Укажите папку, например D:\\FlowBatchData.")
            try:
                folder.mkdir(parents=True, exist_ok=True)
                probe = folder / ".flowbatch_write_test"
                probe.write_text("ok", encoding="utf-8")
                probe.unlink()
            except OSError as exc:
                raise ValueError(f"Папка недоступна для записи: {folder} ({exc}).") from exc
        target_root = self._projects_root_for(raw)
        moved: list[str] = []
        skipped: list[str] = []
        if target_root.resolve() != self.projects_root.resolve():
            target_root.mkdir(parents=True, exist_ok=True)
            if self.projects_root.is_dir():
                for folder in sorted(self.projects_root.iterdir(), key=lambda item: item.name.casefold()):
                    if not folder.is_dir() or folder.is_symlink():
                        continue
                    destination = target_root / folder.name
                    if destination.exists():
                        skipped.append(folder.name)
                        continue
                    shutil.move(str(folder), str(destination))
                    moved.append(folder.name)
            self._update_app_settings(lambda settings: settings.__setitem__("data_dir", raw))
            self.projects_root = target_root
            previous_slug = self.current_slug
            projects = self.project_list()
            current = next((item for item in projects if item["slug"] == previous_slug), None)
            if current is None and projects:
                current = projects[0]
            if current is not None:
                self._select_project(current["name"], slug_override=current["slug"])
            else:
                self._select_project("Мой проект")
            message = f"Папка данных: {self.projects_root}."
            if moved:
                message += f" Перенесено проектов: {len(moved)}."
            if skipped:
                message += f" Пропущено, уже есть в новой папке: {', '.join(skipped)}."
            self.jobs.log(message)
        return {**self.data_dir_status(), "moved": moved, "skipped": skipped}

    def render_work_dirs(self) -> tuple[Path | None, Path | None]:
        """Intermediate render files always live in the project folder (one storage folder for everything).

        A separate temporary folder used to exist; it is gone so that nothing is split across disks.
        (None, None) keeps the default layout: scene clips go next to the final video in the project's output folder.
        """
        return None, None

    def recheck_ffmpeg(self) -> None:
        with self.lock:
            self._ffmpeg_status_cache = None
            self._ffmpeg_checked_at = 0.0

    def _ffmpeg_status(self) -> dict:
        now = time.monotonic()
        with self.lock:
            if self._ffmpeg_status_cache is not None and now - self._ffmpeg_checked_at < 30:
                return dict(self._ffmpeg_status_cache)
        ffmpeg = find_ffmpeg(self.saved_ffmpeg_path() or None)
        status = {"available": bool(ffmpeg), "path": ffmpeg or ""}
        if ffmpeg:
            try:
                _, version = check_ffmpeg(ffmpeg)
                status.update({"version": version, "subtitles": True})
            except FFmpegError as exc:
                status.update({"error": str(exc), "subtitles": False})
        with self.lock:
            self._ffmpeg_status_cache = dict(status)
            self._ffmpeg_checked_at = now
        return status

    def state_snapshot(self) -> dict:
        with self.lock:
            project = {"name": self.current_name, "slug": self.current_slug, "assets_path": str(self.assets_dir.resolve())}
            project_dir = self.project_dir
            assets_dir = self.assets_dir
            output_dir = self.output_dir
            master_path = self.master_path

        flow_queue = self.flow_queue_snapshot()
        voice_queue = self.voice_queue_snapshot()
        scenes = []
        parse_error = ""
        has_native_ru = False
        native_languages: list[str] = []
        timeline_warnings: list[str] = []
        image_files = find_images(assets_dir)
        audio_files = find_audio_files(assets_dir)
        generated_image_root = assets_dir / "images_flow"
        generated_audio_root = assets_dir / "audio_ai_studio"
        generated_image_files = find_images(generated_image_root)
        generated_audio_files = find_audio_files(generated_audio_root)
        master_exists = master_path.is_file()
        if master_exists:
            try:
                _, parsed = load_master_prompt(master_path)
                native_languages = native_narration_languages(parsed)
                has_native_ru = "ru" in native_languages
                match_scene_images_from_paths(parsed, image_files)
                match_scene_audio_from_paths(parsed, audio_files)
                english_audio_paths = match_scene_audio_language_from_paths(parsed, audio_files, "en")
                russian_audio_paths = match_scene_audio_language_from_paths(parsed, audio_files, "ru")
                generated_english_audio_paths = match_scene_audio_language_from_paths(parsed, generated_audio_files, "en")
                generated_russian_audio_paths = match_scene_audio_language_from_paths(parsed, generated_audio_files, "ru")
                generated_image_numbers = {_number_from_name(path) for path in generated_image_files}
                translated_narrations = self._load_cached_translations(parsed, "ru")
                narration_by_language = {
                    code: self._load_cached_translations(parsed, code)
                    for code in VOICE_LANGUAGES
                    if is_translated(code) and (self.translation_cache_path(code).is_file() or code in native_languages)
                }
                audio_by_language = {code: match_scene_audio_language_from_paths(parsed, audio_files, code) for code in VOICE_LANGUAGES}
                generated_by_language = {code: match_scene_audio_language_from_paths(parsed, generated_audio_files, code) for code in VOICE_LANGUAGES}
                try:
                    plan = build_timeline_plan(parsed, 24)
                    timings = {item.scene.number: item for item in plan.scheduled}
                    total_duration = plan.duration_sec
                    timeline_warnings = plan.warnings
                except Exception as exc:
                    timings = {}
                    total_duration = None
                    parse_error = str(exc)
                for scene in parsed:
                    scheduled = timings.get(scene.number)
                    scenes.append({
                        "number": scene.number,
                        "start": scheduled.start_sec if scheduled else scene.start_sec,
                        "end": scheduled.end_sec if scheduled else scene.end_sec,
                        "duration": (scheduled.frames / 24) if scheduled else scene.resolved_duration,
                        "image": scene.image_path.name if scene.image_path else "",
                        "image_path": scene.image_path.relative_to(assets_dir).as_posix() if scene.image_path else "",
                        "image_generated": scene.number in generated_image_numbers,
                        "audio": scene.audio_path.name if scene.audio_path else "",
                        "audio_path": scene.audio_path.relative_to(assets_dir).as_posix() if scene.audio_path else "",
                        "audio_generated": scene.number in generated_english_audio_paths,
                        "audio_ru": russian_audio_paths.get(scene.number).relative_to(assets_dir).as_posix() if russian_audio_paths.get(scene.number) else "",
                        "audio_ru_generated": scene.number in generated_russian_audio_paths,
                        "narration": scene.narration,
                        "narration_ru": translated_narrations.get(scene.number, ""),
                        "prompt": _image_prompt(scene.prompt)[:500],
                        "narration_languages": {
                            code: values[scene.number] for code, values in narration_by_language.items() if scene.number in values
                        },
                        "audio_languages": {
                            code: {
                                "path": audio_by_language[code][scene.number].relative_to(assets_dir).as_posix(),
                                "generated": scene.number in generated_by_language[code],
                            }
                            for code in VOICE_LANGUAGES if code != "en" and scene.number in audio_by_language[code]
                        },
                        "warnings": scene.warnings,
                    })
            except Exception as exc:
                parse_error = str(exc)
                total_duration = None
        else:
            total_duration = None

        image_count = len(image_files)
        audio_count = len(audio_files)
        output_files: list[dict] = []
        if output_dir.is_dir():
            english_video = output_dir / "final_video.mp4"
            candidates = [english_video]
            for code in VOICE_LANGUAGES:
                if code == "en":
                    continue
                video = output_dir / f"final_video_{code}.mp4"
                if video.is_file() and (
                    not english_video.is_file() or video.stat().st_mtime_ns >= english_video.stat().st_mtime_ns
                ):
                    candidates.extend([video, output_dir / f"render_manifest_{code}.json"])
            candidates.extend([
                output_dir / "subtitles.ass",
                output_dir / "subtitles.srt",
                output_dir / "timeline.csv",
                output_dir / "render_manifest.json",
                output_dir / "Narration_joined.wav",
            ])
            for path in candidates:
                if path.is_file():
                    output_files.append({"name": path.name, "size": path.stat().st_size, "url": f"/api/file?name={quote(path.name)}"})
            scene_dir = output_dir / "scene_clips"
            if scene_dir.is_dir():
                clip_count = len(list(scene_dir.glob("Scene_*.mp4")))
                if clip_count:
                    output_files.append({"name": f"{clip_count} клипов сцен", "size": 0, "url": "", "count": clip_count})

        ffmpeg_status = {**self._ffmpeg_status(), "saved_path": self.saved_ffmpeg_path()}

        task = self.jobs.snapshot()
        auth_alive = bool(self.auth_thread and self.auth_thread.is_alive())
        return {
            "project": project,
            "projects": self.project_list(),
            "master": {
                "loaded": master_exists,
                "filename": (self.master_source_name or master_path.name) if master_exists else "",
                "error": parse_error,
                "warnings": timeline_warnings,
                "has_native_ru": has_native_ru,
                "native_languages": native_languages,
            },
            "scenes": scenes,
            "assets": {
                "path": str(assets_dir.resolve()),
                "image_files": image_count,
                "image_examples": [path.relative_to(assets_dir).as_posix() for path in image_files[:8]],
                "generated_images": len(generated_image_files),
                "generated_audio": len(generated_audio_files),
            },
            "summary": {
                "scenes": len(scenes),
                "images": image_count,
                "matched_images": sum(1 for scene in scenes if scene.get("image")),
                "audio": audio_count,
                "duration": total_duration,
                "output_files": len(output_files),
            },
            "outputs": output_files,
            "claude_export": claude_export_status(project_dir, project["name"]),
            "ffmpeg": ffmpeg_status,
            "auth": {"running": auth_alive, "service": self.auth_service},
            "flow_queue": flow_queue,
            "voice_queue": voice_queue,
            "local_voice": self.local_voice_snapshot(),
            "pipeline": self.pipeline.snapshot(),
            "telegram": self.telegram_status(),
            "data_dir": self.data_dir_status(),
            "timers": {
                "flow": flow_queue["timer"],
                "voice": voice_queue["timer"],
                "local": self.local_voice_timer_snapshot(),
                "montage": self.montage_timer_snapshot(),
            },
            "voice_models": [
                {"id": model_id, "label": label, "description": description, "default": model_id == VOICE_MODEL_ID}
                for model_id, label, description in VOICE_MODELS
            ],
            **task,
        }

    def _expire_flow_lease_locked(self, now: float) -> None:
        """Caller holds flow_lock. A tab that went silent loses its scene: it is retried once, then reported."""
        if self.flow_current is None or not self.flow_lease_id or now < self.flow_lease_expires:
            return
        item = dict(self.flow_current)
        number = int(item["number"])
        attempt = int(item.get("attempts", 0))
        message = "Вкладка Flow не ответила вовремя; аренда сцены истекла."
        self.flow_current = None
        self.flow_lease_id = None
        self.flow_lease_expires = 0.0
        if attempt < FLOW_AUTO_RETRY_LIMIT:
            retry_item = dict(item)
            retry_item["attempts"] = attempt + 1
            self.flow_pending.insert(0, retry_item)
            self.flow_retry_history.append({
                "number": number,
                "failed_attempt": attempt,
                "retry_attempt": attempt + 1,
                "status": "scheduled",
                "message": message,
            })
            self.flow_status = "running"
            self.jobs.log(f"Flow: аренда сцены {number:03d} истекла; сцена возвращена в начало очереди.")
        else:
            self.flow_errors.append({"number": number, "message": message, "attempts": attempt + 1})
            self.record_error("Google Flow", f"Фото сцены {number:03d} не создано: {message}")
            self.jobs.log(f"Flow: аренда сцены {number:03d} истекла, повторов больше нет.")

    def flow_queue_snapshot(self, touch_extension: bool = False) -> dict:
        now = time.monotonic()
        with self.flow_lock:
            if touch_extension:
                self.flow_last_seen = now
            self._expire_flow_lease_locked(now)
            total_images = len(self.flow_pending) + len(self.flow_completed) + len(self.flow_errors) + (1 if self.flow_current else 0)
            timer = self.flow_timer.observe(self.flow_status, len(self.flow_completed), total_images, now=now)
            return {
                "timer": timer,
                "status": self.flow_status,
                "pending": len(self.flow_pending),
                "current": self.flow_current.get("number") if self.flow_current else None,
                "current_attempt": int(self.flow_current.get("attempts", 0)) if self.flow_current else None,
                "completed": list(self.flow_completed),
                "errors": list(self.flow_errors),
                "retry_history": [dict(row) for row in self.flow_retry_history],
                "retry_after_seconds": self._retry_after_locked(now),
                "scene_pause_seconds": float(self.flow_scene_pause_seconds),
                "requeued": [dict(row) for row in self.flow_requeued],
                "extension_connected": bool(self.flow_last_seen and now - self.flow_last_seen < 8),
                "reference": self.flow_reference_snapshot(),
            }
        
    # ---- Google Flow Character Reference Lock (v1.16.6) ----

    def _flow_ref_meta_path(self) -> Path:
        return self.project_dir / "render_assets" / "flow_reference.json"

    def _normalize_character_tag(self, raw: object) -> str:
        text = str(raw or "").strip()
        if not text:
            return ""
        text = re.sub(r"\s+", "_", text.lstrip("@")).strip("_")
        if not text:
            return ""
        return f"@{text[:64]}"

    def _load_flow_ref_settings(self) -> dict:
        meta_path = self._flow_ref_meta_path()
        data = {}
        if meta_path.is_file():
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
        mode = str(data.get("mode") or "off").strip().lower()
        if mode not in {"off", "upload", "auto_first"}:
            mode = "off"
        tag = self._normalize_character_tag(data.get("character_tag"))
        return {"mode": mode, "character_tag": tag}

    def save_flow_ref_settings(self, options: dict | None = None) -> dict:
        opts = dict(options or {})
        current = self._load_flow_ref_settings()
        if "reference_mode" in opts or "mode" in opts:
            mode = str(opts.get("reference_mode") if "reference_mode" in opts else opts.get("mode") or "off").strip().lower()
            if mode not in {"off", "upload", "auto_first"}:
                raise ValueError("Режим фиксации персонажа должен быть off, upload или auto_first.")
            current["mode"] = mode
        if "character_tag" in opts:
            current["character_tag"] = self._normalize_character_tag(opts.get("character_tag"))
        meta_path = self._flow_ref_meta_path()
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
        return self.flow_reference_snapshot()

    def _find_flow_ref_file(self, prefix: str) -> Path | None:
        folder = self.project_dir / "render_assets"
        if not folder.is_dir():
            return None
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            candidate = folder / f"{prefix}{ext}"
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        return None

    def clear_flow_reference(self, which: str = "all") -> dict:
        folder = self.project_dir / "render_assets"
        if folder.is_dir():
            patterns = []
            if which in {"all", "upload"}:
                patterns.append("flow_character_ref_upload.*")
            if which in {"all", "auto"}:
                patterns.append("flow_character_ref_auto.*")
            for pat in patterns:
                for path in folder.glob(pat):
                    path.unlink(missing_ok=True)
        return self.flow_reference_snapshot()

    def _active_flow_ref_path(self, mode: str | None = None) -> Path | None:
        resolved_mode = mode or self._load_flow_ref_settings()["mode"]
        if resolved_mode == "upload":
            return self._find_flow_ref_file("flow_character_ref_upload")
        if resolved_mode == "auto_first":
            return self._find_flow_ref_file("flow_character_ref_auto")
        return None

    def flow_reference_snapshot(self) -> dict:
        cfg = self._load_flow_ref_settings()
        uploaded = self._find_flow_ref_file("flow_character_ref_upload")
        auto_file = self._find_flow_ref_file("flow_character_ref_auto")
        active = self._active_flow_ref_path(cfg["mode"])
        sha = ""
        mime = ""
        if active is not None and active.is_file():
            raw = active.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            ext = active.suffix.lower()
            mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
        return {
            "mode": cfg["mode"],
            "character_tag": cfg["character_tag"],
            "uploaded_filename": uploaded.name if uploaded else "",
            "auto_filename": auto_file.name if auto_file else "",
            "active_filename": active.name if active else "",
            "has_uploaded": uploaded is not None,
            "has_auto": auto_file is not None,
            "ready": active is not None,
            "sha256": sha,
            "mime": mime,
        }

    def flow_reference_payload(self) -> dict:
        snap = self.flow_reference_snapshot()
        active = self._active_flow_ref_path(snap["mode"])
        if active is None or not active.is_file():
            return {"ready": False, "mode": snap["mode"]}
        raw = active.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        ext = active.suffix.lower()
        mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
        return {
            "ready": True,
            "mode": snap["mode"],
            "filename": active.name,
            "mime": mime,
            "sha256": sha,
            "data_base64": base64.b64encode(raw).decode("ascii"),
        }

    def _apply_character_tag_to_prompt(self, prompt: str, tag: str) -> str:
        clean_prompt = str(prompt or "").strip()
        clean_tag = self._normalize_character_tag(tag)
        if not clean_tag or not clean_prompt:
            return clean_prompt
        if re.match(rf"^{re.escape(clean_tag)}\b", clean_prompt, flags=re.IGNORECASE):
            return clean_prompt
        return f"{clean_tag} {clean_prompt}"

    def start_flow_queue(self, options: dict | None = None) -> dict:
        with self.media_operation_lock:
            return self._start_flow_queue(options or {})

    def _start_flow_queue(self, options: dict | None = None) -> dict:
        opts = dict(options or {})
        raw_pause = opts.get("scene_pause_sec", self.flow_scene_pause_seconds)
        try:
            scene_pause = float(DEFAULT_FLOW_SCENE_PAUSE_SECONDS if raw_pause is None else raw_pause)
        except (TypeError, ValueError) as exc:
            raise ValueError("Пауза между сценами Flow должна быть числом от 0 до 30 секунд.") from exc
        if not math.isfinite(scene_pause) or not (0.0 <= scene_pause <= 30.0):
            raise ValueError("Пауза между сценами Flow должна быть от 0 до 30 секунд.")
        if "reference_mode" in opts or "character_tag" in opts:
            self.save_flow_ref_settings(opts)
        ref_cfg = self._load_flow_ref_settings()
        ref_mode = ref_cfg["mode"]
        char_tag = ref_cfg["character_tag"]
        if ref_mode == "upload" and self._active_flow_ref_path("upload") is None:
            raise ValueError("Выбран режим «Загрузить референс персонажа», но файл референса ещё не загружен.")
        if self.jobs.snapshot()["job"]["running"]:
            raise RuntimeError("Остановите текущую задачу перед запуском очереди Flow.")
        with self.voice_lock:
            if self.voice_status in {"queued", "running"} or self.voice_current is not None:
                raise RuntimeError("Сначала завершите или остановите очередь озвучки AI Studio.")
        if not self.master_path.is_file():
            raise ValueError("Сначала загрузите мастер-промпт TXT или DOCX.")
        raw_master, scenes = load_master_prompt(self.master_path)
        if not scenes:
            raise ValueError("В мастер-промпте нет сцен.")
        match_scene_images_from_paths(scenes, find_images(self.assets_dir))
        if ref_mode == "auto_first" and self._active_flow_ref_path("auto_first") is None:
            # If Scene 1 already has a local image on disk, reuse it automatically as the reference!
            first_existing = next((s.image_path for s in scenes if s.image_path and s.image_path.is_file()), None)
            if first_existing is not None:
                folder = self.project_dir / "render_assets"
                folder.mkdir(parents=True, exist_ok=True)
                ext = first_existing.suffix.lower() if first_existing.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} else ".png"
                shutil.copy2(first_existing, folder / f"flow_character_ref_auto{ext}")
                self.jobs.log(f"Flow: авто-референс персонажа взят из готового кадра {first_existing.name}.")
        missing = {f"{scene.number:03d}" for scene in scenes if scene.image_path is None}
        queued = []
        if ref_mode == "auto_first" and self._active_flow_ref_path("auto_first") is None:
            bible_prompt = _image_prompt(extract_character_design_bible_prompt(raw_master))
            if bible_prompt:
                queued.append({
                    "number": 0,
                    "prompt": self._apply_character_tag_to_prompt(bible_prompt, char_tag),
                    "is_character_reference": True,
                })
        for scene in scenes:
            if f"{scene.number:03d}" not in missing:
                continue
            prompt = _image_prompt(scene.prompt)
            if not prompt:
                raise ValueError(f"У сцены {scene.number:03d} пустой промпт для Flow.")
            queued.append({
                "number": scene.number,
                "prompt": self._apply_character_tag_to_prompt(prompt, char_tag),
            })
        if not queued:
            raise ValueError("Фото уже найдены для всех сцен. Очередь Flow не нужна.")
        if ref_mode == "auto_first" and self._active_flow_ref_path("auto_first") is None and not queued[0].get("is_character_reference"):
            self._flow_capture_first_number = int(queued[0]["number"])
        else:
            self._flow_capture_first_number = None
        with self.flow_lock:
            if self.flow_status in {"queued", "running"}:
                raise RuntimeError("Очередь Flow уже выполняется. Сначала остановите её.")
            self.flow_pending = list(queued)
            self.flow_current = None
            self.flow_lease_id = None
            self.flow_completed = []
            self.flow_errors = []
            self.flow_retry_history = []
            self.flow_reported_attempts = set()
            self.flow_requeued = []
            self.flow_pause_until = 0.0
            self.flow_scene_pause_seconds = scene_pause
            self.flow_status = "queued"
            self.flow_last_seen = 0.0
        pause_note = f" (пауза между сценами: {scene_pause:.1f} с)" if scene_pause > 0 else ""
        self.jobs.log(f"Очередь Flow подготовлена: {len(queued)} сцен без фото{pause_note}.")
        return self.flow_queue_snapshot()

    def next_flow_prompt(self) -> dict:
        with self.flow_lock:
            now = time.monotonic()
            self.flow_last_seen = now
            self._expire_flow_lease_locked(now)
            if self.flow_status == "stopped":
                return {"state": "stopped"}
            if self.flow_status not in {"queued", "running"}:
                return {"state": self.flow_status}
            if self.flow_current:
                return {
                    "state": "busy",
                    "number": self.flow_current["number"],
                    "attempts": int(self.flow_current.get("attempts", 0)),
                }
            if not self.flow_pending:
                self.flow_status = "done" if not self.flow_errors else "done_with_errors"
                return {"state": self.flow_status}
            if self.flow_pause_until > now:
                wait_pause = self.flow_pause_until - now
                return {
                    "state": "pacing",
                    "retry_after_seconds": max(1, int(wait_pause + 0.999)),
                    "next_number": int(self.flow_pending[0]["number"]),
                }
            ready = [index for index, row in enumerate(self.flow_pending) if float(row.get("ready_at", 0.0)) <= now]
            if not ready:
                # 1.15.54: each waiting scene has its own timer; the scenes that are ready go on meanwhile.
                soonest = min(self.flow_pending, key=lambda row: float(row.get("ready_at", 0.0)))
                wait = float(soonest.get("ready_at", 0.0)) - now
                return {
                    "state": "waiting",
                    "retry_after_seconds": max(1, int(wait + 0.999)),
                    "retry_number": int(soonest["number"]) if int(soonest.get("attempts", 0)) else None,
                }
            self.flow_current = self.flow_pending.pop(ready[0])
            self.flow_current.pop("ready_at", None)
            self.flow_status = "running"
            self.flow_lease_id = uuid.uuid4().hex
            self.flow_lease_expires = now + FLOW_LEASE_SECONDS
            lease_id = self.flow_lease_id
            item = dict(self.flow_current)
        attempt = int(item.get("attempts", 0))
        suffix = f" (повторная попытка {attempt}/{FLOW_AUTO_RETRY_LIMIT})" if attempt else ""
        ref_snap = self.flow_reference_snapshot()
        use_ref_lock = (
            ref_snap["mode"] in {"upload", "auto_first"}
            and ref_snap["ready"]
            and not item.get("is_character_reference")
            and int(item.get("number", -1)) != getattr(self, "_flow_capture_first_number", None)
        )
        if item.get("is_character_reference"):
            self.jobs.log(f"Flow: передаю портрет персонажа (CHARACTER DESIGN BIBLE){suffix} для авто-референса.")
        else:
            lock_note = " [Reference Lock]" if use_ref_lock else ""
            self.jobs.log(f"Flow: передаю промпт сцены {item['number']:03d}{lock_note}{suffix} в обычную вкладку Chrome.")
        payload = {"state": "prompt", **item, "lease_id": lease_id}
        if use_ref_lock:
            payload["reference_lock"] = {
                "enabled": True,
                "mode": ref_snap["mode"],
                "sha256": ref_snap["sha256"],
                "filename": ref_snap["active_filename"],
            }
        if attempt:
            payload["attempts"] = attempt
            payload["max_retries"] = FLOW_AUTO_RETRY_LIMIT
        return payload

    def save_flow_image(self, number: int, data: bytes, mime: str = "", lease_id: str = "") -> dict:
        number = int(number)
        if not 0 <= number <= 999999:
            raise ValueError("Некорректный номер сцены Flow.")
        image_bytes = bytes(data)
        if not image_bytes or len(image_bytes) > MAX_FLOW_IMAGE_BYTES:
            raise ValueError("Размер Flow-изображения должен быть больше нуля и не превышать 24 МиБ.")
        extension = _flow_image_extension(image_bytes, mime)

        with self.flow_lock:
            current = self.flow_current
            if self.flow_status == "stopped":
                # The user stopped the queue while Flow was still generating: the late picture is not saved.
                return {"number": number, "saved": None, "ignored": True}
            if self.flow_status != "running" or current is None or int(current["number"]) != number:
                raise ValueError("Сохранение не совпадает с текущей сценой очереди Flow.")
            if lease_id and lease_id != self.flow_lease_id:
                raise FlowLeaseError("Аренда сцены Flow истекла или передана другой вкладке; изображение не сохранено.")
            if number == 0 and current.get("is_character_reference"):
                ref_folder = self.project_dir / "render_assets"
                ref_folder.mkdir(parents=True, exist_ok=True)
                for old in ref_folder.glob("flow_character_ref_auto.*"):
                    old.unlink(missing_ok=True)
                ref_target = ref_folder / f"flow_character_ref_auto{extension}"
                ref_target.write_bytes(image_bytes)
                self.jobs.log(f"Flow: авто-референс персонажа (CHARACTER DESIGN BIBLE) сохранён как {ref_target.name}.")
                return {"number": 0, "saved": ref_target.name, "already_saved": False, "is_character_reference": True}
            if not self.master_path.is_file():
                raise ValueError("Мастер-промпт проекта не найден; изображение не сохранено.")
            _, scenes = load_master_prompt(self.master_path)
            scene = next((row for row in scenes if row.number == number), None)
            if scene is None:
                raise ValueError("Сцена не найдена в мастер-промпте текущего проекта.")
            match_scene_images_from_paths(scenes, find_images(self.assets_dir))
            if scene.image_path is not None:
                if scene.image_path.is_file() and scene.image_path.read_bytes() == image_bytes:
                    return {"number": number, "saved": scene.image_path.name, "already_saved": True}
                raise ValueError(f"Для сцены {number:03d} уже найден локальный файл; он не будет перезаписан.")

            target_dir = self.assets_dir / "images_flow"
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / f"{number:03d}{extension}"
            if target.exists():
                if target.is_file() and target.read_bytes() == image_bytes:
                    return {"number": number, "saved": target.name, "already_saved": True}
                raise ValueError(f"Файл {target.name} уже существует и не будет перезаписан.")
            temporary = target.with_name(f".{target.name}.{threading.get_ident()}.tmp")
            try:
                temporary.write_bytes(image_bytes)
                os.replace(temporary, target)
            except OSError as exc:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
                raise ValueError(f"Не удалось записать изображение Flow в проект: {exc}") from exc
            if (
                int(current.get("number", -1)) == getattr(self, "_flow_capture_first_number", None)
                or (
                    self._load_flow_ref_settings()["mode"] == "auto_first"
                    and self._active_flow_ref_path("auto_first") is None
                )
            ):
                ref_folder = self.project_dir / "render_assets"
                ref_folder.mkdir(parents=True, exist_ok=True)
                for old in ref_folder.glob("flow_character_ref_auto.*"):
                    old.unlink(missing_ok=True)
                ref_target = ref_folder / f"flow_character_ref_auto{extension}"
                shutil.copy2(target, ref_target)
                self.jobs.log(f"Flow: кадр сцены {number:03d} сохранён как авто-референс персонажа ({ref_target.name}).")

        self.jobs.log(f"Flow: изображение сцены {number:03d} сохранено как assets/images_flow/{target.name}.")
        return {"number": number, "saved": target.name, "already_saved": False}

    def report_flow_result(
        self,
        number: int,
        result: str,
        message: str = "",
        retryable: bool = False,
        attempt: int = 0,
        lease_id: str = "",
    ) -> dict:
        number = int(number)
        result = str(result or "").lower()
        if result not in {"done", "error", "stopped"}:
            raise ValueError("Неизвестный результат сцены Flow.")
        attempt = max(0, int(attempt or 0))
        message = str(message or "")[:500]
        retry_scheduled = False
        retry_after = 0
        requeued = False
        with self.flow_lock:
            current = self.flow_current
            report_key = (number, attempt, result)
            if lease_id and lease_id != self.flow_lease_id and report_key not in self.flow_reported_attempts:
                # The lease expired or passed to another tab: this answer must not change the queue.
                self.jobs.log(f"Flow: устаревший отчёт по сцене {number:03d} проигнорирован.")
                return {
                    "status": self.flow_status,
                    "pending": len(self.flow_pending),
                    "completed": len(self.flow_completed),
                    "errors": len(self.flow_errors),
                    "retry_scheduled": False,
                    "retry_after_seconds": 0,
                    "ignored": True,
                    "lease_expired": True,
                }
            if current is None or int(current["number"]) != number or int(current.get("attempts", 0)) != attempt:
                if report_key in self.flow_reported_attempts:
                    prior_retry = next(
                        (
                            row for row in reversed(self.flow_retry_history)
                            if int(row["number"]) == number and int(row["failed_attempt"]) == attempt
                        ),
                        None,
                    )
                    return {
                        "status": self.flow_status,
                        "pending": len(self.flow_pending),
                        "completed": len(self.flow_completed),
                        "errors": len(self.flow_errors),
                        "retry_scheduled": bool(prior_retry and prior_retry.get("status") == "scheduled"),
                        "retry_after_seconds": self._retry_after_locked(time.monotonic()),
                        "duplicate": True,
                    }
                if self.flow_status == "stopped":
                    # A late answer for a scene the user stopped: nothing to apply, and not an error.
                    return {
                        "status": self.flow_status,
                        "pending": len(self.flow_pending),
                        "completed": len(self.flow_completed),
                        "errors": len(self.flow_errors),
                        "retry_scheduled": False,
                        "retry_after_seconds": 0,
                        "ignored": True,
                    }
                raise ValueError("Сцена/попытка не совпадает с текущим элементом очереди Flow.")

            was_stopped = self.flow_status == "stopped"
            if result == "done":
                if number == 0 and current.get("is_character_reference"):
                    if self._active_flow_ref_path("auto_first") is None:
                        raise ValueError("Авто-референс персонажа ещё не сохранён в проект; шаг оставлен в очереди.")
                else:
                    if not self.master_path.is_file():
                        raise ValueError("Нельзя отметить Flow-сцену готовой без мастер-промпта проекта.")
                    _, scenes = load_master_prompt(self.master_path)
                    match_scene_images_from_paths(scenes, find_images(self.assets_dir))
                    scene = next((row for row in scenes if row.number == number), None)
                    if scene is None or scene.image_path is None or not scene.image_path.is_file():
                        raise ValueError("Изображение Flow ещё не сохранено в проект; сцена оставлена в очереди.")
                self.flow_completed.append(number)
                if attempt:
                    for row in reversed(self.flow_retry_history):
                        if int(row["number"]) == number and int(row["retry_attempt"]) == attempt:
                            row["status"] = "succeeded"
                            break
            elif result == "error":
                if retryable and attempt < FLOW_AUTO_RETRY_LIMIT and not was_stopped:
                    retry_item = dict(current)
                    retry_item["attempts"] = attempt + 1
                    retry_item["ready_at"] = time.monotonic() + FLOW_RETRY_DELAY_SECONDS
                    self.flow_pending.append(retry_item)
                    self.flow_retry_history.append({
                        "number": number,
                        "failed_attempt": attempt,
                        "retry_attempt": attempt + 1,
                        "status": "scheduled",
                        "message": message,
                    })
                    retry_scheduled = True
                    retry_after = FLOW_RETRY_DELAY_SECONDS
                elif retryable and not was_stopped and int(current.get("requeue_count", 0)) < FLOW_MAX_REQUEUE_PASSES:
                    # 1.15.54: the automatic retry failed too; the scene goes to the end of the queue (a safe resubmit).
                    self._requeue_locked(current, message)
                    retry_scheduled = True
                    retry_after = 0
                    requeued = True
                else:
                    self.flow_errors.append({
                        "number": number,
                        "message": message,
                        "attempts": attempt + 1,
                        "requeue_count": int(current.get("requeue_count", 0)),
                    })
                    self.record_error("Google Flow", f"Фото сцены {number:03d} не создано: {message}")
                    if attempt:
                        for row in reversed(self.flow_retry_history):
                            if int(row["number"]) == number and int(row["retry_attempt"]) == attempt:
                                row["status"] = "failed"
                                break
            self.flow_reported_attempts.add(report_key)
            self.flow_current = None
            self.flow_lease_id = None
            if was_stopped or result == "stopped":
                self.flow_pending.clear()
                self.flow_pause_until = 0.0
                self.flow_status = "stopped"
            elif self.flow_pending:
                self.flow_status = "running"
                if self.flow_scene_pause_seconds > 0:
                    self.flow_pause_until = time.monotonic() + float(self.flow_scene_pause_seconds)
            else:
                self.flow_status = "done_with_errors" if self.flow_errors else "done"
            snapshot = {
                "status": self.flow_status,
                "pending": len(self.flow_pending),
                "completed": len(self.flow_completed),
                "errors": len(self.flow_errors),
                "retry_scheduled": retry_scheduled,
                "retry_after_seconds": retry_after,
                "requeued": requeued,
            }
        if requeued:
            self.jobs.log(f"Flow: сцена {number:03d} перенесена в конец очереди. {message}".rstrip())
        elif retry_scheduled:
            self.jobs.log(
                f"Flow: сцена {number:03d} получила явную ошибку; продолжу очередь, повтор сцены будет в конце "
                f"после паузы {FLOW_RETRY_DELAY_SECONDS} с. {message}"
            )
        else:
            self.jobs.log(f"Flow: сцена {number:03d}, попытка {attempt + 1} — {result}." + (f" {message}" if message else ""))
        return snapshot

    def _retry_after_locked(self, now: float) -> int:
        waits = [float(row.get("ready_at", 0.0)) - now for row in self.flow_pending if float(row.get("ready_at", 0.0)) > now]
        return max(0, int(min(waits) + 0.999)) if waits else 0

    def _requeue_locked(self, item: dict, message: str) -> None:
        """Move a scene to the end of the queue as one more pass; its attempts start again."""
        passes = int(item.get("requeue_count", 0)) + 1
        row = dict(item)
        row["attempts"] = 0
        row["requeue_count"] = passes
        row["ready_at"] = time.monotonic()
        self.flow_pending.append(row)
        self.flow_requeued.append({"number": int(item["number"]), "requeue_count": passes, "message": str(message)[:200]})

    def requeue_flow_scene(self, number: int, lease_id: str = "", message: str = "") -> dict:
        """POST /api/flow/requeue: the extension gives up on the scene it holds; it goes to the end of the queue.

        After FLOW_MAX_REQUEUE_PASSES passes the scene is marked failed and the queue goes on without it.
        """
        number = int(number)
        message = str(message or "")[:500]
        with self.flow_lock:
            current = self.flow_current
            if lease_id and lease_id != self.flow_lease_id:
                return {"status": self.flow_status, "ignored": True, "lease_expired": True}
            if current is None or int(current["number"]) != number:
                raise ValueError("Сцена не совпадает с текущим элементом очереди Flow.")
            if int(current.get("requeue_count", 0)) >= FLOW_MAX_REQUEUE_PASSES:
                self.flow_errors.append({
                    "number": number,
                    "message": message or "Не создано после переносов в конец очереди.",
                    "attempts": int(current.get("attempts", 0)) + 1,
                    "requeue_count": int(current.get("requeue_count", 0)),
                    "status": "failed",
                })
                self.record_error("Google Flow", f"Фото сцены {number:03d} не создано после {FLOW_MAX_REQUEUE_PASSES} переносов.")
                requeued = False
            else:
                self._requeue_locked(current, message)
                requeued = True
            self.flow_current = None
            self.flow_lease_id = None
            if self.flow_pending:
                self.flow_status = "running"
            else:
                self.flow_status = "done_with_errors" if self.flow_errors else "done"
            snapshot = {
                "status": self.flow_status,
                "pending": len(self.flow_pending),
                "completed": len(self.flow_completed),
                "errors": len(self.flow_errors),
                "requeued": requeued,
                "requeue_count": int(current.get("requeue_count", 0)) + (1 if requeued else 0),
            }
        self.jobs.log(
            f"Flow: сцена {number:03d} перенесена в конец очереди." if requeued
            else f"Flow: сцена {number:03d} не создана после {FLOW_MAX_REQUEUE_PASSES} переносов — отмечена как failed."
        )
        return snapshot

    def retry_current_flow(self) -> dict:
        with self.flow_lock:
            if self.flow_current is None:
                raise ValueError("Нет активной сцены Flow для повтора.")
            self.flow_pending.insert(0, self.flow_current)
            number = self.flow_current["number"]
            self.flow_current = None
            self.flow_pause_until = 0.0
            self.flow_status = "queued"
            snapshot = {"status": self.flow_status, "pending": len(self.flow_pending)}
        self.jobs.log(f"Flow: сцена {number:03d} возвращена в начало очереди.")
        return snapshot

    def stop_flow_queue(self) -> dict:
        with self.flow_lock:
            self.flow_pending.clear()
            # The scene in progress is dropped, not held: it stays without a photo and is sent again on the next start.
            # Holding it blocked the voice queue and the automatic mode ("удерживаемая сцена") after every stop.
            self.flow_current = None
            self.flow_pause_until = 0.0
            self.flow_status = "stopped"
            snapshot = {"status": self.flow_status, "pending": 0}
        self.jobs.log("Очередь Flow остановлена пользователем.")
        return snapshot

    def log_flow_step(self, number: int | None, stage: str, message: str = "") -> dict:
        scene_part = f" [сцена {int(number):03d}]" if number else ""
        stage_part = str(stage or "step").strip()[:48]
        msg_part = str(message or "").strip()[:400]
        self.jobs.log(f"Flow{scene_part} ({stage_part}): {msg_part}" if msg_part else f"Flow{scene_part}: {stage_part}")
        return {"logged": True}

    def save_flow_diagnostic(
        self,
        number: int,
        stage: str,
        reason: str = "",
        screenshot_data_url: str = "",
        dom_summary: str = "",
        page_url: str = "",
    ) -> dict:
        """Save failure screenshot + HTML/DOM diagnostic snapshot into `<project>/flow_diagnostics/`."""
        scene_num = max(0, int(number or 0))
        safe_stage = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(stage or "failure"))[:32] or "failure"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        diag_dir = self.project_dir / "flow_diagnostics"
        diag_dir.mkdir(parents=True, exist_ok=True)
        saved_files: list[str] = []

        raw_shot = str(screenshot_data_url or "").strip()
        if raw_shot.startswith("data:image/") and ";base64," in raw_shot:
            header, b64 = raw_shot.split(";base64,", 1)
            ext = ".png" if "png" in header.lower() else ".jpg"
            try:
                shot_bytes = base64.b64decode(b64[:8 * 1024 * 1024], validate=False)
                if shot_bytes:
                    shot_path = diag_dir / f"scene_{scene_num:03d}_{safe_stage}_{stamp}{ext}"
                    shot_path.write_bytes(shot_bytes)
                    saved_files.append(shot_path.name)
            except Exception:
                pass

        if dom_summary or reason or page_url:
            html_path = diag_dir / f"scene_{scene_num:03d}_{safe_stage}_{stamp}.html"
            meta = (
                f"<!-- FlowBatch Diagnostic | scene={scene_num:03d} | stage={safe_stage} "
                f"| url={str(page_url)[:300]} | reason={str(reason)[:500]} -->\n"
            )
            html_path.write_text(meta + str(dom_summary or "")[:512_000], encoding="utf-8", errors="replace")
            saved_files.append(html_path.name)

        if saved_files:
            self.jobs.log(
                f"Flow [сцена {scene_num:03d}]: сохранена диагностика ({', '.join(saved_files)}) в flow_diagnostics/."
            )
        return {"saved": saved_files, "folder": str(diag_dir)}

    @staticmethod
    def _voice_task_key(number: int, language: str) -> str:
        return f"{int(number):03d}:{str(language or 'en').lower()}"

    @staticmethod
    def _voice_batch_public(item: dict, status: str = "pending") -> dict:
        numbers = [int(number) for number in item.get("scene_numbers", [])]
        return {
            "batch_id": str(item.get("batch_id") or ""),
            "language": str(item.get("language") or "en"),
            "language_label": str(item.get("language_label") or str(item.get("language") or "en").upper()),
            "start_number": int(item.get("start_number", item.get("number", 0))),
            "end_number": int(item.get("end_number", item.get("number", 0))),
            "scene_numbers": numbers,
            "scene_count": len(numbers),
            "range_label": _voice_batch_ranges(numbers),
            "status": status,
            "split_quality": str(item.get("split_quality") or ""),
        }

    def montage_timer_snapshot(self) -> dict:
        """Timer for FFmpeg assembly and Claude package export jobs; progress is the done/total measure."""
        job = self.jobs.snapshot()["job"]
        name = str(job.get("name") or "")
        if not name.startswith(("FFmpeg", "Claude")):
            return self.montage_timer.snapshot()
        status = {"running": "running", "done": "done", "stopped": "stopped", "error": "done_with_errors"}.get(str(job.get("status") or ""), "idle")
        progress = int(round(float(job.get("progress") or 0)))
        return self.montage_timer.observe(status, progress, 100, run_key=f"{name}|{job.get('started_at')}")

    def voice_queue_snapshot(self, touch_extension: bool = False) -> dict:
        now = time.monotonic()
        with self.voice_lock:
            if touch_extension:
                self.voice_last_seen = now
            current = self.voice_current or {}
            completed_batches = sum(1 for item in self.voice_batches if item.get("status") == "done")
            timer = self.voice_timer.observe(self.voice_status, len(self.voice_completed), self.voice_total, now=now)
            return {
                "timer": timer,
                "status": self.voice_status,
                "pending": len(self.voice_pending),
                "pending_tracks": sum(len(item.get("scene_numbers", [item.get("number")])) for item in self.voice_pending),
                "current": current.get("number"),
                "current_start": current.get("start_number", current.get("number")) if current else None,
                "current_end": current.get("end_number", current.get("number")) if current else None,
                "current_scene_numbers": list(current.get("scene_numbers") or ([current.get("number")] if current else [])),
                "live": self.voice_status in {"queued", "running", "error_hold"},
                "current_language": current.get("language", "en") if current else None,
                "current_batch_id": current.get("batch_id") if current else None,
                "current_scene_count": len(current.get("scene_numbers") or ([current.get("number")] if current else [])),
                "completed": list(self.voice_completed),
                "completed_batches": completed_batches,
                "errors": list(self.voice_errors),
                "total": self.voice_total,
                "total_tracks": self.voice_total,
                "total_requests": self.voice_request_total,
                "batches": [dict(item) for item in self.voice_batches],
                "skipped_zero_duration": list(self.voice_skipped_zero_duration),
                "skipped_scenes": self._voice_skipped_summary(),
                "skipped_existing": self.voice_skipped_existing,
                "voice_name": self.voice_name,
                "model": self.voice_model,
                "languages": list(self.voice_languages),
                "extension_connected": bool(self.voice_last_seen and now - self.voice_last_seen < 8),
            }

    def _voice_languages_from_options(self, options: dict) -> list[str]:
        if options.get("languages") is not None:
            return self._chosen_languages(options.get("languages"), "озвучки")
        # Older clients sent a single Russian checkbox.
        if bool(options.get("translate_to_russian", False)):
            return normalize_languages(["en", "ru"])
        return ["en"]

    @staticmethod
    def _chosen_languages(values, purpose: str) -> list[str]:
        languages = normalize_languages(values, include_source=False)
        if not languages:
            raise ValueError(f"Отметьте хотя бы один язык {purpose}. Английский необязателен.")
        return languages

    def _render_languages(self, options: dict) -> list[str]:
        if options.get("languages") is not None:
            return self._chosen_languages(options.get("languages"), "для видео")
        if bool(options.get("russian_version", False)):
            return normalize_languages(["en", "ru"])
        return ["en"]

    def _ensure_language_ready(
        self,
        code: str,
        *,
        scenes: list | None = None,
        use_ready_text: bool = False,
    ) -> None:
        if code == "en" or use_ready_text or is_language_installed(code):
            return
        if self._script_has_native_language(code, scenes):
            return
        raise ValueError(
            f"Пакет перевода для «{language_name(code)}» ещё не скачан. "
            "Нажмите «Скачать» рядом с этим языком в настройках озвучки или включите режим готового текста без перевода."
        )

    def voice_language_catalog(self) -> dict:
        with self.language_lock:
            jobs = {code: dict(job) for code, job in self.language_jobs.items()}
        native_codes = set(self._script_native_languages())
        rows = []
        for code, info in VOICE_LANGUAGES.items():
            job = jobs.get(code, {})
            is_native = code in native_codes
            if code == "en":
                state, installed = "builtin", True
            elif is_native and not is_language_installed(code):
                state, installed = "native", True
            else:
                installed = is_language_installed(code)
                if job.get("state") == "downloading":
                    state = "downloading"
                elif installed:
                    state = "installed"
                elif job.get("state") == "error":
                    state = "error"
                else:
                    state = "available"
            rows.append({
                "code": code,
                "name": info["name"],
                "size": info.get("size") or "",
                "installed": installed,
                "native": bool(is_native),
                "state": state,
                "error": str(job.get("error") or "") if state == "error" else "",
            })
        return {"status": "ok", "languages": rows, "native_languages": sorted(native_codes)}

    def start_language_install(self, code: str) -> dict:
        code = str(code or "").strip().lower()
        if code == "en":
            raise ValueError("Английский уже входит в программу и отдельно не скачивается.")
        if code not in VOICE_LANGUAGES:
            raise ValueError("Неизвестный язык озвучки.")
        if is_language_installed(code):
            return self.voice_language_catalog()
        # Fail the request itself (ok:false with the reason) instead of accepting it and erroring later.
        if not offline_translator_available():
            raise ValueError(
                "Офлайн-переводчик не установлен, поэтому пакет языка не скачать. "
                "Запустите FlowBatchStudio.exe, в трее выберите «Проверить и обновить зависимости» и повторите."
            )
        with self.language_lock:
            if self.language_jobs.get(code, {}).get("state") == "downloading":
                return self.voice_language_catalog()
            self.language_jobs[code] = {"state": "downloading", "error": ""}
        name = language_name(code)
        self.jobs.log(f"Скачиваю пакет перевода English → {name}. Нужно один раз для каждого языка.")

        def worker() -> None:
            try:
                install_language_package(code)
            except Exception as exc:
                message = str(exc) or "Не удалось скачать пакет перевода."
                with self.language_lock:
                    self.language_jobs[code] = {"state": "error", "error": message}
                self.jobs.log(f"Пакет «{name}» не скачан: {message}")
                return
            with self.language_lock:
                self.language_jobs[code] = {"state": "installed", "error": ""}
            self.jobs.log(f"Пакет «{name}» установлен. Язык доступен в озвучке.")

        threading.Thread(target=worker, name=f"argos-{code}", daemon=True).start()
        return self.voice_language_catalog()

    def word_align_models_dir(self) -> Path:
        # The model lives in the storage folder the user chose, next to projects and audio.
        return self.projects_root.parent / "models"

    def word_align_status(self) -> dict:
        info = word_align.status(self.word_align_models_dir())
        job = word_align.install_state()
        state = info["state"]
        if job.get("state") == "downloading":
            state = "downloading"
        elif job.get("state") == "error" and not info["installed"]:
            state = "error"
        return {
            "status": "ok",
            "state": state,
            "installed": info["installed"],
            "license": info["license"],
            "size": info["size"],
            "phase": str(job.get("phase") or ""),
            "progress": float(job.get("progress") or 0.0),
            "error": str(job.get("error") or "") if state == "error" else "",
        }

    def start_word_align_install(self) -> dict:
        models = self.word_align_models_dir()
        if not word_align.status(models)["installed"]:
            if word_align.start_install(models, log=self.jobs.log):
                self.jobs.log(
                    "Скачиваю выравнивание по тексту (модель около 1,2 ГБ, лицензия CC-BY-NC: "
                    "только некоммерческое использование). Это нужно один раз."
                )
        return self.word_align_status()

    def remove_word_align(self) -> dict:
        word_align.remove(self.word_align_models_dir())
        self.jobs.log("Выравнивание по тексту удалено. Субтитры снова выравниваются по паузам.")
        return self.word_align_status()

    def _prepare_voice_queue(self, options: dict | None = None, allow_empty: bool = False) -> dict:
        options = dict(options or {})
        voice_name = str(options.get("voice_name", "Charon")).strip()
        valid_voices = {name for name, _ in VOICE_OPTIONS}
        if voice_name not in valid_voices:
            raise ValueError("Выбран неизвестный голос Gemini TTS.")
        model = str(options.get("model") or VOICE_MODEL_ID).strip()
        if model not in VOICE_MODEL_IDS:
            raise ValueError("Выбрана неизвестная модель Gemini TTS. Выберите модель из списка FlowBatch.")
        direction = str(options.get("direction") or DEFAULT_VOICE_DIRECTION).strip()
        if len(direction) > 1200:
            raise ValueError("Инструкция для голоса слишком длинная (лимит 1200 символов).")
        use_ready_text = self._parse_use_ready_text(options)
        _, scenes = load_master_prompt(self.master_path)
        if not scenes:
            raise ValueError("В мастер-промпте нет сцен.")
        native_codes = native_narration_languages(scenes)
        if options.get("languages") is None and not options.get("translate_to_russian") and native_codes:
            # Auto-detect native narration languages (RU / NL / DE / etc.) when caller didn't explicitly pick languages:
            # if every narrated scene matches one of the native non-EN texts, select only `native_codes`; if bilingual with EN, include `"en"`.
            has_distinct_en = any(
                scene.narration.strip()
                and scene.narration.strip() not in {scene.native_narration(c) for c in native_codes if scene.native_narration(c)}
                for scene in scenes
            )
            languages = normalize_languages((["en"] + native_codes) if has_distinct_en else native_codes, include_source=False)
        else:
            languages = self._voice_languages_from_options(options)
        for code in languages:
            self._ensure_language_ready(code, scenes=scenes, use_ready_text=use_ready_text)
        master_stat = self.master_path.stat()
        # English keeps the seed it always had; other languages add their codes to the seed material.
        language_part = "0" if languages == ["en"] and not use_ready_text else "+".join(languages) + (":ready" if use_ready_text else "")
        seed_material = f"{self.current_slug}:{master_stat.st_size}:{master_stat.st_mtime_ns}:{voice_name}:{model}:{direction}:{language_part}"
        seed_base = int(hashlib.sha256(seed_material.encode("utf-8")).hexdigest()[:16], 16)
        batch_nonce = time.time_ns()

        audio_files = find_audio_files(self.assets_dir)
        audio_by_language = {code: match_scene_audio_language_from_paths(scenes, audio_files, code) for code in languages}
        eligible = []
        skipped_zero: list[int] = []
        for scene in scenes:
            if not scene.narration.strip():
                continue
            duration = scene.resolved_duration
            if duration is not None and duration <= 0:
                skipped_zero.append(scene.number)
                continue
            eligible.append(scene)

        missing_by_language = {
            code: {scene.number for scene in eligible if scene.number not in audio_by_language[code]}
            for code in languages
        }
        skipped_existing = sum(
            1 for code in languages for scene in eligible if scene.number not in missing_by_language[code]
        )
        if not any(missing_by_language.values()):
            if skipped_zero and not eligible:
                raise ValueError("Все narration относятся к сценам с нулевой длительностью.")
            if not allow_empty:
                raise ValueError("Для выбранных языков уже есть аудио; нечего добавлять в очередь.")
            # Planning (also used by the automatic mode after each step) reports "nothing to do" as data.

        translated: dict[str, dict[int, str]] = {}
        for code in languages:
            if code == "en":
                continue
            need = [scene for scene in eligible if scene.number in missing_by_language[code]]
            if need:
                if all(bool(s.native_narration(code) if hasattr(s, "native_narration") else getattr(s, f"narration_{code}", "").strip()) for s in need):
                    self.jobs.log(f"Озвучка {code.upper()}: обнаружен готовый текст ({language_name(code)}) в сценарии — этап машинного перевода пропущен.")
                elif use_ready_text:
                    self.jobs.log(f"Озвучка {language_name(code)}: включён режим «готовый текст без перевода» — автоперевод пропущен.")
                else:
                    self.jobs.log(f"Готовлю перевод narration EN → {language_name(code)} (локально, пакет уже установлен).")
                if use_ready_text:
                    translated[code] = self._ensure_translated_narrations(need, code, use_ready_text=True)
                else:
                    translated[code] = self._ensure_translated_narrations(need, code)
            else:
                translated[code] = {}

        per_scene: dict[int, dict] = {}
        group_candidates: list[dict] = []
        for scene in eligible:
            number = int(scene.number)
            if not any(number in missing_by_language[code] for code in languages):
                continue
            narration_en = clean_narration_for_tts(scene.narration.strip()) or scene.narration.strip()
            track_texts = {}
            group_metrics = []
            for code in languages:
                if number not in missing_by_language[code]:
                    continue
                if code == "en":
                    raw_narration = scene.narration.strip()
                else:
                    raw_narration = str(translated[code].get(number) or "").strip()
                    if not raw_narration:
                        raise TranslationError(f"Не найден перевод ({language_name(code)}) narration для сцены {number:03d}.")
                narration = clean_narration_for_tts(raw_narration)
                if not narration:
                    raise ValueError(f"После очистки технических ремарок в скобках текст озвучки сцены {number:03d} оказался пустым.")
                seed = f"{seed_base}:{number}:{code}"
                spoken_narration = normalize_text_for_tts(
                    narration,
                    language=code,
                    apply_uk_stress=(code == "uk"),
                ) or narration
                speech_text = (
                    spoken_narration
                    if model.startswith("gemini-3.8-")
                    else add_random_short_pause_cues(spoken_narration, seed=seed)
                )
                track_texts[code] = {
                    "number": number,
                    "narration": narration,
                    "source_narration": narration_en,
                    "speech_text": speech_text,
                    "duration": scene.resolved_duration,
                }
                metrics = _voice_text_metrics(narration)
                metrics["bytes"] = len(speech_text.encode("utf-8"))
                group_metrics.append(metrics)

            # Partition on the largest/lowest-density language version, so every language
            # receives the same scene ranges without exceeding any TTS budget.
            worst = {
                "bytes": max(metric["bytes"] for metric in group_metrics),
                "words": max(metric["words"] for metric in group_metrics),
                "seconds": max(metric["seconds"] for metric in group_metrics),
            }
            per_scene[number] = track_texts
            group_candidates.append({"number": number, "metrics": worst, "batch_text": narration_en})

        groups = _partition_voice_scene_groups(group_candidates)
        batches: list[dict] = []
        for group_index, group in enumerate(groups, start=1):
            group_numbers = [int(item["number"]) for item in group]
            for code in languages:
                track_scenes = [per_scene[number][code] for number in group_numbers if code in per_scene[number]]
                if not track_scenes:
                    continue
                scene_numbers = [int(item["number"]) for item in track_scenes]
                narration = "\n\n".join(str(item["narration"]).strip() for item in track_scenes)
                source_narration = "\n\n".join(str(item["source_narration"]).strip() for item in track_scenes)
                speech_text = "\n\n".join(str(item["speech_text"]).strip() for item in track_scenes)
                batch_id = f"{code}-{scene_numbers[0]:03d}-{scene_numbers[-1]:03d}-{group_index:03d}-{batch_nonce:x}"
                batches.append({
                    "batch_id": batch_id,
                    "number": scene_numbers[0],
                    "start_number": scene_numbers[0],
                    "end_number": scene_numbers[-1],
                    "scene_numbers": scene_numbers,
                    "scene_count": len(scene_numbers),
                    "range_label": _voice_batch_ranges(scene_numbers),
                    "language": code,
                    "language_label": code.upper(),
                    "narration": narration,
                    "source_narration": source_narration,
                    "speech_text": speech_text,
                    "scenes": track_scenes,
                    "direction": direction,
                    "voice_name": voice_name,
                    "model": model,
                    # 1.15.51: the partition parameters and the candidates it was built from
                    "batch_limits": voice_batch_limits(),
                    "batch_candidates": [
                        {"number": int(candidate["number"]), "metrics": dict(candidate["metrics"])}
                        for candidate in group_candidates
                    ],
                })

        if not batches and any(missing_by_language.values()):
            raise ValueError("Не удалось собрать безопасные группы narration для TTS.")
        # Keep the requests for each scene range adjacent, in the language order shown in the UI.
        order = {code: index for index, code in enumerate(languages)}
        batches.sort(key=lambda item: (item["start_number"], order[item["language"]]))

        audio_fingerprint = []
        for code in languages:
            for number, path in sorted(audio_by_language[code].items()):
                try:
                    stat = path.stat()
                    audio_fingerprint.append((code, int(number), path.relative_to(self.assets_dir).as_posix(), stat.st_size, stat.st_mtime_ns))
                except OSError:
                    audio_fingerprint.append((code, int(number), "missing"))
        token_payload = {
            "project": self.current_slug,
            "master": (master_stat.st_size, master_stat.st_mtime_ns),
            "audio": audio_fingerprint,
            "voice_name": voice_name,
            "model": model,
            "direction": direction,
            "languages": languages,
            "batches": [
                (item["language"], item["scene_numbers"], hashlib.sha256(item["narration"].encode("utf-8")).hexdigest())
                for item in batches
            ],
        }
        plan_token = hashlib.sha256(json.dumps(token_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        language_requests = {code: sum(1 for item in batches if item["language"] == code) for code in languages}
        total_tracks = sum(len(item["scene_numbers"]) for item in batches)
        return {
            "batches": batches,
            "tracks_total": total_tracks,
            "request_total": len(batches),
            "per_language_requests": language_requests,
            "skipped_zero_duration": skipped_zero,
            "skipped_existing": skipped_existing,
            "languages": languages,
            "voice_name": voice_name,
            "model": model,
            "direction": direction,
            "plan_token": plan_token,
        }

    # ---- Local voice-over (Piper): offline, no Google quota ----

    def local_tts_dir(self) -> Path:
        return chatterbox_engine.ENGINE_ROOT  # the program folder, not the data folder

    def local_voice_timer_snapshot(self) -> dict:
        """Time of local voice-over runs, shown in the same card as the AI Studio timer."""
        run = self.local_voice.snapshot()
        status = local_tts.local_voice_timer_status(run.get("state", "idle"))
        run_key = str(run.get("run_id") or "") or None
        return self.local_voice_timer.observe(status, run.get("done", 0), run.get("total", 0), run_key=run_key)

    def chatterbox_store(self) -> chatterbox_profiles.ProfileStore:
        return chatterbox_profiles.ProfileStore(self.local_tts_dir())

    def local_voice_snapshot(self) -> dict:
        profiles = self.chatterbox_store().list()
        native_codes = set(self._script_native_languages())
        languages = []
        for code in VOICE_LANGUAGES:
            if code not in chatterbox_profiles.CHATTERBOX_LANGUAGES:
                continue
            voices = [
                {"key": item["id"], "label": f"{item['name']} · {item['language_name']}"}
                for item in profiles
                if item.get("language") == code
            ]
            translated = is_translated(code)
            languages.append({
                "code": code,
                "name": language_name(code),
                "voices": voices,
                "default": voices[0]["key"] if voices else None,
                "translated": translated,
                "package_ready": (not translated) or is_language_installed(code) or (code in native_codes),
            })
        return {
            "engine": "chatterbox",
            "installed": chatterbox_engine.installed(self.workspace),
            "install": self.local_install.snapshot(),
            "catalog_ready": True,
            "languages": languages,
            "profiles": profiles,
            "chatterbox_languages": chatterbox_profiles.language_choices(),
            "unsupported_languages": chatterbox_profiles.unsupported_languages(),
            "edge_tts": self.edge_voice_snapshot(),
            "run": self.local_voice.snapshot(),
        }

    def edge_voice_snapshot(self) -> dict:
        native_codes = set(self._script_native_languages())
        rows = []
        for item in edge_tts_engine.catalog_by_language():
            code = item["code"]
            translated = is_translated(code)
            rows.append({
                **item,
                "translated": translated,
                "native": code in native_codes,
                "package_ready": (not translated) or is_language_installed(code) or (code in native_codes),
            })
        return {
            "available": edge_tts_engine.is_available(),
            "languages": rows,
            "run": self.local_voice.snapshot(),
        }

    def install_local_voice(self) -> dict:
        self.local_install.start(self.workspace)
        return {"status": "installing"}

    def create_chatterbox_profile(self, name: str, language: str, source: Path) -> dict:
        ffmpeg = find_ffmpeg(self.saved_ffmpeg_path() or None)
        if not ffmpeg:
            raise ValueError("Для подготовки записи нужен ffmpeg. Укажите его в настройках программы.")
        profile = self.chatterbox_store().create(
            name,
            language,
            source,
            lambda src, dst: chatterbox_profiles.convert_to_reference_wav(ffmpeg, src, dst),
        )
        self.jobs.log(f"Голос «{profile['name']}» ({profile['language_name']}) создан: {profile['seconds']} с.")
        return {"profile": profile}

    def delete_chatterbox_profile(self, profile_id: str) -> dict:
        self.chatterbox_store().delete(profile_id)
        return {"status": "deleted", "id": profile_id}

    def chatterbox_profile_audio(self, profile_id: str) -> dict:
        path = self.chatterbox_store().reference_path(profile_id)
        return {"audio": "data:audio/wav;base64," + base64.b64encode(path.read_bytes()).decode("ascii")}

    def _local_voice_problem(self, code: str, voice_key: str, *, use_ready_text: bool = False) -> str:
        """Why Chatterbox cannot voice this language right now, or '' when it can."""
        if code not in VOICE_LANGUAGES or code not in chatterbox_profiles.CHATTERBOX_LANGUAGES:
            return f"«{language_name(code)}» не озвучивается на этом компьютере. Уберите язык или озвучьте его в Google AI Studio."
        if not chatterbox_engine.installed(self.workspace):
            return "Сначала установите Chatterbox: кнопка «Установить Chatterbox»."
        profiles = {item["id"] for item in self.chatterbox_store().list() if item.get("language") == code}
        if voice_key not in profiles:
            return f"Для языка «{language_name(code)}» нет голоса. Создайте профиль голоса выше."
        if is_translated(code) and not use_ready_text and not is_language_installed(code):
            if self._script_has_native_language(code):
                return ""
            return f"Пакет перевода для «{language_name(code)}» ещё не скачан. Нажмите «Скачать» рядом с этим языком в настройках озвучки."
        return ""

    def _local_default_voice(self, code: str) -> str:
        profiles = sorted(item["id"] for item in self.chatterbox_store().list() if item.get("language") == code)
        return profiles[0] if profiles else ""

    def _local_voice_track(
        self,
        code: str,
        voice_key: str,
        session=None,
        only_numbers=None,
        *,
        use_ready_text: bool = False,
    ):
        """(build_items, load) for one language. Raises ValueError when Chatterbox cannot voice it.

        1.16.0: `only_numbers` limits the track to those scenes; only their missing narrations are translated.
        """
        problem = (
            self._local_voice_problem(code, voice_key, use_ready_text=True)
            if use_ready_text
            else self._local_voice_problem(code, voice_key)
        )
        if problem:
            raise ValueError(problem)
        if not self.master_path.is_file():
            raise ValueError("Сначала загрузите мастер-промпт.")
        reference = self.chatterbox_store().reference_path(voice_key)

        def build_items():
            _, scenes = load_master_prompt(self.master_path)
            if not scenes:
                raise ValueError("В мастер-промпте нет сцен.")
            scope = [scene for scene in scenes if only_numbers is None or int(scene.number) in only_numbers]
            audio_files = find_audio_files(self.assets_dir)
            existing = set(match_scene_audio_language_from_paths(scope, audio_files, code).keys())
            translated: dict[int, str] = {}
            if is_translated(code):
                need = [scene for scene in scope if scene.narration.strip() and scene.number not in existing]
                if need:
                    if all(bool(s.native_narration(code) if hasattr(s, "native_narration") else getattr(s, f"narration_{code}", "").strip()) for s in need):
                        self.local_voice.report(f"Использую готовый текст озвучки ({language_name(code)}) без перевода…")
                    elif use_ready_text:
                        self.local_voice.report("Использую готовый текст озвучки без перевода…")
                    else:
                        self.local_voice.report(f"Готовлю перевод narration → {language_name(code)}…")
                    translated = (
                        self._ensure_translated_narrations(need, code, use_ready_text=True)
                        if use_ready_text
                        else self._ensure_translated_narrations(need, code)
                    )

            def text_for(scene):
                if code == "en":
                    return scene.narration
                text = str(translated.get(scene.number) or "").strip()
                if scene.narration.strip() and scene.number not in existing and not text:
                    raise LocalVoiceError(f"Не найден перевод ({language_name(code)}) narration для сцены {scene.number:03d}.")
                return text

            items = local_tts.scene_items(scope, existing, self.assets_dir / "audio_ai_studio" / audio_folder(code), text_for)
            note = "" if items else "Все сцены этого языка уже озвучены."
            return items, note

        def load(_key):
            if session is not None:  # several languages in one run: one model for all of them
                return session.voice(code, reference)
            return chatterbox_engine.load_voice(self.workspace, code, reference, progress=self.local_voice.report)

        return build_items, load

    def _local_auto_plan(self, voice_options: dict) -> dict:
        """Automatic mode on this computer: languages that still need tracks, and the voice each one uses."""
        if not self.master_path.is_file():
            raise ValueError("Сначала загрузите мастер-промпт TXT или DOCX.")
        use_ready_text = self._parse_use_ready_text(voice_options)
        _, scenes = load_master_prompt(self.master_path)
        codes = self._voice_languages_from_options(voice_options)
        audio_files = find_audio_files(self.assets_dir)
        per_language: dict[str, int] = {}
        voices: dict[str, str] = {}
        problems: list[str] = []
        warnings: list[str] = []
        for code in codes:
            if code not in VOICE_LANGUAGES or code not in chatterbox_profiles.CHATTERBOX_LANGUAGES:
                # 1.15.54: an unsupported language does not stop the run: it is logged and the rest is voiced here.
                warnings.append(
                    f"«{language_name(code)}» не озвучивается на этом компьютере (Chatterbox): пропускаю; "
                    "озвучьте его через Google AI Studio."
                )
                continue
            existing = set(match_scene_audio_language_from_paths(scenes, audio_files, code).keys())
            items = local_tts.scene_items(
                scenes, existing, self.assets_dir / "audio_ai_studio" / audio_folder(code), lambda scene: scene.narration
            )
            if not items:
                continue
            voice_key = self._local_default_voice(code)
            problem = (
                self._local_voice_problem(code, voice_key, use_ready_text=True)
                if use_ready_text
                else self._local_voice_problem(code, voice_key)
            )
            if problem:
                problems.append(problem)
                continue
            per_language[code] = len(items)
            voices[code] = voice_key
        if problems:
            # Refused before anything starts: a half-finished run would leave gaps in the voice-over.
            raise ValueError(" ".join(dict.fromkeys(problems)))
        return {
            "languages": list(per_language),
            "tracks": sum(per_language.values()),
            "per_language": per_language,
            "voices": voices,
            "warnings": warnings,
            "use_ready_text": use_ready_text,
        }

    def _start_local_auto(self, voice_options: dict) -> bool:
        plan = self._local_auto_plan(voice_options)
        for warning in plan.get("warnings", []):
            self.jobs.log(f"Авто-режим, предупреждение: {warning}")
        if not plan["tracks"]:
            return False
        if self.local_voice.running():
            raise ValueError("Локальная озвучка уже идёт. Дождитесь её окончания или остановите её.")
        if self.voice_current is not None or self.voice_status in {"queued", "running"}:
            raise ValueError("Очередь AI Studio уже работает. Дождитесь её окончания или остановите её.")
        self._local_auto_stop.clear()
        self._local_auto = {"status": "running", "message": "", "reported": False}
        threading.Thread(target=self._run_local_auto, args=(plan,), name="local-voice-auto", daemon=True).start()
        return True

    def _run_local_auto(self, plan: dict) -> None:
        """One language after another; the model loads once per language, as in the manual mode."""
        for code in plan["languages"]:
            if self._local_auto_stop.is_set():
                self._local_auto["status"] = "stopped"
                return
            voice_key = plan["voices"][code]
            try:
                build_items, load = self._local_voice_track(
                    code, voice_key, use_ready_text=bool(plan.get("use_ready_text"))
                )
                self.local_voice.start(language=code, voice_key=voice_key, build_items=build_items, load=load)
            except Exception as exc:
                self._local_auto.update(status="error", message=str(exc))
                return
            while self.local_voice.running():
                time.sleep(0.5)
            state = self.local_voice.snapshot()
            if state.get("state") == "error":
                self._local_auto.update(status="error", message=str(state.get("error") or state.get("message") or "ошибка"))
                return
            if state.get("state") == "stopped" or self._local_auto_stop.is_set():
                self._local_auto["status"] = "stopped"
                return
        self._local_auto["status"] = "done"

    def start_local_voice(self, options: dict) -> dict:
        """Manual run: one or several languages (the same selection as AI Studio), a voice for each."""
        options = options or {}
        raw = options.get("languages")
        if raw is None:  # old clients send one language
            raw = [options.get("language") or "en"]
        codes = list(dict.fromkeys(str(code).strip().casefold() for code in raw if str(code).strip()))
        if not codes:
            raise ValueError("Отметьте хотя бы один язык озвучки.")
        chosen = dict(options.get("voices") or {})
        if self.voice_current is not None or self.voice_status in {"queued", "running"}:
            raise ValueError("Очередь AI Studio уже работает. Дождитесь её окончания или остановите её.")
        self._local_voice_cancel = threading.Event()
        session = chatterbox_engine.ChatterboxSession(self.workspace, progress=self.local_voice.report)
        session.cancel_event = self._local_voice_cancel
        tracks = []
        use_ready_text = self._parse_use_ready_text(options)
        for code in codes:
            voice_key = str(chosen.get(code) or (options.get("voice") if len(codes) == 1 else "") or "").strip()
            voice_key = voice_key or self._local_default_voice(code)
            build_items, load = self._local_voice_track(
                code, voice_key, session, use_ready_text=use_ready_text
            )  # refuses before anything starts
            tracks.append((code, voice_key, build_items, load))
        self.local_voice.start_tracks(tracks, close=session.unload)
        return {"status": "started", "languages": codes}

    def stop_local_voice(self) -> dict:
        cancel = getattr(self, "_local_voice_cancel", None)
        if cancel is not None:
            cancel.set()  # the next scene is not sent to the model
        self.local_voice.stop()
        return {"status": "stopping"}

    # ---- Edge-TTS voice-over (nl-NL / de-DE / ru-RU / en-US neural narrators without Google quota) ----

    def _edge_voice_problem(self, code: str, voice_id: str, *, use_ready_text: bool = False) -> str:
        if code not in VOICE_LANGUAGES:
            return f"Неизвестный язык озвучки: {code}."
        if not edge_tts_engine.is_available():
            return "Библиотека edge-tts не установлена. Выполните `pip install edge-tts` или перезапустите лаунчер."
        try:
            edge_tts_engine.validate_edge_voice(code, voice_id)
        except ValueError as exc:
            return str(exc)
        if not find_ffmpeg(self.saved_ffmpeg_path() or None):
            return "Для сохранения WAV-файлов Edge-TTS нужен FFmpeg. Скачайте его во вкладке «Загрузки»."
        if is_translated(code) and not use_ready_text and not is_language_installed(code):
            if self._script_has_native_language(code):
                return ""
            return f"Пакет перевода для «{language_name(code)}» ещё не скачан. Нажмите «Скачать» рядом с этим языком или используйте готовый текст."
        return ""

    def _edge_voice_track(
        self,
        code: str,
        voice_id: str,
        only_numbers=None,
        *,
        use_ready_text: bool = False,
        rate: str = "+0%",
    ):
        resolved_voice = edge_tts_engine.validate_edge_voice(code, voice_id)
        problem = self._edge_voice_problem(code, resolved_voice, use_ready_text=use_ready_text)
        if problem:
            raise ValueError(problem)
        if not self.master_path.is_file():
            raise ValueError("Сначала загрузите мастер-промпт.")
        ffmpeg_bin = find_ffmpeg(self.saved_ffmpeg_path() or None)

        def build_items():
            _, scenes = load_master_prompt(self.master_path)
            if not scenes:
                raise ValueError("В мастер-промпте нет сцен.")
            scope = [scene for scene in scenes if only_numbers is None or int(scene.number) in only_numbers]
            audio_files = find_audio_files(self.assets_dir)
            existing = set(match_scene_audio_language_from_paths(scope, audio_files, code).keys())
            translated: dict[int, str] = {}
            if is_translated(code):
                need = [scene for scene in scope if scene.narration.strip() and scene.number not in existing]
                if need:
                    if all(bool(s.native_narration(code) if hasattr(s, "native_narration") else getattr(s, f"narration_{code}", "").strip()) for s in need):
                        self.local_voice.report(f"Использую готовый текст озвучки ({language_name(code)}) без перевода…")
                    elif use_ready_text:
                        self.local_voice.report("Использую готовый текст озвучки без перевода…")
                    else:
                        self.local_voice.report(f"Готовлю перевод narration → {language_name(code)}…")
                    translated = (
                        self._ensure_translated_narrations(need, code, use_ready_text=True)
                        if use_ready_text
                        else self._ensure_translated_narrations(need, code)
                    )

            def text_for(scene):
                if code == "en":
                    return scene.narration
                text = str(translated.get(scene.number) or "").strip()
                if scene.narration.strip() and scene.number not in existing and not text:
                    raise LocalVoiceError(f"Не найден текст ({language_name(code)}) narration для сцены {scene.number:03d}.")
                return text

            items = local_tts.scene_items(scope, existing, self.assets_dir / "audio_ai_studio" / audio_folder(code), text_for)
            note = "" if items else "Все сцены этого языка уже озвучены."
            return items, note

        def load(_key):
            try:
                return edge_tts_engine.EdgeTtsSynthesizer(resolved_voice, ffmpeg_bin, rate=rate, language=code)
            except TypeError:
                return edge_tts_engine.EdgeTtsSynthesizer(resolved_voice, ffmpeg_bin, rate=rate)

        return build_items, load

    def _edge_auto_plan(self, voice_options: dict) -> dict:
        if not self.master_path.is_file():
            raise ValueError("Сначала загрузите мастер-промпт TXT или DOCX.")
        use_ready_text = self._parse_use_ready_text(voice_options)
        _, scenes = load_master_prompt(self.master_path)
        native_codes = native_narration_languages(scenes)
        if voice_options.get("languages") is None and native_codes:
            has_distinct_en = any(
                scene.narration.strip()
                and scene.narration.strip() not in {scene.native_narration(c) for c in native_codes if scene.native_narration(c)}
                for scene in scenes
            )
            codes = normalize_languages((["en"] + native_codes) if has_distinct_en else native_codes, include_source=False)
        else:
            codes = self._voice_languages_from_options(voice_options)
        chosen_voices = dict(voice_options.get("voices") or {})
        audio_files = find_audio_files(self.assets_dir)
        per_language: dict[str, int] = {}
        voices: dict[str, str] = {}
        problems: list[str] = []
        for code in codes:
            existing = set(match_scene_audio_language_from_paths(scenes, audio_files, code).keys())
            items = local_tts.scene_items(
                scenes, existing, self.assets_dir / "audio_ai_studio" / audio_folder(code), lambda scene: scene.narration
            )
            if not items:
                continue
            voice_id = str(chosen_voices.get(code) or edge_tts_engine.default_voice_for_language(code)).strip()
            problem = self._edge_voice_problem(code, voice_id, use_ready_text=use_ready_text)
            if problem:
                problems.append(problem)
                continue
            per_language[code] = len(items)
            voices[code] = voice_id
        if problems:
            raise ValueError(" ".join(dict.fromkeys(problems)))
        return {
            "languages": list(per_language),
            "tracks": sum(per_language.values()),
            "per_language": per_language,
            "voices": voices,
            "warnings": [],
            "use_ready_text": use_ready_text,
        }

    def _start_edge_auto(self, voice_options: dict) -> bool:
        plan = self._edge_auto_plan(voice_options)
        if not plan["tracks"]:
            return False
        if self.local_voice.running():
            raise ValueError("Озвучка уже идёт. Дождитесь её окончания или остановите её.")
        if self.voice_current is not None or self.voice_status in {"queued", "running"}:
            raise ValueError("Очередь AI Studio уже работает. Дождитесь её окончания или остановите её.")
        tracks = []
        for code in plan["languages"]:
            vid = plan["voices"][code]
            build_items, load = self._edge_voice_track(code, vid, use_ready_text=bool(plan.get("use_ready_text")))
            tracks.append((code, vid, build_items, load))
        self._local_auto_stop.clear()
        self._local_auto = {"status": "running", "message": "", "reported": False}
        self.local_voice.start_tracks(tracks)

        def watch_edge() -> None:
            while self.local_voice.running():
                if self._local_auto_stop.is_set():
                    self.local_voice.stop()
                time.sleep(0.5)
            snap = self.local_voice.snapshot()
            if snap.get("state") == "error":
                self._local_auto.update(status="error", message=str(snap.get("error") or snap.get("message") or "ошибка"))
            elif snap.get("state") == "stopped" or self._local_auto_stop.is_set():
                self._local_auto["status"] = "stopped"
            else:
                self._local_auto["status"] = "done"

        threading.Thread(target=watch_edge, name="edge-voice-auto", daemon=True).start()
        return True

    def start_edge_voice(self, options: dict) -> dict:
        options = options or {}
        use_ready_text = self._parse_use_ready_text(options)
        raw = options.get("languages")
        if raw is None:
            if self.master_path.is_file():
                _, parsed_scenes = load_master_prompt(self.master_path)
                native_codes = native_narration_languages(parsed_scenes)
            else:
                native_codes = []
            raw = native_codes if native_codes else [options.get("language") or "en"]
        codes = list(dict.fromkeys(str(code).strip().casefold() for code in raw if str(code).strip()))
        if not codes:
            raise ValueError("Отметьте хотя бы один язык озвучки.")
        chosen = dict(options.get("voices") or {})
        rate = str(options.get("rate") or "+0%").strip() or "+0%"
        if self.voice_current is not None or self.voice_status in {"queued", "running"}:
            raise ValueError("Очередь AI Studio уже работает. Дождитесь её окончания или остановите её.")
        tracks = []
        selected_voices: dict[str, str] = {}
        for code in codes:
            voice_id = str(chosen.get(code) or (options.get("voice") if len(codes) == 1 else "") or "").strip()
            voice_id = edge_tts_engine.validate_edge_voice(code, voice_id)
            build_items, load = self._edge_voice_track(code, voice_id, use_ready_text=use_ready_text, rate=rate)
            tracks.append((code, voice_id, build_items, load))
            selected_voices[code] = voice_id
        self.local_voice.start_tracks(tracks)
        return {"status": "started", "languages": codes, "voices": selected_voices}

    def app_update_status(self, refresh: bool = False) -> dict:
        """Newest release from update_repo, cached for 5 minutes (GitHub allows 60 anonymous requests an hour)."""
        repo = updater.configured_repo(self._load_app_settings())
        cached = getattr(self, "_update_cache", None)
        if not refresh and cached and cached[0] == repo and time.monotonic() - cached[1] < 300:
            return cached[2]
        result = updater.check_for_update(repo)
        result["installed"] = updater.installed_exe() is not None
        self._update_cache = (repo, time.monotonic(), result)
        return result

    def start_app_update(self) -> dict:
        installed = updater.installed_exe()
        if installed is None:
            raise ValueError("Обновление доступно только для программы, установленной через FlowBatchStudio.exe. "
                             "Скачайте новый FlowBatchStudio.exe и запустите его.")
        status = self.app_update_status(refresh=True)
        if status.get("error"):
            raise UpdateError(status["error"])
        if not status.get("available"):
            raise ValueError("Новой версии нет: программа уже актуальна.")
        release = updater.fetch_latest_release(status["repo"])
        new_exe = updater.download_update(release, updater.update_workdir() / updater.APP_EXE_NAME)
        self.shutdown_studio()
        updater.start_update_helper(new_exe, installed.parent)
        return {"version": release["version"]}

    def shutdown_blockers(self) -> list[str]:
        """Names of the active work that a shutdown would interrupt. Read-only: changes nothing."""
        names: list[str] = []
        if self.pipeline.snapshot().get("status") in {"running", "paused"}:
            names.append("автоматический режим")
        if self.jobs.is_running():
            names.append("рендер или сборка")
        if self.local_voice.running():
            names.append("локальная озвучка Chatterbox")
        with self.flow_lock:
            if self.flow_status == "running" or self.flow_current or self.flow_pending:
                names.append("очередь Google Flow")
        with self.voice_lock:
            if self.voice_status == "running" or self.voice_current or self.voice_pending:
                names.append("очередь Google AI Studio")
        return names

    def shutdown_studio(self, wait_seconds: float = 8.0) -> dict:
        """Stop everything the program runs (1.16.2). Each step is isolated: one failure does not skip the rest."""
        from . import process_registry

        report: dict[str, str] = {}

        def attempt(name: str, action: Callable[[], object]) -> None:
            try:
                action()
                report[name] = "ok"
            except Exception as exc:  # noqa: BLE001 - shutdown must go on whatever fails
                report[name] = f"ошибка: {exc}"

        attempt("pipeline", self.pipeline.stop)
        attempt("flow_queue", self.stop_flow_queue)
        attempt("voice_queue", self.stop_voice_queue)
        attempt("local_voice", self.stop_local_voice)
        attempt("render", self.jobs.stop)
        deadline = time.monotonic() + wait_seconds  # give the render and the current scene a moment to end
        while time.monotonic() < deadline and (self.jobs.is_running() or self.local_voice.running()):
            time.sleep(0.2)
        attempt("chatterbox", chatterbox_engine.close_live_workers)
        attempt("ffmpeg", process_registry.terminate_all)
        if self.telegram is not None:
            attempt("telegram", self.telegram.stop)
        return report

    def plan_voice_queue(self, options: dict | None = None, allow_empty: bool = False) -> dict:
        with self.media_operation_lock:
            plan = self._prepare_voice_queue(options, allow_empty=allow_empty)
        return {
            "status": "planned",
            "plan_token": plan["plan_token"],
            "total": plan["tracks_total"],
            "total_tracks": plan["tracks_total"],
            "total_requests": plan["request_total"],
            "request_total": plan["request_total"],
            "per_language_requests": dict(plan["per_language_requests"]),
            "batches": [self._voice_batch_public(item, "pending") for item in plan["batches"]],
            "skipped_zero_duration": list(plan["skipped_zero_duration"]),
            "skipped_existing": int(plan["skipped_existing"]),
            "languages": list(plan["languages"]),
            "voice_name": plan["voice_name"],
            "model": plan["model"],
        }

    def start_voice_queue(self, options: dict | None = None) -> dict:
        with self.media_operation_lock:
            options = dict(options or {})
            expected_token = str(options.pop("plan_token", "") or "")
            plan = self._prepare_voice_queue(options)
            if expected_token and expected_token != plan["plan_token"]:
                raise ValueError("План озвучки изменился после предпросмотра. Обновите очередь и подтвердите новые диапазоны сцен.")
            with self.voice_lock:
                if self.voice_status in {"queued", "running"} or self.voice_current is not None:
                    raise RuntimeError("Есть удержанная группа сцен, запуск новой очереди заблокирован. "
                                         "Нажмите «Продолжить», если аудио уже готово в AI Studio, или «Повторить группу» "
                                         "(повтор отправит один новый запрос). Затем запустите озвучку снова.")
                self.voice_pending = list(plan["batches"])
                self.voice_current = None
                self.voice_completed = []
                self.voice_errors = []
                self.voice_batches = [self._voice_batch_public(item, "pending") for item in plan["batches"]]
                self.voice_status = "queued"
                self.voice_last_seen = 0.0
                self.voice_total = int(plan["tracks_total"])
                self.voice_request_total = int(plan["request_total"])
                self.voice_skipped_zero_duration = list(plan["skipped_zero_duration"])
                self.voice_skipped_existing = int(plan["skipped_existing"])
                self.voice_name = plan["voice_name"]
                self.voice_direction = plan["direction"]
                self.voice_model = plan["model"]
                self.voice_models_used = [plan["model"]]
                self.voice_languages = list(plan["languages"])
                self._persist_voice_hold()
        model_label = next((label for model_id, label, _ in VOICE_MODELS if model_id == plan["model"]), plan["model"])
        languages_label = " + ".join(code.upper() for code in plan["languages"])
        per_language = " · ".join(f"{language.upper()}: {count}" for language, count in plan["per_language_requests"].items())
        self.jobs.log(
            f"Очередь озвучки AI Studio подготовлена: {plan['request_total']} запросов ({per_language}) · "
            f"{plan['tracks_total']} сценовых дорожек · языки {languages_label}, голос {plan['voice_name']}, модель {model_label}."
        )
        return self.voice_queue_snapshot()

    def _next_voice_model(self, current: str) -> str | None:
        """The next TTS model after `current` in the list that this queue run has not tried yet."""
        order = [model_id for model_id, _, _ in VOICE_MODELS]
        start = order.index(current) + 1 if current in order else 0
        for step in range(len(order)):
            candidate = order[(start + step) % len(order)]
            if candidate not in self.voice_models_used:
                return candidate
        return None

    def _set_voice_batch_status(self, batch_id: str, status: str, *, split_quality: str = "") -> None:
        for row in self.voice_batches:
            if row.get("batch_id") == batch_id:
                row["status"] = status
                if split_quality:
                    row["split_quality"] = split_quality
                return

    def next_voice_item(self) -> dict:
        with self.voice_lock:
            self.voice_last_seen = time.monotonic()
            if self.voice_status == "stopped":
                return {"state": "stopped"}
            if self.voice_status not in {"queued", "running"}:
                return {"state": self.voice_status}
            if self.voice_current:
                return {
                    "state": "busy",
                    "number": self.voice_current["number"],
                    "start_number": self.voice_current.get("start_number", self.voice_current["number"]),
                    "end_number": self.voice_current.get("end_number", self.voice_current["number"]),
                    "scene_numbers": list(self.voice_current.get("scene_numbers") or [self.voice_current["number"]]),
                    "language": self.voice_current.get("language", "en"),
                }
            if not self.voice_pending:
                self.voice_status = "done" if not self.voice_errors else "done_with_errors"
                return {"state": self.voice_status}
            self.voice_current = self.voice_pending.pop(0)
            self.voice_status = "running"
            self._set_voice_batch_status(self.voice_current.get("batch_id", ""), "running")
            self._persist_voice_hold()
            item = dict(self.voice_current)
        self.jobs.log(
            f"AI Studio: передаю narration сцен {item['range_label']} ({item.get('language', 'en').upper()}), "
            f"{item['scene_count']} сцен · голос {item['voice_name']}."
        )
        return {"state": "prompt", **item}

    def report_voice_result(
        self,
        number: int,
        result: str,
        *,
        language: str = "en",
        audio_base64: str = "",
        mime: str = "audio/wav",
        ext: str = "wav",
        message: str = "",
    ) -> dict:
        result = str(result or "").lower()
        language = str(language or "en").lower()
        if language not in known_codes():
            raise ValueError("Неизвестный язык дорожки озвучки.")
        if result not in {"done", "error", "stopped"}:
            raise ValueError("Неизвестный результат задачи озвучки.")
        with self.voice_lock:
            current = self.voice_current
            current_key = self._voice_task_key(current["number"], current.get("language", "en")) if current else ""
            expected_key = self._voice_task_key(number, language)
            if current and current.get("batch_id") and current_key == expected_key:
                batch_id = str(current["batch_id"])
                if result == "done":
                    message = "Эта очередь содержит группу сцен, но текущая Chrome-версия не передала разделённые WAV-файлы. Обновите расширение; аудио не сохранено как одна сцена."
                    result = "error"
                error_row = {
                    "number": int(current.get("start_number", current.get("number", 0))),
                    "start_number": int(current.get("start_number", current.get("number", 0))),
                    "end_number": int(current.get("end_number", current.get("number", 0))),
                    "scene_numbers": list(current.get("scene_numbers") or [current.get("number")]),
                    "batch_id": batch_id,
                    "language": language,
                    "message": str(message)[:500],
                }
                self.voice_errors = [row for row in self.voice_errors if row.get("batch_id") != batch_id]
                self.voice_errors.append(error_row)
                self._set_voice_batch_status(batch_id, "error_hold")
                self.voice_status = "error_hold"
                self._persist_voice_hold()
                self.record_error("AI Studio", f"Группа сцен {_voice_batch_ranges(list(current.get('scene_numbers') or []))} ({language.upper()}): {error_row['message']}")
                return self.voice_queue_snapshot()
            if current is None or current_key != expected_key:
                if result == "done" and self._voice_task_key(number, language) in self.voice_completed:
                    return self.voice_queue_snapshot()
                raise ValueError("Сцена или язык не совпадает с текущим элементом очереди озвучки.")
            item = dict(current)

        saved_name = ""
        if result == "done":
            if not audio_base64:
                raise ValueError("AI Studio не вернула аудиоданные.")
            try:
                audio = base64.b64decode(audio_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("Получены некорректные base64-данные аудио.") from exc
            if not audio:
                raise ValueError("AI Studio вернула пустой аудиофайл.")
            mime = str(mime or "").split(";", 1)[0].strip().lower()
            ext = re.sub(r"[^a-z0-9]", "", str(ext or "wav").lower())
            mime_ext = {
                "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav",
                "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/ogg": "ogg",
                "audio/flac": "flac", "audio/x-flac": "flac", "audio/aac": "aac",
                "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/webm": "webm",
                "video/webm": "webm", "audio/opus": "opus",
            }
            if ext not in {"wav", "mp3", "m4a", "aac", "ogg", "flac", "opus", "webm"}:
                ext = mime_ext.get(mime, "wav")
            if not (mime.startswith("audio/") or mime == "video/webm" or audio[:4] in {b"RIFF", b"OggS", b"fLaC"} or audio[:3] == b"ID3"):
                raise ValueError("Полученный файл не распознан как аудио.")
            relative = Path("audio_ai_studio") / audio_folder(language) / f"{int(number):03d}.{ext}"
            target = self.assets_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f".{target.name}.{threading.get_ident()}.tmp")
            temporary.write_bytes(audio)
            os.replace(temporary, target)
            saved_name = relative.as_posix()

        with self.voice_lock:
            current = self.voice_current
            current_key = self._voice_task_key(current["number"], current.get("language", "en")) if current else ""
            if current is None or current_key != self._voice_task_key(number, language):
                raise ValueError("Текущая сцена изменилась во время сохранения аудио.")
            was_stopped = self.voice_status == "stopped"
            if result == "done":
                if key := self._voice_task_key(number, language):
                    if key not in self.voice_completed:
                        self.voice_completed.append(key)
                self.voice_current = None
                if was_stopped:
                    self.voice_pending.clear()
                    self.voice_status = "stopped"
                elif self.voice_pending:
                    self.voice_status = "running"
                else:
                    self.voice_status = "done_with_errors" if self.voice_errors else "done"
            elif result == "error":
                if not any(self._voice_task_key(row.get("number", -1), row.get("language", "en")) == self._voice_task_key(number, language) for row in self.voice_errors):
                    self.voice_errors.append({"number": int(number), "language": language, "message": str(message)[:500]})
                self.record_error("AI Studio", f"Сцена {int(number):03d} ({language.upper()}): {str(message)[:500]}")
                self.voice_status = "error_hold"
            else:
                self.voice_pending.clear()
                self.voice_status = "stopped"
            self._persist_voice_hold()
            snapshot = self.voice_queue_snapshot()
        self.jobs.log(
            f"AI Studio: сцена {int(number):03d} ({language.upper()}) — {result}."
            + (f" Сохранено {saved_name}." if saved_name else "")
            + (f" {message}" if message else "")
        )
        return {**snapshot, "saved": saved_name}

    def report_voice_batch_result(
        self,
        batch_id: str,
        result: str,
        *,
        language: str = "en",
        segments: list[dict] | None = None,
        message: str = "",
        split_quality: str = "",
    ) -> dict:
        with self.media_operation_lock:
            return self._report_voice_batch_result(
                batch_id, result, language=language, segments=segments, message=message, split_quality=split_quality
            )

    def _report_voice_batch_result(
        self,
        batch_id: str,
        result: str,
        *,
        language: str = "en",
        segments: list[dict] | None = None,
        message: str = "",
        split_quality: str = "",
    ) -> dict:
        result = str(result or "").lower()
        language = str(language or "en").lower()
        batch_id = str(batch_id or "")
        if not batch_id:
            raise ValueError("В отчёте о TTS-результате отсутствует идентификатор группы.")
        if language not in known_codes():
            raise ValueError("Неизвестный язык дорожки озвучки.")
        if result not in {"done", "error", "stopped", "quota"}:
            raise ValueError("Неизвестный результат задачи озвучки.")
        with self.voice_lock:
            current = self.voice_current
            if current is None or str(current.get("batch_id") or "") != batch_id or str(current.get("language") or "en").lower() != language:
                completed_batch = next((row for row in self.voice_batches if row.get("batch_id") == batch_id and row.get("status") == "done"), None)
                if result == "done" and completed_batch:
                    return self.voice_queue_snapshot()
                stopped_batch = next((row for row in self.voice_batches if row.get("batch_id") == batch_id and row.get("status") == "stopped"), None)
                if stopped_batch is not None:
                    return self.voice_queue_snapshot()  # the user stopped this group; its late answer is not applied
                raise ValueError("Группа сцен или язык не совпадает с текущим запросом AI Studio.")
            item = dict(current)
        expected_numbers = [int(number) for number in item.get("scene_numbers", [item.get("number", 0)])]
        saved_names: list[str] = []
        quality = str(split_quality or "approximate")[:32]

        if result == "done":
            if not isinstance(segments, list) or len(segments) != len(expected_numbers):
                raise ValueError(f"Нужен ровно один разделённый WAV для каждой из {len(expected_numbers)} сцен группы.")
            by_number = {}
            decoded = {}
            total_bytes = 0
            for segment in segments:
                if not isinstance(segment, dict):
                    raise ValueError("Некорректный объект аудиосегмента.")
                try:
                    number = int(segment.get("number", 0))
                except (TypeError, ValueError) as exc:
                    raise ValueError("В аудиосегменте отсутствует номер сцены.") from exc
                if number in by_number:
                    raise ValueError("В группе есть повторяющийся номер сцены.")
                encoded = str(segment.get("audio_base64") or "")
                if not encoded:
                    raise ValueError(f"Для сцены {number:03d} не переданы аудиоданные.")
                try:
                    data = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise ValueError(f"Для сцены {number:03d} получены некорректные base64-данные.") from exc
                if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
                    raise ValueError(f"Сегмент сцены {number:03d} не является корректным WAV-файлом.")
                total_bytes += len(data)
                if total_bytes > 48 * 1024 * 1024:
                    raise ValueError("Суммарный размер разделённых WAV группы превышает безопасный лимит 48 МБ.")
                by_number[number] = segment
                decoded[number] = data
            if set(by_number) != set(expected_numbers):
                missing = sorted(set(expected_numbers) - set(by_number))
                extra = sorted(set(by_number) - set(expected_numbers))
                details = []
                if missing:
                    details.append("нет сцен " + _voice_batch_ranges(missing))
                if extra:
                    details.append("лишние сцены " + _voice_batch_ranges(extra))
                raise ValueError("Список WAV-сегментов не совпадает с диапазоном запроса: " + "; ".join(details))

            target_root = self.assets_dir / "audio_ai_studio" / audio_folder(language)
            target_root.mkdir(parents=True, exist_ok=True)
            staged: list[tuple[Path, Path, str]] = []
            try:
                for index, number in enumerate(expected_numbers):
                    target = target_root / f"{number:03d}.wav"
                    if target.exists():
                        raise ValueError(f"Файл {target.name} уже появился во время генерации; он не будет перезаписан.")
                    temporary = target.with_name(f".{target.name}.{threading.get_ident()}.{index}.tmp")
                    temporary.write_bytes(decoded[number])
                    relative = target.relative_to(self.assets_dir).as_posix()
                    staged.append((temporary, target, relative))
                # Recheck before the atomic per-file renames; never overwrite a manual upload.
                for _, target, _ in staged:
                    if target.exists():
                        raise ValueError(f"Файл {target.name} уже появился во время сохранения; он не будет перезаписан.")
                for temporary, target, relative in staged:
                    os.replace(temporary, target)
                    saved_names.append(relative)
            except Exception:
                for temporary, _, _ in staged:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

        with self.voice_lock:
            current = self.voice_current
            if current is None or str(current.get("batch_id") or "") != batch_id:
                raise ValueError("Текущая группа изменилась во время сохранения WAV-файлов.")
            was_stopped = self.voice_status == "stopped"
            switched_from = None
            next_model = None
            quota_hold = False
            if result == "quota":
                # The refusal came before any audio was made, so the same group can run on another model.
                next_model = None if was_stopped else self._next_voice_model(str(self.voice_model or VOICE_MODEL_ID))
                if next_model is None:
                    result = "error"
                    quota_hold = True
                    message = f"{message} Все доступные модели озвучки уже использованы или исчерпаны; группа удержана."
                else:
                    switched_from = str(self.voice_model or VOICE_MODEL_ID)
            if result == "quota":
                self.voice_current = None
                self._set_voice_batch_status(batch_id, "pending")
                self.voice_pending.insert(0, {**current, "model": next_model})
                for pending in self.voice_pending:
                    pending["model"] = next_model
                self.voice_model = next_model
                self.voice_models_used.append(next_model)
                self.voice_status = "running"
            elif result == "done":
                for number in expected_numbers:
                    key = self._voice_task_key(number, language)
                    if key not in self.voice_completed:
                        self.voice_completed.append(key)
                self._set_voice_batch_status(batch_id, "done", split_quality=quality)
                self.voice_current = None
                if was_stopped:
                    self.voice_pending.clear()
                    self.voice_status = "stopped"
                elif self.voice_pending:
                    self.voice_status = "running"
                else:
                    self.voice_status = "done_with_errors" if self.voice_errors else "done"
            elif result == "error":
                error_row = {
                    "number": int(item.get("start_number", item.get("number", 0))),
                    "start_number": int(item.get("start_number", item.get("number", 0))),
                    "end_number": int(item.get("end_number", item.get("number", 0))),
                    "scene_numbers": list(expected_numbers),
                    "batch_id": batch_id,
                    "language": language,
                    "message": str(message)[:500],
                    "hold_state": "quota_hold" if quota_hold else "error_hold",
                }
                self.voice_errors = [row for row in self.voice_errors if row.get("batch_id") != batch_id]
                self.voice_errors.append(error_row)
                self._set_voice_batch_status(batch_id, "error_hold")
                self.voice_status = "error_hold"
                self.record_error("AI Studio", f"Группа сцен {_voice_batch_ranges(expected_numbers)} ({language.upper()}): {error_row['message']}")
            else:
                self.voice_pending.clear()
                self._set_voice_batch_status(batch_id, "stopped")
                self.voice_status = "stopped"
            self._persist_voice_hold()
            snapshot = self.voice_queue_snapshot()
        ranges = _voice_batch_ranges(expected_numbers)
        if quota_hold:
            self._start_quota_alert(batch_id, ranges, language)
        if switched_from is not None:
            old_label = next((label for model_id, label, _ in VOICE_MODELS if model_id == switched_from), switched_from)
            new_label = next((label for model_id, label, _ in VOICE_MODELS if model_id == next_model), next_model)
            self.jobs.log(
                f"AI Studio: лимит модели {old_label} для группы сцен {ranges} ({language.upper()}). "
                f"Группа возвращена в начало очереди; продолжаю на {new_label}."
            )
            return {**snapshot, "saved": [], "batch_id": batch_id, "model_switched": True}
        self.jobs.log(
            f"AI Studio: группа сцен {ranges} ({language.upper()}) — {result}."
            + (f" Сохранено файлов: {len(saved_names)} · разделение {quality}." if saved_names else "")
            + (f" {message}" if message else "")
        )
        return {**snapshot, "saved": saved_names, "batch_id": batch_id}

    def requeue_voice_batch(self, batch_id: str, language: str = "en", message: str = "") -> dict:
        """POST /api/voice/requeue: the extension gave up on this group after its one automatic retry.

        The group goes to the end of the queue as one more pass. After VOICE_MAX_REQUEUE_PASSES passes it is
        held for the user as an error, like any other failed group.
        """
        batch_id = str(batch_id or "")
        language = str(language or "en").lower()
        message = str(message or "")[:500]
        if not batch_id:
            raise ValueError("В запросе переноса нет идентификатора группы озвучки.")
        with self.voice_lock:
            current = self.voice_current
            if current is None or str(current.get("batch_id") or "") != batch_id:
                return {**self.voice_queue_snapshot(), "requeued": False, "ignored": True}
            passes = int(current.get("requeue_count", 0))
            moved = passes < VOICE_MAX_REQUEUE_PASSES
            if moved:
                row = dict(current)
                row["requeue_count"] = passes + 1
                self.voice_current = None
                self._set_voice_batch_status(batch_id, "pending")
                self.voice_pending.append(row)
                self.voice_status = "running"
                self._persist_voice_hold()
                snapshot = self.voice_queue_snapshot()
        if moved:
            self.jobs.log(f"AI Studio: группа {batch_id} перенесена в конец очереди ({passes + 1} из {VOICE_MAX_REQUEUE_PASSES}).")
            return {**snapshot, "requeued": True, "requeue_count": passes + 1, "ignored": False}
        # Three passes did not help: the group is held for the user like any other failed group.
        held = self.report_voice_batch_result(
            batch_id, "error", language=language,
            message=f"{message} После {VOICE_MAX_REQUEUE_PASSES} переносов в конец очереди группа удержана.".strip(),
        )
        return {**held, "requeued": False, "requeue_count": passes, "ignored": False}

    # ----- 1.15.54: the two other buttons of a held group --------------------------------------

    def _local_fallback_running(self) -> bool:
        return bool(getattr(self, "_local_fallback_batch", "")) and self.local_voice.running()

    def _voice_skipped_path(self) -> Path:
        return self.project_dir / "voice_skipped.json"

    def _voice_skipped_numbers(self, code: str) -> set[int]:
        """Scenes whose voice-over the user chose to leave out for this language (skip_render)."""
        try:
            data = json.loads(self._voice_skipped_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        if not isinstance(data, dict):
            return set()
        try:
            return {int(number) for number in data.get(code) or []}
        except (TypeError, ValueError):
            return set()

    @staticmethod
    def _silence_voice_scenes(scenes: list, numbers: set[int]) -> list:
        """Scenes in `numbers` go to the render without narration: no audio is expected and no subtitles are made."""
        if not numbers:
            return list(scenes)
        return [replace(scene, narration="") if scene.number in numbers else scene for scene in scenes]

    def _voice_skipped_summary(self) -> dict:
        """{language: [scene numbers]} for the Voice tab's «пропущено» notice (1.16.0)."""
        try:
            data = json.loads(self._voice_skipped_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        summary = {}
        for code, numbers in data.items():
            try:
                clean = sorted({int(number) for number in numbers or []})
            except (TypeError, ValueError):
                continue
            if clean:
                summary[str(code)] = clean
        return summary

    def clear_voice_skipped(self) -> dict:
        """«Вернуть пропущенные сцены в очередь» (1.16.0): forget every skip; those scenes are planned again."""
        with self.voice_lock:
            if self._local_fallback_running():
                raise ValueError("Сейчас идёт локальная озвучка пропущенной группы. Дождитесь её окончания.")
            removed = self._voice_skipped_summary()
            try:
                self._voice_skipped_path().unlink(missing_ok=True)
            except OSError as exc:
                raise ValueError(f"Не удалось очистить список пропущенных сцен: {exc}") from exc
            snapshot = self.voice_queue_snapshot()
        count = sum(len(numbers) for numbers in removed.values())
        self.jobs.log(f"AI Studio: пропущенные сцены возвращены в очередь ({count} шт.).")
        return snapshot

    def _advance_voice_after_hold(self) -> None:
        """After a held group is settled: the queue runs on if groups are pending, else it is finished."""
        if self.voice_pending:
            self.voice_status = "running"
        else:
            self.voice_status = "done_with_errors" if self.voice_errors else "done"

    def fallback_held_voice_group_locally(self) -> dict:
        """«Озвучить здесь»: Chatterbox on this PC voices the held group's scenes. AI Studio gets no new request."""
        if not self.master_path.is_file():
            raise ValueError("Сначала загрузите мастер-промпт.")
        with self.voice_lock:
            if self.voice_current is None or self.voice_status != "error_hold":
                raise ValueError("Нет удерживаемой группы озвучки для локальной озвучки.")
            if self._local_fallback_running():
                raise ValueError("Эта группа уже озвучивается на этом ПК.")
            item = dict(self.voice_current)
        code = str(item.get("language") or "en").lower()
        if code not in VOICE_LANGUAGES or code not in chatterbox_profiles.CHATTERBOX_LANGUAGES:
            raise ValueError(
                f"{language_name(code)} не озвучивается на этом компьютере (Chatterbox). "
                "Озвучьте группу через AI Studio или пропустите её."
            )
        numbers = {int(number) for number in (item.get("scene_numbers") or [item.get("number", 0)])}
        batch_id = str(item.get("batch_id") or "")
        if self.local_voice.running():
            raise ValueError("Локальная озвучка уже идёт. Дождитесь её окончания или остановите её.")
        voice_key = self._local_default_voice(code)
        session = chatterbox_engine.ChatterboxSession(self.workspace, progress=self.local_voice.report)
        self._local_voice_cancel = threading.Event()
        session.cancel_event = self._local_voice_cancel
        # Only this group's scenes are translated and voiced (1.16.0): no waiting for the whole language.
        build_group, load = self._local_voice_track(code, voice_key, session, only_numbers=numbers)

        self._local_fallback_batch = batch_id
        try:
            self.local_voice.start_tracks([(code, voice_key, build_group, load)], close=session.unload)
        except Exception:
            self._local_fallback_batch = ""
            session.unload()
            raise
        threading.Thread(
            target=self._finish_local_fallback, args=(batch_id, sorted(numbers), code),
            name="local-voice-fallback", daemon=True,
        ).start()
        ranges = _voice_batch_ranges(sorted(numbers))
        self.jobs.log(f"AI Studio: группа сцен {ranges} ({code.upper()}) озвучивается на этом ПК (Chatterbox).")
        return self.voice_queue_snapshot()

    def _finish_local_fallback(self, batch_id: str, numbers: list[int], language: str) -> None:
        """When the local run ends: a finished group leaves the hold; anything else keeps the hold."""
        try:
            while self.local_voice.running():
                time.sleep(0.5)
            state = self.local_voice.snapshot()
        finally:
            self._local_fallback_batch = ""
        with self.voice_lock:
            current = self.voice_current
            if current is None or str(current.get("batch_id") or "") != batch_id:
                return  # the user stopped or changed the queue meanwhile
            if state.get("state") != "done":
                reason = str(state.get("error") or state.get("message") or "остановлено")
                self.jobs.log(f"Озвучка группы на этом ПК не завершилась: {reason}. Группа остаётся удержанной.")
                return
            for number in numbers:
                key = self._voice_task_key(number, language)
                if key not in self.voice_completed:
                    self.voice_completed.append(key)
            self._set_voice_batch_status(batch_id, "done")
            self.voice_current = None
            self.voice_errors = [row for row in self.voice_errors if row.get("batch_id") != batch_id]
            self._advance_voice_after_hold()
            self._persist_voice_hold()
        self.jobs.log(f"AI Studio: группа сцен {_voice_batch_ranges(numbers)} ({language.upper()}) озвучена на этом ПК.")

    def skip_held_voice_group(self) -> dict:
        """«Без голоса этой группы»: the group's scenes go to the render without narration; the queue goes on."""
        if self._local_fallback_running():
            raise ValueError("Эта группа сейчас озвучивается на этом ПК. Дождитесь конца или остановите озвучку.")
        with self.voice_lock:
            if self.voice_current is None or self.voice_status != "error_hold":
                raise ValueError("Нет удерживаемой группы озвучки для пропуска.")
            item = dict(self.voice_current)
            code = str(item.get("language") or "en").lower()
            numbers = sorted({int(number) for number in (item.get("scene_numbers") or [item.get("number", 0)])})
            batch_id = str(item.get("batch_id") or "")
            data: dict = {}
            try:
                loaded = json.loads(self._voice_skipped_path().read_text(encoding="utf-8"))
                data = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                data = {}
            data[code] = sorted(set(self._voice_skipped_numbers(code)) | set(numbers))
            self._voice_skipped_path().parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self._voice_skipped_path(), data)
            self._set_voice_batch_status(batch_id, "skipped")
            self.voice_current = None
            self.voice_errors = [row for row in self.voice_errors if row.get("batch_id") != batch_id]
            self._advance_voice_after_hold()
            self._persist_voice_hold()
            snapshot = self.voice_queue_snapshot()
        self.jobs.log(
            f"AI Studio: группа сцен {_voice_batch_ranges(numbers)} ({code.upper()}) пропущена — "
            "сборка пойдёт без голоса для этих сцен."
        )
        return snapshot

    def telegram_voice_fallback_local(self, hold_id: str | None = None) -> str:
        if hold_id is not None and (not hold_id or hold_id != self.current_voice_hold_id()):
            return STALE_VOICE_BUTTON_TEXT
        try:
            self.fallback_held_voice_group_locally()
        except (ValueError, RuntimeError) as exc:
            return str(exc)
        return "🖥 Группа озвучивается на этом ПК (Chatterbox). Новый запрос в AI Studio не отправляю."

    def telegram_voice_skip(self, hold_id: str | None = None) -> str:
        if hold_id is not None and (not hold_id or hold_id != self.current_voice_hold_id()):
            return STALE_VOICE_BUTTON_TEXT
        try:
            self.skip_held_voice_group()
        except (ValueError, RuntimeError) as exc:
            return str(exc)
        return "⏭ Группа пропущена: её сцены пойдут в сборку без голоса. Очередь AI Studio продолжается."

    def telegram_voice_stop(self, hold_id: str | None = None) -> str:
        if hold_id is not None and (not hold_id or hold_id != self.current_voice_hold_id()):
            return STALE_VOICE_BUTTON_TEXT
        if self._local_fallback_running():
            self.stop_local_voice()
        self.stop_voice_queue()
        return "⏹ Очередь озвучки AI Studio остановлена. Группа не повторяется без вашего решения."

    def _start_quota_alert(self, batch_id: str, ranges: str, language: str) -> None:
        threading.Thread(
            target=self._send_quota_alert, args=(batch_id, ranges, language), name="flowbatch-quota-alert", daemon=True
        ).start()

    def _send_quota_alert(self, batch_id: str, ranges: str, language: str) -> None:
        """One Telegram message with a picture of the page: what happened, how far the project got, what to press."""
        bot = getattr(self, "telegram", None)
        if bot is None:
            return
        hold_id = self.current_voice_hold_id()
        with self.voice_lock:
            done = len(self.voice_completed)
            rows = ([self.voice_current] if self.voice_current else []) + list(self.voice_pending)
            total = done + sum(len(list(row.get("scene_numbers") or [row.get("number", 0)])) for row in rows)
        caption = (
            f"⚠️ Проблема в проекте «{self.project_dir.name}»: лимит квоты AI Studio — "
            f"группа сцен {ranges} ({language.upper()}) удержана. Готово: {done} из {total}."
        )
        buttons = [
            [("▶️ Продолжить", f"voice_hold:continue:{hold_id}"), ("🖥 Озвучить здесь", f"voice_hold:fallback_local:{hold_id}")],
            [("⏭ Без голоса группы", f"voice_hold:skip_render:{hold_id}"), ("⏹ Стоп", f"voice_hold:stop:{hold_id}")],
        ]
        try:
            picture = self.capture_screen_for_telegram()
        except Exception:  # a failed screenshot must not stop the alert itself
            picture = None
        sent = 0
        if picture:
            sent = bot.send_photo_with_buttons(picture, f"quota-{datetime.now():%Y%m%d-%H%M%S}.jpg", caption, buttons)
        if not sent:
            bot.notify_with_buttons(caption, buttons)

    def _extension_picture(self, wait_seconds: float) -> bytes | None:
        """Ask the Chrome extension for a tab picture and wait at most `wait_seconds` for it."""
        with self.screenshot_lock:
            if time.monotonic() - self.extension_seen_at >= 60:
                return None
            self.screenshot_request_id += 1
            request_id = self.screenshot_request_id
            waiter = threading.Event()
            self._shot_waiters[request_id] = waiter
        if not waiter.wait(wait_seconds):
            with self.screenshot_lock:
                if self._shot_waiters.pop(request_id, None) is not None:
                    self._shot_expired.add(request_id)
                    self.screenshot_answered_id = max(self.screenshot_answered_id, request_id)
            return None
        with self.screenshot_lock:
            return self._shot_bytes.pop(request_id, None)

    def capture_screen_for_telegram(self) -> bytes | None:
        """A JPEG for a Telegram alert: the extension's tab picture (up to 3 s), else this PC's screen."""
        raw = self._extension_picture(TELEGRAM_SHOT_WAIT_SECONDS)
        if raw is not None:
            return telegram_jpeg(raw)
        return telegram_jpeg(grab_local_screen())

    def stop_voice_queue(self) -> dict:
        with self.voice_lock:
            for item in self.voice_pending:
                self._set_voice_batch_status(item.get("batch_id", ""), "stopped")
            self.voice_pending.clear()
            if self.voice_current:
                # A user stop ends the group for good: nothing is held, so there is no "check scene" loop.
                # A late answer from AI Studio for this group is ignored (see _report_voice_batch_result).
                self._set_voice_batch_status(self.voice_current.get("batch_id", ""), "stopped")
                self.voice_current = None
            self.voice_status = "stopped"
            self._persist_voice_hold()
            snapshot = self.voice_queue_snapshot()
        self.jobs.log("Очередь озвучки AI Studio остановлена пользователем.")
        return snapshot

    def continue_held_voice_scene(self) -> dict:
        """Take the audio that AI Studio already made for the held group; no new request is sent."""
        return self.retry_held_voice_scene(continue_only=True)

    def retry_held_voice_scene(self, continue_only: bool = False) -> dict:
        if self._local_fallback_running():
            raise ValueError("Группа сейчас озвучивается на этом ПК. Дождитесь конца.")
        with self.media_operation_lock:
            if self.master_path.is_file():
                _, scenes = load_master_prompt(self.master_path)
                language_audio = match_scene_audio_language_from_paths(scenes, find_audio_files(self.assets_dir), "en")
            else:
                scenes = []
                language_audio = {}
            with self.voice_lock:
                if self.voice_current is None or self.voice_status not in {"error_hold", "stopped"}:
                    raise ValueError("Нет удерживаемой группы озвучки для безопасного повтора.")
                item = dict(self.voice_current)
                language = str(item.get("language") or "en").lower()
                if language != "en" and scenes:
                    language_audio = match_scene_audio_language_from_paths(scenes, find_audio_files(self.assets_dir), language)
                if language not in known_codes():
                    language = "en"

                scene_rows = list(item.get("scenes") or [])
                if not scene_rows:
                    number = int(item.get("number", 0))
                    scene_rows = [{
                        "number": number,
                        "narration": str(item.get("narration") or ""),
                        "source_narration": str(item.get("source_narration") or item.get("narration") or ""),
                        "speech_text": str(item.get("speech_text") or item.get("narration") or ""),
                    }]
                existing = set(language_audio)
                already_saved = [int(row.get("number", 0)) for row in scene_rows if int(row.get("number", 0)) in existing]
                scene_rows = [row for row in scene_rows if int(row.get("number", 0)) not in existing]
                for number in already_saved:
                    key = self._voice_task_key(number, language)
                    if key not in self.voice_completed:
                        self.voice_completed.append(key)

                batch_id = str(item.get("batch_id") or f"{language}-retry-{time.time_ns():x}")
                self.voice_errors = [
                    row for row in self.voice_errors
                    if row.get("batch_id") != batch_id and not (
                        str(row.get("language") or "en").lower() == language
                        and set(int(number) for number in row.get("scene_numbers", [row.get("number", -1)]))
                        & {int(scene.get("number", 0)) for scene in item.get("scenes", scene_rows)}
                    )
                ]

                if not scene_rows:
                    self.voice_current = None
                    self._set_voice_batch_status(batch_id, "done", split_quality="recovered")
                    if self.voice_pending:
                        self.voice_status = "queued"
                    else:
                        self.voice_status = "done_with_errors" if self.voice_errors else "done"
                    self._persist_voice_hold()
                    snapshot = self.voice_queue_snapshot()
                    self.jobs.log("AI Studio: удерживаемая группа уже имела все WAV-файлы; очередь сверена без повторного запроса.")
                    return snapshot

                scene_numbers = [int(row["number"]) for row in scene_rows]
                item.update({
                    "batch_id": batch_id,
                    "number": scene_numbers[0],
                    "start_number": scene_numbers[0],
                    "end_number": scene_numbers[-1],
                    "scene_numbers": scene_numbers,
                    "scene_count": len(scene_numbers),
                    "range_label": _voice_batch_ranges(scene_numbers),
                    "language": language,
                    "language_label": language.upper(),
                    "scenes": scene_rows,
                    "narration": "\n\n".join(str(row.get("narration") or "").strip() for row in scene_rows),
                    "source_narration": "\n\n".join(str(row.get("source_narration") or row.get("narration") or "").strip() for row in scene_rows),
                    "speech_text": "\n\n".join(str(row.get("speech_text") or row.get("narration") or "").strip() for row in scene_rows),
                })
                existing_plan = next((row for row in self.voice_batches if row.get("batch_id") == batch_id), None)
                public = self._voice_batch_public(item, "pending")
                if existing_plan:
                    existing_plan.update(public)
                else:
                    self.voice_batches.insert(0, public)
                    self.voice_request_total = max(self.voice_request_total, len(self.voice_batches))
                    self.voice_total = max(self.voice_total, len(self.voice_completed) + len(scene_numbers))
                item["continue_only"] = bool(continue_only)
                self.voice_pending.insert(0, item)
                self.voice_current = None
                self._set_voice_batch_status(batch_id, "pending")
                self.voice_status = "queued"
                self._persist_voice_hold()
                snapshot = self.voice_queue_snapshot()
        self.jobs.log(
            f"AI Studio: сцены {_voice_batch_ranges(scene_numbers)} ({language.upper()}) {'забраны со страницы без новой генерации' if continue_only else 'подтверждены пользователем и возвращены в очередь'}."
            + (f" Уже сохранённые дорожки пропущены: {_voice_batch_ranges(already_saved)}." if already_saved else "")
        )
        return snapshot

    def save_upload(self, kind: str, filename: str, data: bytes) -> dict:
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("Файл слишком большой (лимит 1,5 ГБ за один файл).")
        return self.save_upload_stream(kind, filename, io.BytesIO(data), len(data))

    def save_upload_stream(self, kind: str, filename: str, source, size: int) -> dict:
        with self.media_operation_lock:
            return self._save_upload_stream(kind, filename, source, size)

    def _render_dir_for(self, code: str) -> Path:
        if code == "en":
            return self.output_dir
        return self.output_dir / ("russian_render" if code == "ru" else f"{code}_render")

    def _cut_shorts_file(self, ffmpeg, source: Path, code: str, settings: dict, encoder: str,
                         outro_sec: float, log, cancel) -> list[Path]:
        """Cut Shorts from one finished 16:9 video into <output>/shorts/ (1.15.48)."""
        cues = load_cues(self._render_dir_for(code) / "subtitles.srt")
        return slice_shorts(
            ffmpeg, source, self.output_dir / "shorts",
            safe_title=_safe_slug(self.current_name or "Видео"),
            language=code,
            count=settings["shorts_count"],
            duration_sec=settings["shorts_duration_sec"],
            mode=settings["shorts_reframe_mode"],
            cues=cues,
            outro_sec=outro_sec,
            encoder=encoder,
            title=str(self.current_name or "").strip() or "Видео",
            log=log,
            cancel_event=cancel,
        )

    def shorts_status(self) -> dict:
        sources = []
        for path in [self.output_dir / "final_video.mp4", *sorted(self.output_dir.glob("final_video_*.mp4"))]:
            if not path.is_file():
                continue
            code = "en" if path.name == "final_video.mp4" else path.stem[len("final_video_"):]
            sources.append({"name": path.name, "label": f"{language_name(code)} ({code.upper()})"})
        folder = self.output_dir / "shorts"
        files = sorted(folder.glob("*.mp4"), key=lambda item: item.stat().st_mtime, reverse=True) if folder.is_dir() else []
        shorts = [
            {"name": f"shorts/{item.name}", "size": item.stat().st_size, "modified": int(item.stat().st_mtime)}
            for item in files
        ]
        return {"sources": sources, "shorts": shorts}

    def music_options(self, options) -> dict:
        """Validated background-music settings. Raises ValueError with a message for the user."""
        normalized = validate_bg_music_options(options)
        if normalized["bg_music_track"]:
            try:
                library_track(self.music_dir, normalized["bg_music_track"])
            except MusicError as exc:
                raise ValueError(str(exc)) from exc
        if (normalized["bg_music_enabled"] and normalized["bg_music_preset"] == "library_only"
                and not list_library_tracks(self.music_dir)):
            raise ValueError("В папке музыки нет треков. Загрузите mp3, wav или ogg либо выберите другой стиль.")
        return normalized

    def music_status(self) -> dict:
        self.music_dir.mkdir(parents=True, exist_ok=True)
        tracks = [{"name": item.name, "size_mb": round(item.stat().st_size / 1048576, 2)}
                  for item in list_library_tracks(self.music_dir)]
        return {
            "folder": str(self.music_dir),
            "tracks": tracks,
            "presets": [{"id": key, "label": label} for key, label in BG_MUSIC_PRESET_LABELS.items()],
        }

    def music_preview_file(self, preset: str, track: str) -> Path:
        """A 10-second sample: a library track (from its start) or a synth preset (epic_drone by default)."""
        if track:
            path = library_track(self.music_dir, track)
            return preview_wav('', self.music_cache_dir, track=path, ffmpeg=find_ffmpeg(self.saved_ffmpeg_path() or None))
        if preset in {"auto", "library_only"}:
            tracks = list_library_tracks(self.music_dir)
            if tracks:
                return preview_wav('', self.music_cache_dir, track=secrets.choice(tracks),
                                   ffmpeg=find_ffmpeg(self.saved_ffmpeg_path() or None))
            if preset == "library_only":
                raise MusicError("В папке музыки нет треков. Загрузите mp3, wav или ogg.")
        chosen = preset if preset in {"epic_drone", "mystery_tension", "calm_chronicle"} else "epic_drone"
        return preview_wav(chosen, self.music_cache_dir)

    def _resolve_outro_path(self, raw) -> str | None:
        text = str(raw or "").strip()
        if not text:
            return None
        folder = (self.project_dir / "render_assets").resolve()
        candidate = Path(text).expanduser().resolve()
        if folder not in candidate.parents or not candidate.is_file():
            raise ValueError("Файл заставки не найден в папке проекта. Загрузите его заново.")
        return str(candidate)

    def _save_upload_stream(self, kind: str, filename: str, source, size: int) -> dict:
        if size <= 0 or size > MAX_UPLOAD_BYTES:
            raise ValueError("Размер файла должен быть больше нуля и не превышать 1,5 ГБ.")
        if kind == "music":
            suffix = Path(filename).suffix.lower()
            if suffix not in {".mp3", ".wav", ".ogg"}:
                raise ValueError("Музыка должна быть MP3, WAV или OGG.")
            if size > 300 * 1024 * 1024:
                raise ValueError("Трек больше 300 МБ: выберите более короткий файл.")
            self.music_dir.mkdir(parents=True, exist_ok=True)
            stem = re.sub(r"[^\w .()-]+", "_", Path(filename).stem, flags=re.UNICODE).strip(" ._")[:80] or "track"
            target = self.music_dir / f"{stem}{suffix}"
            counter = 2
            while target.exists():
                target = self.music_dir / f"{stem}_{counter}{suffix}"
                counter += 1
            source.seek(0)
            with target.open("wb") as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
            return {"saved": target.name, "path": str(target), "size": size, "kind": "music"}
        if kind == "flow_ref":
            suffix = Path(filename).suffix.lower()
            if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
                raise ValueError("Референс персонажа должен быть изображением PNG, JPG или WebP.")
            if size > MAX_FLOW_IMAGE_BYTES:
                raise ValueError("Референс персонажа не должен превышать 24 МиБ.")
            folder = self.project_dir / "render_assets"
            folder.mkdir(parents=True, exist_ok=True)
            for old in folder.glob("flow_character_ref_upload.*"):
                old.unlink(missing_ok=True)
            target = folder / f"flow_character_ref_upload{suffix}"
            source.seek(0)
            with target.open("wb") as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
            self.save_flow_ref_settings({"mode": "upload"})
            self.jobs.log(f"Flow: референс персонажа загружен ({target.name}).")
            return {"saved": target.name, "path": str(target), "size": size, "kind": "flow_ref", "reference": self.flow_reference_snapshot()}
        if kind == "outro":
            suffix = Path(filename).suffix.lower()
            if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
                raise ValueError("Заставка должна быть изображением PNG, JPG, WebP или BMP.")
            folder = self.project_dir / "render_assets"
            folder.mkdir(parents=True, exist_ok=True)
            for old in folder.glob("outro.*"):
                old.unlink(missing_ok=True)
            target = folder / f"outro{suffix}"
            source.seek(0)
            with target.open("wb") as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
            return {"saved": target.name, "path": str(target), "size": size, "kind": "outro"}
        if kind == "master":
            suffix = Path(filename).suffix.lower()
            if suffix not in {".txt", ".docx"}:
                raise ValueError("Мастер-промпт должен быть TXT или DOCX.")
            if size > MAX_MASTER_BYTES:
                raise ValueError("Мастер-промпт превышает лимит 30 МБ.")
            source.seek(0)
            raw = source.read()
            text = extract_docx_text(raw) if suffix == ".docx" else decode_master_text(raw)
            if not text.strip():
                raise ValueError("Файл мастер-промпта пуст.")
            target = self.master_path
            target.write_text(text, encoding="utf-8")
            self.master_source_name = Path(filename).name
            meta_path = self.project_dir / "project.json"
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
            meta.update({"name": self.current_name, "slug": self.current_slug, "master_source_name": self.master_source_name})
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            detected_native: list[str] = []
            try:
                _, parsed_scenes = load_master_prompt(target)
                detected_native = native_narration_languages(parsed_scenes)
            except Exception:
                detected_native = []
            if detected_native:
                langs_str = ", ".join(f"{language_name(c)} ({c.upper()})" for c in detected_native)
                self.jobs.log(f"Мастер-промпт: автоматически определён готовый текст озвучки — {langs_str} (машинный перевод не требуется).")
            return {
                "saved": target.name,
                "source": self.master_source_name,
                "source_format": suffix[1:],
                "size": size,
                "kind": "master",
                "native_languages": detected_native,
            }
        if kind != "asset":
            raise ValueError("Неизвестный тип файла.")
        rel = _safe_relative(filename)
        assets_root = self.assets_dir.resolve()
        if rel.suffix.lower() == ".zip":
            try:
                source.seek(0)
                with zipfile.ZipFile(source) as archive:
                    total = 0
                    extracted = 0
                    for item in archive.infolist():
                        if item.is_dir():
                            continue
                        member = _safe_relative(item.filename)
                        total += item.file_size
                        if total > 2_500 * 1024 * 1024:
                            raise ValueError("ZIP распаковывается больше 2,5 ГБ; архив не распакован.")
                        destination = (assets_root / member).resolve()
                        if assets_root not in destination.parents:
                            continue
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        with archive.open(item) as entry, destination.open("wb") as target:
                            shutil.copyfileobj(entry, target, length=1024 * 1024)
                        extracted += 1
            except zipfile.BadZipFile as exc:
                raise ValueError("Не удалось открыть ZIP-файл.") from exc
            return {"saved": rel.name, "size": size, "kind": "archive", "extracted": extracted}

        target = (assets_root / rel).resolve()
        if assets_root not in target.parents:
            raise ValueError("Путь файла выходит за папку проекта.")
        target.parent.mkdir(parents=True, exist_ok=True)
        source.seek(0)
        with target.open("wb") as destination:
            shutil.copyfileobj(source, destination, length=1024 * 1024)
        return {"saved": rel.as_posix(), "size": size, "kind": "asset"}

    def start_signin(self, service: str) -> None:
        raise ValueError("Для Google Flow и AI Studio открывайте сервис в обычном браузере. FlowBatch не запускает автоматизированный вход Google.")

    def finish_signin(self) -> None:
        if self.auth_done:
            self.auth_done.set()
        self.auth_service = ""

    def claude_export_snapshot(self) -> dict:
        return claude_export_status(self.project_dir, self.current_name)

    def open_claude_export_folder(self) -> dict:
        folder = (self.project_dir / "claude_export").resolve()
        if not folder.is_dir():
            folder = self.project_dir.resolve()
        if os.name == "nt" and hasattr(os, "startfile"):
            os.startfile(str(folder))  # type: ignore[attr-defined]
            return {"opened": str(folder)}
        return {"opened": str(folder), "manual": True}

    # ----- automatic mode: Flow images -> AI Studio voice -> render (flowbatch/pipeline.py) -----

    def pipeline_plan(self, options: dict) -> dict:
        flow_opts = dict(options.get("flow") or {})
        if flow_opts:
            self.save_flow_ref_settings(flow_opts)
        if not self.master_path.is_file():
            raise ValueError("Сначала загрузите мастер-промпт TXT или DOCX.")
        raw_master, scenes = load_master_prompt(self.master_path)
        if not scenes:
            raise ValueError("В мастер-промпте нет сцен.")
        ref_cfg = self._load_flow_ref_settings()
        if ref_cfg["mode"] == "upload" and self._active_flow_ref_path("upload") is None:
            raise ValueError("Выбран режим «Загрузить референс персонажа», но файл референса ещё не загружен.")
        missing = set(match_scene_images(scenes, self.assets_dir))
        # 1.15.54: an active scene is one with a Flow prompt; a scene without one needs no photo.
        active = [scene for scene in scenes if str(scene.prompt or "").strip()]
        images_missing = sum(1 for scene in active if f"{scene.number:03d}" in missing)
        if (
            images_missing > 0
            and ref_cfg["mode"] == "auto_first"
            and self._active_flow_ref_path("auto_first") is None
            and _image_prompt(extract_character_design_bible_prompt(raw_master))
        ):
            images_missing += 1
        needs_images = images_missing > 0
        voice_options = {key: value for key, value in dict(options.get("voice") or {}).items() if key != "plan_token"}
        needs_voice = False
        voice_tracks = voice_requests = 0
        voice_languages: list[str] = []
        voice_engine = "edge" if _voice_is_edge(voice_options) else ("local" if _voice_is_local(voice_options) else "ai")
        if voice_engine == "edge":
            edge_plan = self._edge_auto_plan(voice_options)
            voice_tracks = voice_requests = int(edge_plan["tracks"])
            voice_languages = [code.upper() for code in edge_plan["languages"]]
            needs_voice = voice_tracks > 0
        elif voice_engine == "local":
            local = self._local_auto_plan(voice_options)
            voice_tracks = voice_requests = int(local["tracks"])
            voice_languages = [code.upper() for code in local["languages"]]
            needs_voice = voice_tracks > 0
        elif any(scene.narration.strip() for scene in scenes):
            if not voice_options.get("voice_name"):
                raise ValueError("Выберите голос Gemini TTS в настройках озвучки перед автоматическим режимом.")
            voice_plan = self.plan_voice_queue(voice_options, allow_empty=True)
            voice_tracks = int(voice_plan["total_tracks"])
            voice_requests = int(voice_plan["total_requests"])
            voice_languages = sorted(str(key).upper() for key in dict(voice_plan.get("per_language_requests") or {}))
            needs_voice = voice_tracks > 0
        render = dict(options.get("render") or {})
        if int(render.get("fps", 30)) not in {24, 30, 60}:
            raise ValueError("Выберите частоту кадров 24, 30 или 60 fps.")
        if str(render.get("encoder", "libx264")) not in VIDEO_ENCODERS:
            raise ValueError("Выберите CPU libx264, NVIDIA NVENC, Intel QSV или AMD AMF.")
        self.music_options(render)  # 1.15.47: validates the music settings before the run starts
        validate_aspect_ratio(render.get("aspect_ratio"))  # 1.15.48: Shorts settings too
        validate_shorts_options(render)
        plan = {
            "needs_images": needs_images,
            "needs_voice": needs_voice,
            "voice_engine": voice_engine,
            "project_slug": self.current_slug,
            "images_missing": images_missing,
            "images_total": len(active),
            "voice_tracks": voice_tracks,
            "voice_requests": voice_requests,
            "voice_languages": voice_languages,
        }
        self._last_plan = plan
        return plan

    def pipeline_start_request(self, data: dict) -> dict:
        """The one entry point for starting the automatic mode (browser button or Telegram /run)."""
        voice = {key: value for key, value in dict(data.get("voice") or {}).items() if key != "plan_token"}
        render = dict(data.get("render") or {})
        flow = dict(data.get("flow") or {})
        plan = self.pipeline_plan({"voice": voice, "render": render, "flow": flow})  # validates everything before anything starts
        with self._settings_lock:
            settings = self._load_app_settings()
            auto = dict(settings.get("auto_settings") or {})
            confirm_signature = None
            if plan["needs_voice"] and plan["voice_engine"] not in {"local", "edge"}:
                signature = _voice_signature(voice)
                if data.get("voice_confirmed"):
                    confirm_signature = signature  # the plan was shown and accepted once for these settings
                elif auto.get("voice_signature") != signature:
                    raise PipelineConfigError(
                        "voice_unconfirmed",
                        "План озвучки ещё не подтверждён для этих настроек. Откройте программу и нажмите "
                        "«Запустить автоматический режим»: план покажется один раз.",
                    )
            snapshot = self.pipeline.start({"voice": voice, "render": render})
            if confirm_signature is not None:
                auto["voice_signature"] = confirm_signature
            auto.update({"voice": voice, "render": render})
            settings["auto_settings"] = auto
            self._write_app_settings(settings)
        return snapshot

    # ----- error journal ------------------------------------------------------------------

    def record_error(self, source: str, message: str, details: str = "") -> None:
        try:
            self.errors.record(source, message, details)
        except Exception:
            pass  # the journal must never break the work it is recording

    def record_request_error(self, exc: BaseException, method: str, path: str) -> None:
        try:
            context = f"{method} {path}"
            if isinstance(exc, (ValueError, RuntimeError, KeyError, PermissionError, FileNotFoundError)):
                self.errors.record("запрос", str(exc) or type(exc).__name__, context)
            else:
                self.errors.record_exception("программа", exc, context)
        except Exception:
            pass

    def pipeline_record_error(self, source: str, message: str) -> None:
        self.record_error(source, message)

    def pipeline_notice(self, step: str, phase: str) -> str:
        """One short line per step boundary: what starts and what is done. Used for Telegram."""
        plan = self._last_plan or {}
        if step == "images":
            if phase == "start":
                self._seen_errors |= {key for key, _ in self._queue_error_rows("images")}
                return f"🖼 Фото: отправляю в Flow {plan.get('images_missing', 0)} сцен."
            flow = self.flow_queue_snapshot()
            total = len(flow["completed"]) + len(flow["errors"])
            if flow["errors"]:
                numbers = ", ".join(f"{int(row['number']):03d}" for row in flow["errors"][:8] if isinstance(row, dict))
                return (f"🖼 Фото: готово {len(flow['completed'])} из {total}\n"
                        f"⚠️ Ошибок {len(flow['errors'])}: сцены {numbers}")
            return f"🖼 Фото: готово {len(flow['completed'])} из {total} ✅"
        if step == "voice" and plan.get("voice_engine") in {"local", "edge"}:
            languages = "/".join(plan.get("voice_languages") or []) or "—"
            label = "Edge-TTS" if plan.get("voice_engine") == "edge" else "Chatterbox"
            if phase == "start":
                return f"🎙 Озвучка на этом компьютере ({label}): {plan.get('voice_tracks', 0)} дорожек ({languages})."
            return f"🎙 Озвучка на этом компьютере ({label}): готово ✅"
        if step == "voice":
            if phase == "start":
                self._seen_errors |= {key for key, _ in self._queue_error_rows("voice")}
                languages = "/".join(plan.get("voice_languages") or []) or "EN"
                return (f"🎙 Озвучка: отправляю в AI Studio {plan.get('voice_tracks', 0)} дорожек "
                        f"({languages}), запросов {plan.get('voice_requests', 0)}.")
            voice = self.voice_queue_snapshot()
            return f"🎙 Озвучка: готово {len(voice['completed'])} из {voice['total']} дорожек ✅"
        if step == "render":
            if phase == "start":
                render = dict(self.pipeline.options.get("render") or {})
                return f"🎬 Монтаж запущен · {render.get('width', '')}×{render.get('height', '')} · {render.get('fps', '')} fps"
            final = self.output_dir / "final_video.mp4"
            elapsed = self._run_elapsed()
            return (f"🎉 Видео готово!\n📁 {final if final.is_file() else self.output_dir}"
                    + (f"\n⏱ Всего: {format_duration(elapsed)}" if elapsed is not None else ""))
        return ""

    def _queue_error_rows(self, step: str) -> list[tuple[str, str]]:
        if step == "images":
            rows = self.flow_queue_snapshot()["errors"]
        else:
            rows = self.voice_queue_snapshot()["errors"]
        result = []
        for row in rows:
            key = json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
            result.append((f"{step}:{key}", row))
        return result

    def pipeline_new_errors(self, step: str) -> list[str]:
        """Errors that appeared since the last check: each one is sent once."""
        texts = []
        if step == "voice" and self._local_auto and self._local_auto.get("status") == "error" and not self._local_auto.get("reported"):
            self._local_auto["reported"] = True
            texts.append(f"⚠️ Озвучка на этом компьютере: {self._local_auto.get('message') or 'ошибка'}")
        for key, row in self._queue_error_rows(step):
            if key in self._seen_errors:
                continue
            self._seen_errors.add(key)
            message = str(row.get("message") or row.get("error") or "ошибка") if isinstance(row, dict) else str(row)
            if step == "images":
                number = f"{int(row['number']):03d}" if isinstance(row, dict) and row.get("number") is not None else "?"
                texts.append(f"⚠️ Фото, сцена {number}: {message}")
            else:
                row = row if isinstance(row, dict) else {}
                start = row.get("start_number", row.get("number"))
                end = row.get("end_number", start)
                if start is None:
                    where = "группа"
                elif end is None or int(end) == int(start):
                    where = f"сцена {int(start):03d}"
                else:
                    where = f"сцены {int(start):03d}–{int(end):03d}"
                language = str(row.get("language") or "").upper()
                texts.append(f"⚠️ Озвучка {language}, {where}: {message}")
        return texts

    def _run_elapsed(self) -> float | None:
        started = self.pipeline.snapshot().get("started_at")
        if not started:
            return None
        try:
            begin = datetime.fromisoformat(started)
        except ValueError:
            return None
        finished = self.pipeline.snapshot().get("finished_at")
        end = datetime.fromisoformat(finished) if finished else datetime.now()
        return max(0.0, (end - begin).total_seconds())

    def pipeline_start_images(self) -> None:
        self.start_flow_queue()

    def pipeline_images_status(self) -> str:
        return str(self.flow_queue_snapshot().get("status") or "idle")

    def pipeline_start_voice(self, voice_options: dict) -> bool:
        """Start the AI Studio queue for whatever is still missing. Returns False when nothing is missing."""
        options = {key: value for key, value in dict(voice_options).items() if key != "plan_token"}
        if _voice_is_local(options):
            return self._start_local_auto(options)
        self._local_auto = None
        plan = self.plan_voice_queue(options, allow_empty=True)
        if int(plan["total_tracks"]) == 0:
            return False  # every track already exists: the step is complete, nothing to queue
        self.start_voice_queue({**options, "plan_token": plan["plan_token"]})
        return True

    def pipeline_voice_status(self) -> str:
        if self._local_auto is not None:
            return str(self._local_auto.get("status") or "idle")
        return str(self.voice_queue_snapshot().get("status") or "idle")

    def delete_final_video(self, name: str) -> dict:
        """Remove one finished video so the next automatic run builds it again."""
        self._ensure_no_active_work()
        codes = {"en", *VOICE_LANGUAGES}
        code = next((item for item in codes if final_video_name(item) == str(name or "")), None)
        if code is None:
            raise ValueError("Можно удалить только готовое финальное видео.")
        path = self.output_dir / final_video_name(code)
        if not path.is_file():
            raise ValueError("Этого видео уже нет.")
        path.unlink()
        if code != "en":
            (self.output_dir / f"render_manifest_{code}.json").unlink(missing_ok=True)
        self.jobs.log(f"Видео «{language_name(code)}» удалено. При следующем автоматическом запуске оно соберётся заново.")
        return {"deleted": path.name}

    def pipeline_start_render(self, render_options: dict) -> None:
        # Automatic runs skip languages whose finished video already exists; a deleted video is built again.
        self.start_task("render", {**dict(render_options), "skip_existing": True})

    # ----- Telegram bot -----------------------------------------------------------------

    def _write_app_settings(self, settings: dict) -> None:
        with self.lock:  # one writer at a time; readers take the same lock
            for attempt in range(5):  # Windows may hold the file for a moment (antivirus, indexer)
                try:
                    atomic_write_json(self.settings_path, settings)
                    return
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.1 * (attempt + 1))

    def _telegram_settings(self) -> dict:
        return dict(self._load_app_settings().get("telegram") or {})

    def _write_telegram_settings(self, values: dict) -> None:
        self._update_app_settings(lambda settings: settings.__setitem__("telegram", values))

    def _telegram_restart(self) -> None:
        if self.telegram is not None:
            self.telegram.stop()
            self.telegram = None
        values = self._telegram_settings()
        token = str(values.get("token") or "")
        if not token:
            return
        self.telegram = TelegramBot(
            self,
            self.telegram_api_factory(token),
            chat_id=values.get("chat_id"),
            pair_code=self.telegram_pair_code,
            on_pair=self._telegram_paired,
        )
        self.telegram.start()

    def _telegram_paired(self, chat_id: int) -> None:
        values = self._telegram_settings()
        values["chat_id"] = int(chat_id)
        self._write_telegram_settings(values)
        self.jobs.log("Telegram: бот привязан к чату.")

    def _notify_chat(self, text: str) -> None:
        bot = self.telegram
        if bot is not None:
            bot.notify(text)

    def _stamp_voice_hold(self, item: dict) -> None:
        """Record the content identity of the held group. A new content hash means a new hold_id."""
        rows = [dict(row) for row in (item.get("scenes") or [])]
        if not rows:
            rows = [{"number": item.get("number", 0),
                     "source_narration": item.get("source_narration") or item.get("narration") or ""}]
        voice_id = str(item.get("voice_name") or "")
        language = str(item.get("language") or "en").lower()
        content_hash = voice_hold_content_hash(rows, voice_id, language)
        if item.get("content_hash") != content_hash or not item.get("hold_id"):
            item["hold_id"] = uuid.uuid4().hex
        item["content_hash"] = content_hash
        item["scene_ids"] = [int(row.get("number", 0)) for row in rows]
        item.setdefault("batch_limits", voice_batch_limits())  # 1.15.51: never overwrite the saved limits

    def _hold_stale_reason(self, item: dict, rows: list) -> str:
        """1.15.51: text check first, then the batch partition under the current limits."""
        reason = self._hold_text_stale_reason(item, rows)
        if reason:
            return reason
        return voice_batch_stale_reason(item, [int(row["number"]) for row in rows])

    def _hold_text_stale_reason(self, item: dict, rows: list) -> str:
        """Empty string when the saved hold still matches the project; otherwise the reason it must be dropped."""
        scene_ids = [int(row["number"]) for row in rows]
        saved_ids = [int(number) for number in (item.get("scene_ids") or scene_ids)]
        if saved_ids != scene_ids:
            return "состав сцен группы изменился"
        if not self.master_path.is_file():
            return "мастер-промпт не найден"
        _, scenes = load_master_prompt(self.master_path)
        by_number = {scene.number: scene for scene in scenes}
        current_rows = []
        for row in rows:
            scene = by_number.get(int(row["number"]))
            if scene is None:
                return f"сцена {int(row['number']):03d} удалена из мастер-промпта"
            current_rows.append({"number": scene.number, "source_narration": scene.narration.strip()})
        voice_id = str(item.get("voice_name") or "")
        language = str(item.get("language") or "en").lower()
        current_hash = voice_hold_content_hash(current_rows, voice_id, language)
        saved_hash = str(item.get("content_hash") or "")
        if saved_hash:
            return "текст сцен или лимиты батча изменились" if saved_hash != current_hash else ""
        # hold saved before content hashes existed: compare the stored text directly
        legacy_hash = voice_hold_content_hash(rows, voice_id, language)
        return "текст сцен изменился" if legacy_hash != current_hash else ""

    def current_voice_hold_id(self) -> str:
        with self.voice_lock:
            if self.voice_status != "error_hold" or not self.voice_current:
                return ""
            return str(self.voice_current.get("hold_id") or "")

    def telegram_voice_continue(self, hold_id: str | None = None) -> str:
        # hold_id None: the program's own button (no check). A Telegram button always passes its hold_id.
        if hold_id is not None and (not hold_id or hold_id != self.current_voice_hold_id()):
            return STALE_VOICE_BUTTON_TEXT
        try:
            self.continue_held_voice_scene()
        except (ValueError, RuntimeError) as exc:
            return str(exc)
        return "▶️ Группа возвращена в очередь: беру готовое аудио со страницы AI Studio, новый запрос не отправляю."

    def telegram_voice_retry(self, hold_id: str | None = None) -> str:
        if hold_id is not None and (not hold_id or hold_id != self.current_voice_hold_id()):
            return STALE_VOICE_BUTTON_TEXT
        try:
            self.retry_held_voice_scene()
        except (ValueError, RuntimeError) as exc:
            return str(exc)
        return "🔁 Группа возвращена в очередь на повторную генерацию (тратит квоту)."

    def telegram_screenshot(self) -> str:
        """`/screen`: ask the Chrome extension for a picture of the Flow or AI Studio tab."""
        with self.screenshot_lock:
            seen_recently = time.monotonic() - self.extension_seen_at < 60
            if not seen_recently:
                return ("⚠️ Расширение FlowBatch не отвечает. Откройте Chrome в том профиле, где установлено расширение, "
                        "и откройте вкладку Flow или AI Studio.")
            if self.screenshot_request_id > self.screenshot_answered_id and time.monotonic() - self.screenshot_requested_at < 60:
                return "📸 Снимок уже запрошен, жду ответ."
            self.screenshot_request_id += 1
            self.screenshot_requested_at = time.monotonic()
            request_id = self.screenshot_request_id
        threading.Thread(target=self._watch_screenshot, args=(request_id,), name="flowbatch-screen", daemon=True).start()
        return "📸 Запросил снимок у Chrome. Пришлю фото сюда, обычно за несколько секунд."

    def _watch_screenshot(self, request_id: int) -> None:
        time.sleep(75)
        with self.screenshot_lock:
            if self.screenshot_answered_id >= request_id:
                return
            self.screenshot_answered_id = request_id  # give up on this request only
        self._notify_chat("⚠️ Снимок не пришёл за минуту. Проверьте, что Chrome открыт и есть вкладка Flow или AI Studio.")

    def pending_extension_screenshot(self) -> dict:
        """Polled by the extension; also proves that the extension is alive."""
        with self.screenshot_lock:
            self.extension_seen_at = time.monotonic()
            pending = self.screenshot_request_id if self.screenshot_request_id > self.screenshot_answered_id else 0
        return {"id": pending}

    def fail_extension_screenshot(self, data: dict) -> dict:
        request_id = int(data.get("request_id") or 0)
        message = str(data.get("message") or "Снимок не получился.")[:300]
        with self.screenshot_lock:
            if request_id <= self.screenshot_answered_id:
                return {"ok": True}
            self.screenshot_answered_id = request_id
        self._notify_chat(f"⚠️ {message}")
        return {"ok": True}

    def receive_extension_screenshot(self, data: dict) -> dict:
        """Save a tab screenshot sent by the extension and forward it to the paired Telegram chat."""
        image = str(data.get("image") or "")
        match = re.match(r"data:image/(jpeg|png);base64,(.+)$", image, re.S)
        if not match:
            raise ValueError("Снимок экрана пустой или в неизвестном формате.")
        try:
            raw = base64.b64decode(match.group(2), validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("Не удалось прочитать снимок экрана.") from None
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Снимок слишком большой для Telegram (лимит 8 МБ).")
        extension = match.group(1).replace("jpeg", "jpg")
        folder = self.workspace / "screenshots"
        folder.mkdir(parents=True, exist_ok=True)
        filename = f"{datetime.now():%Y%m%d-%H%M%S}-aistudio.{extension}"
        path = folder / filename
        path.write_bytes(raw)
        request_id = int(data.get("request_id") or 0)
        with self.screenshot_lock:
            waiter = self._shot_waiters.pop(request_id, None) if request_id else None
            if waiter is not None:
                self._shot_bytes[request_id] = raw
                self.screenshot_answered_id = max(self.screenshot_answered_id, request_id)
            expired = request_id in self._shot_expired
            self._shot_expired.discard(request_id)
        if waiter is not None:
            waiter.set()  # the quota alert takes it from here
            return {"saved": str(path), "sent_to_telegram": False, "for_alert": True}
        if expired:
            return {"saved": str(path), "sent_to_telegram": False, "late": True}
        bot = getattr(self, "telegram", None)
        caption = f"Снимок вкладки AI Studio · {datetime.now():%H:%M:%S}"
        sent = bool(bot is not None and bot.send_photo(raw, filename, caption))
        request_id = int(data.get("request_id") or 0)
        if request_id:
            with self.screenshot_lock:
                self.screenshot_answered_id = max(self.screenshot_answered_id, request_id)
        self.jobs.log(f"Снимок экрана сохранён: {path}" + ("; отправлен в Telegram." if sent else "; в Telegram не отправлен (бот не подключён или не принял файл)."))
        return {"saved": str(path), "sent_to_telegram": sent}

    def telegram_status(self) -> dict:
        values = self._telegram_settings()
        token = str(values.get("token") or "")
        paired = values.get("chat_id") is not None
        bot = self.telegram
        return {
            "configured": bool(token),
            "username": str(values.get("username") or ""),
            "paired": paired,
            "pair_code": "" if paired or not token else self.telegram_pair_code,
            "running": bool(bot and bot.is_running()),
            "last_error": bot.last_error if bot else "",
            "token_hint": _mask_token(token),
        }

    def telegram_set_token(self, token: str) -> dict:
        token = str(token or "").strip()
        current = self._telegram_settings()
        if not token:
            self._write_telegram_settings({})
            self.telegram_pair_code = _new_pair_code()
            self._telegram_restart()
            return self.telegram_status()
        if not TOKEN_PATTERN.fullmatch(token):
            raise ValueError("Токен выглядит неверно. Скопируйте его из @BotFather целиком, вида 123456:AAH…")
        try:
            me = self.telegram_api_factory(token).get_me()
        except TelegramError as exc:
            raise ValueError(str(exc)) from None
        same_bot = token == current.get("token")
        chat_id = current.get("chat_id") if same_bot else None
        if chat_id is None:
            self.telegram_pair_code = _new_pair_code()
        self._write_telegram_settings({"token": token, "username": str(me.get("username") or ""), "chat_id": chat_id})
        self._telegram_restart()
        return self.telegram_status()

    def telegram_unpair(self) -> dict:
        values = self._telegram_settings()
        values["chat_id"] = None
        self._write_telegram_settings(values)
        self.telegram_pair_code = _new_pair_code()
        self._telegram_restart()
        return self.telegram_status()

    def telegram_new_code(self) -> dict:
        self.telegram_pair_code = _new_pair_code()
        if self.telegram is not None:
            self.telegram.pair_code = self.telegram_pair_code
        return self.telegram_status()

    def telegram_report(self) -> dict:
        """Everything `/status` shows, in plain numbers. The bot formats it."""
        snap = self.pipeline.snapshot()
        flow = self.flow_queue_snapshot()
        voice = self.voice_queue_snapshot()
        job = self.jobs.snapshot()["job"]
        current = voice.get("current_start")
        current_end = voice.get("current_end")
        if current is None:
            current_text = ""
        else:
            current_text = f"{int(current):03d}" + (f"–{int(current_end):03d}" if current_end not in (None, current) else "")
        final = self.output_dir / "final_video.mp4"
        auto = self._load_app_settings().get("auto_settings") or {}
        return {
            "project": self.current_name,
            "pipeline": snap,
            "flow": {
                "done": len(flow["completed"]),
                "total": len(flow["completed"]) + int(flow["pending"]) + len(flow["errors"]) + (1 if flow["current"] else 0),
                "pending": int(flow["pending"]),
                "errors": [f"{int(row['number']):03d}" for row in flow["errors"] if isinstance(row, dict) and row.get("number") is not None],
            },
            "voice": {
                "done": len(voice["completed"]),
                "total": int(voice.get("total") or 0),
                "errors": len(voice["errors"]),
                "current": current_text,
                "language": str(voice.get("current_language") or "").upper(),
            },
            "render": {
                "running": bool(job.get("running")),
                "status": str(job.get("status") or "idle"),
                "progress": job.get("progress") or 0,
                "phase": str(job.get("phase") or ""),
                "error": str(job.get("error") or ""),
            },
            "output": str(final) if final.is_file() else "",
            "elapsed": self._run_elapsed() if snap["status"] == "running" else None,
            "saved": bool(auto.get("voice") or auto.get("render")),
        }

    def telegram_run_preview(self) -> str:
        """Text for the 'start now?' question. Raises ValueError when /run would be refused anyway."""
        auto = self._load_app_settings().get("auto_settings") or {}
        voice = dict(auto.get("voice") or {})
        render = dict(auto.get("render") or {})
        if not voice and not render:
            raise ValueError("настройки ещё не сохранены. Один раз запустите режим в программе.")
        if self.pipeline.snapshot()["status"] == "running":
            raise RuntimeError("режим уже работает. Нажмите «📊 Статус».")
        plan = self.pipeline_plan({"voice": voice, "render": render})
        if plan["needs_voice"] and auto.get("voice_signature") != _voice_signature(voice):
            raise ValueError("план озвучки не подтверждён в программе. Запустите режим там один раз.")
        lines = ["🚀 Запустить автоматический режим?"]
        lines.append(f"🖼 Фото: {plan['images_missing']} сцен без картинки" if plan["needs_images"] else "🖼 Фото: все уже есть ✅")
        if plan["needs_voice"]:
            languages = ", ".join(plan["voice_languages"]) or "EN"
            lines.append(f"🎙 Озвучка: {plan['voice_tracks']} дорожек · {voice.get('voice_name', '')} · {languages}")
        else:
            lines.append("🎙 Озвучка: не нужна ✅")
        if render:
            lines.append(f"🎬 Монтаж: {render.get('width', '')}×{render.get('height', '')} · {render.get('fps', '')} fps")
        return "\n".join(lines)

    def telegram_start_saved(self) -> str:
        """`/run`: the same start as the button, with the settings saved from the last browser start."""
        auto = self._load_app_settings().get("auto_settings") or {}
        if not auto.get("voice") and not auto.get("render"):
            raise ValueError("настройки ещё не сохранены. Один раз запустите автоматический режим в программе.")
        if self.pipeline.snapshot()["status"] == "running":
            raise RuntimeError("режим уже работает. Нажмите «📊 Статус».")
        self.pipeline_start_request({"voice": auto.get("voice") or {}, "render": auto.get("render") or {}})
        return "🚀 Запускаю: 🖼 фото → 🎙 озвучка → 🎬 монтаж. Напишу о шагах, паузах и ошибках."

    def telegram_stop(self) -> str:
        """`/stop`: pipeline, Flow and AI Studio queues, and the render all stop."""
        running = self.pipeline.snapshot()["status"] == "running"
        self.pipeline.stop()
        for action in (self.stop_flow_queue, self.stop_voice_queue, self.jobs.stop):
            try:
                action()
            except Exception:
                pass
        if running:
            return "⛔ Останавливаю всё: режим, очереди Flow и AI Studio, монтаж."
        return "💤 Режим не был запущен. Очереди и монтаж остановлены на всякий случай."

    def telegram_log_tail(self, count: int) -> list[str]:
        return [f"{row['time']} {row['message']}" for row in self.jobs.snapshot()["logs"][-count:]]

    def telegram_upload_master(self, name: str, data: bytes) -> str:
        """Master prompt sent as a file in the chat. It is checked before it replaces the current one."""
        if self.pipeline.snapshot()["status"] == "running":
            raise ValueError("сейчас идёт автоматический режим. Сначала /stop, потом пришлите мастер-промпт.")
        with tempfile.TemporaryDirectory() as folder:
            candidate = Path(folder) / Path(name).name
            candidate.write_bytes(data)
            _, scenes = load_master_prompt(candidate)
        if not scenes:
            raise ValueError("в файле не найдено ни одной сцены.")
        result = self.save_upload("master", name, data)
        missing = set(match_scene_images(scenes, self.assets_dir))
        have = sum(1 for scene in scenes if f"{scene.number:03d}" not in missing)
        return (f"📎 Мастер-промпт принят ✅ ({result['source']})\n"
                f"🎬 Сцен: {len(scenes)} · 🖼 без фото: {len(scenes) - have}\n"
                "▶️ Когда будете готовы — «Запустить».")

    def pipeline_render_status(self) -> tuple[str, str]:
        job = self.jobs.snapshot()["job"]
        if job.get("running"):
            return "running", ""
        return str(job.get("status") or "idle"), str(job.get("error") or "")

    def pipeline_hint(self, step: str) -> str:
        if step == "images" and not self.flow_queue_snapshot().get("extension_connected"):
            return "Жду Chrome-расширение Google Flow. Откройте Flow в профиле Chrome, где установлено расширение."
        if step == "voice" and (self._last_plan or {}).get("voice_engine") in {"local", "edge"}:
            return ""
        if step == "voice" and not self.voice_queue_snapshot().get("extension_connected"):
            return "Жду вкладку AI Studio с расширением FlowBatch. Откройте AI Studio в том же профиле Chrome."
        return ""

    def pipeline_surface_url(self, target: str, options: dict) -> str:
        """Address the extension opens for a tab switch; the program itself is found by origin."""
        if target == "flow":
            return "https://flow.google.com/"
        if target == "aistudio":
            model = str((dict(options.get("voice") or {})).get("model") or "gemini-2.5-pro-preview-tts")
            return f"https://aistudio.google.com/generate-speech?model={quote(model)}"
        return ""

    def pipeline_stop_step(self, step: str) -> None:
        if step == "images":
            self.stop_flow_queue()
        elif step == "voice":
            if self._local_auto is not None and self._local_auto.get("status") == "running":
                self._local_auto_stop.set()
                self.local_voice.stop()
            else:
                self.stop_voice_queue()
        elif step == "render":
            self.jobs.stop()

    def pipeline_current_project(self) -> str:
        return self.current_slug

    def start_task(self, action: str, options: dict | None = None) -> None:
        with self.media_operation_lock:
            self._start_task(action, options)

    def _start_task(self, action: str, options: dict | None = None) -> None:
        options = options or {}
        if action == "flow":
            raise ValueError("Для отправки сцен в Google Flow запустите автоматическую очередь на вкладке «Изображения».")
        if action == "voice":
            raise ValueError("Для озвучки запустите автоматическую очередь на странице «Озвучка» и выберите голос Gemini TTS.")
        if not self.master_path.is_file():
            raise ValueError("Сначала загрузите мастер-промпт TXT или DOCX.")
        _, scenes = load_master_prompt(self.master_path)
        if not scenes:
            raise ValueError("В мастер-промпте нет сцен.")
        profile = self.profile_dir
        assets = self.assets_dir
        output = self.output_dir
        work_en, work_ru = self.render_work_dirs()

        if action == "render":
            aspect_ratio = validate_aspect_ratio(options.get("aspect_ratio"))
            fps = int(options.get("fps", 30))
            if aspect_ratio == "9:16":
                fps = SHORTS_FPS  # 1.15.48: Shorts are 1080×1920 at 30 fps
            if fps not in {24, 30, 60}:
                raise ValueError("Выберите частоту кадров 24, 30 или 60 fps.")
            try:
                threads = int(options.get("threads", 8))
            except (TypeError, ValueError) as exc:
                raise ValueError("Укажите число CPU-потоков от 1 до 32.") from exc
            if not 1 <= threads <= 32:
                raise ValueError("Укажите число CPU-потоков от 1 до 32.")
            encoder = str(options.get("encoder", "libx264"))
            if encoder not in VIDEO_ENCODERS:
                raise ValueError("Выберите CPU libx264, NVIDIA NVENC, Intel QSV или AMD AMF.")
            render_languages = self._render_languages(options)
            all_audio = find_audio_files(assets)
            timeline_plan = build_timeline_plan(
                scenes, fps, default_duration_sec=DEFAULT_FALLBACK_SCENE_SEC
            )
            image_files = find_images(assets)
            match_scene_images_from_paths(scenes, image_files)
            missing_images = [
                f"{item.scene.number:03d}"
                for item in timeline_plan.scheduled
                if not item.scene.image_path or not item.scene.image_path.is_file()
            ]
            if missing_images:
                active_scenes = [item.scene for item in timeline_plan.scheduled]
                matched_count = sum(1 for scene in active_scenes if scene.image_path and scene.image_path.is_file())
                diagnostics = (
                    f"Текущая папка проекта assets: {assets.resolve()}. Найдено поддерживаемых изображений: {len(image_files)}; "
                    f"для активных сцен сопоставлено: {matched_count}/{len(active_scenes)}."
                )
                if image_files:
                    examples = ", ".join(path.relative_to(assets).as_posix() for path in image_files[:8])
                    diagnostics += f" Примеры имён: {examples}. Имена должны содержать номер сцены (например, 001.png)."
                else:
                    diagnostics += " Допустимые форматы: PNG, JPG/JPEG, WebP, AVIF, HEIC, BMP, GIF, TIFF."
                raise ValueError("Не найдены фото сцен: " + ", ".join(missing_images) + ". " + diagnostics)

            match_scene_audio_from_paths(scenes, all_audio)
            active_voice_scenes = [item.scene for item in timeline_plan.scheduled if item.scene.narration.strip()]
            # Only English: the original single-video path (also accepts untagged legacy audio files).
            english_only = render_languages == ["en"]
            audio_maps = {code: match_scene_audio_language_from_paths(scenes, all_audio, code) for code in render_languages}
            # 1.15.54: scenes the user chose to leave without voice (and that have no audio) render without narration.
            silenced_by_code = {
                code: {number for number in self._voice_skipped_numbers(code) if number not in audio_maps[code]}
                for code in render_languages
            }
            if not english_only:
                pieces = []
                for code in render_languages:
                    missing = [
                        f"{scene.number:03d}" for scene in active_voice_scenes
                        if scene.number not in audio_maps[code] and scene.number not in silenced_by_code[code]
                    ]
                    if missing:
                        pieces.append(f"{language_name(code)}: " + ", ".join(missing))
                if pieces:
                    raise ValueError(
                        "Для каждого видео нужна отдельная озвучка на каждую озвучиваемую сцену. Нет аудио — "
                        + "; ".join(pieces)
                        + ". Сначала создайте озвучку на эти языки в очереди AI Studio."
                    )
            use_ready_text = self._parse_use_ready_text(options)
            per_language: dict[str, dict] = {}
            for code in render_languages:
                if english_only:
                    # Single-language render keeps the original matching (also accepts untagged legacy files).
                    cleaned_en = [
                        replace(scene, narration=clean_narration_for_tts(scene.narration) or scene.narration)
                        for scene in scenes
                    ]
                    per_language[code] = {
                        "audio": match_scene_audio(scenes, assets),
                        "scenes": self._silence_voice_scenes(cleaned_en, silenced_by_code[code]),
                    }
                    continue
                audio_map = audio_maps[code]
                if code == "en":
                    rendered_scenes = [
                        replace(scene, narration=clean_narration_for_tts(scene.narration) or scene.narration)
                        for scene in scenes
                    ]
                else:
                    narrations = (
                        self._ensure_translated_narrations(
                            [scene for scene in active_voice_scenes if scene.number not in silenced_by_code[code]],
                            code,
                            use_ready_text=True,
                        )
                        if use_ready_text
                        else self._ensure_translated_narrations(
                            [scene for scene in active_voice_scenes if scene.number not in silenced_by_code[code]],
                            code,
                        )
                    )
                    rendered_scenes = [
                        replace(
                            scene,
                            narration=clean_narration_for_tts(narrations.get(scene.number, scene.narration))
                            or narrations.get(scene.number, scene.narration),
                            audio_path=audio_map.get(scene.number),
                        )
                        for scene in scenes
                    ]
                    rendered_scenes = self._silence_voice_scenes(rendered_scenes, silenced_by_code[code])
                per_language[code] = {
                    "audio": [audio_map[item.scene.number] for item in timeline_plan.scheduled if item.scene.number in audio_map],
                    "scenes": rendered_scenes,
                }
            timing_reference = (
                [path for code in render_languages for path in per_language[code]["audio"]] if not english_only else None
            )
            try:
                ffmpeg, version = check_ffmpeg(options.get("ffmpeg") or find_ffmpeg(self.saved_ffmpeg_path() or None))
                validate_video_encoder(ffmpeg, encoder)
            except FFmpegError as exc:
                raise ValueError(str(exc)) from exc

            try:
                hook_duration = float(options.get("hook_duration_sec", 0) or 0)
                hook_max_scene = float(options.get("hook_max_scene_sec", 3.5) or 3.5)
                outro_duration = float(options.get("outro_duration_sec", 11.0) or 11.0)
                raw_pad_tail = options.get("audio_pad_tail_sec", DEFAULT_AUDIO_PAD_TAIL_SEC)
                audio_pad_tail = float(DEFAULT_AUDIO_PAD_TAIL_SEC if raw_pad_tail is None else raw_pad_tail)
            except (TypeError, ValueError) as exc:
                raise ValueError("Длительности хука, заставки и отступа аудио должны быть числами.") from exc
            if not (0 <= hook_duration <= 300) or not (0.5 <= hook_max_scene <= 10) or not (0 <= outro_duration <= 60):
                raise ValueError("Хук: 0–300 с; сцена в хуке: 0.5–10 с; заставка: 0–60 с.")
            if not (0.0 <= audio_pad_tail <= 2.0):
                raise ValueError("Хвостовой отступ аудио (audio_pad_tail_sec): от 0 до 2 секунд.")
            raw_audio_driven = options.get("audio_driven_duration", True)
            audio_driven = (
                raw_audio_driven.strip().lower() not in {"0", "false", "no", "off"}
                if isinstance(raw_audio_driven, str) else bool(raw_audio_driven)
            )
            raw_transition_mode = str(options.get("transition_mode") or "fade").strip().lower()
            if raw_transition_mode not in {"fade", "xfade"}:
                raise ValueError("Режим переходов (transition_mode): выберите 'fade' или 'xfade'.")
            try:
                framing_preset = validate_framing_preset(options.get("framing_preset") or "standard")
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
            outro_path = self._resolve_outro_path(options.get("outro_image_path"))
            music = self.music_options(options)
            shorts_settings = validate_shorts_options(options)
            render_options = {
                "width": SHORTS_WIDTH if aspect_ratio == "9:16" else int(options.get("width", 1280)),
                "height": SHORTS_HEIGHT if aspect_ratio == "9:16" else int(options.get("height", 720)),
                "aspect_ratio": aspect_ratio,
                "fps": fps,
                "zoom": float(options.get("zoom", 0.08)),
                "transition_sec": float(options.get("transition_sec", 0.4)),
                "transition_mode": raw_transition_mode,
                "audio_pad_tail_sec": audio_pad_tail,
                "audio_driven_duration": audio_driven,
                "encoder": encoder,
                "threads": threads,
                "hook_duration_sec": hook_duration,
                "hook_max_scene_sec": hook_max_scene,
                "framing_preset": framing_preset,
                "outro_image_path": outro_path,
                "outro_duration_sec": outro_duration,
                **music,
                "music_dir": self.music_dir,
                "music_cache_dir": self.music_cache_dir,
                "timing_reference_audio_files": timing_reference,
                "subtitle_style": str(options.get("subtitle_style", "karaoke")),
                "subtitle_color": str(options.get("subtitle_color", "#ff2a2a")),
                "subtitle_font": str(options.get("subtitle_font", "Arial Black")),
                "subtitle_size_scale": float(options.get("subtitle_size_scale", 100)),
                "subtitle_bottom_margin": float(options.get("subtitle_bottom_margin", 10.5)),
                "subtitle_text_color": str(options.get("subtitle_text_color", "#ffffff")),
                "subtitle_outline_color": str(options.get("subtitle_outline_color", "#000000")),
                "subtitle_outline_percent": float(options.get("subtitle_outline_percent", 20)),
                "subtitle_box_color": str(options.get("subtitle_box_color", "#000000")),
                "subtitle_box_opacity": float(options.get("subtitle_box_opacity", 40)),
                "word_align_models_dir": (
                    str(self.word_align_models_dir())
                    if word_align.status(self.word_align_models_dir())["installed"] else None
                ),
            }

            skip_existing = bool(options.get("skip_existing"))

            video_title = str(self.current_name or "").strip() or "Видео"
            safe_title = _safe_slug(video_title)
            render_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

            def render_task(log, progress, cancel):
                log(f"FFmpeg: {version} · encoder {encoder} · CPU/filter threads {threads}")
                total = len(render_languages)
                for index, code in enumerate(render_languages):
                    if index and cancel.is_set():
                        raise RenderError("Операция остановлена пользователем между языковыми версиями.")
                    if skip_existing and (output / final_video_name(code)).is_file():
                        log(f"{language_name(code)}: видео уже готово, пропускаю. Удалите его на вкладке «Главная», чтобы пересобрать.")
                        continue
                    tag = code.upper()
                    item = per_language[code]
                    render_output = output if code == "en" else output / ("russian_render" if code == "ru" else f"{code}_render")
                    work_dir = work_en if code == "en" else work_ru

                    def step_progress(phase, fraction, index=index, tag=tag):
                        if total == 1:
                            progress(phase, fraction * 100)
                        else:
                            progress(f"{tag} · {phase}", (index + fraction) * 100 / total)

                    result = render_project(
                        item["scenes"], render_output, ffmpeg=ffmpeg, audio_files=item["audio"],
                        log=log, progress=step_progress, cancel_event=cancel, work_dir=work_dir, **render_options,
                        audio_language=code, video_title=video_title,
                    )
                    _add_named_copy(Path(result["video"]), output / f"{safe_title}_{code}_{render_stamp}.mp4", log)
                    if code == "en":
                        log(f"Английское видео готово: {result['video']}")
                        continue
                    video = output / f"final_video_{code}.mp4"
                    os.replace(result["video"], video)
                    try:
                        manifest = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
                        manifest["video"] = str(video)
                        manifest["language"] = code
                        (output / f"render_manifest_{code}.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                    except (OSError, ValueError, TypeError):
                        pass
                    log(f"Видео «{language_name(code)}» готово: {video}")
                if aspect_ratio == "16:9" and shorts_settings["auto_slice_shorts"]:
                    for code in render_languages:  # 1.15.48: Shorts are cut after the 16:9 video is ready
                        source = output / final_video_name(code)
                        if source.is_file():
                            self._cut_shorts_file(
                                ffmpeg, source, code, shorts_settings, encoder,
                                outro_duration if outro_path else 0.0, log, cancel,
                            )

            job_name = (
                "FFmpeg · сборка видео: " + " + ".join(code.upper() for code in render_languages)
                if not english_only else "FFmpeg · сборка видео"
            )
            self.jobs.start(job_name, render_task)
            return

        if action == "shorts":
            settings = validate_shorts_options(options)
            name = str(options.get("video") or "final_video.mp4")
            if not re.fullmatch(r"final_video(_[a-z]{2})?\.mp4", name):
                raise ValueError("Выберите готовое видео для нарезки.")
            source = self.output_dir / name
            if not source.is_file():
                raise ValueError("Видео ещё не собрано: сначала соберите его на вкладке «Главная».")
            code = "en" if name == "final_video.mp4" else name[len("final_video_"):-len(".mp4")]
            try:
                ffmpeg, version = check_ffmpeg(options.get("ffmpeg") or find_ffmpeg(self.saved_ffmpeg_path() or None))
            except FFmpegError as exc:
                raise ValueError(str(exc)) from exc
            outro_sec = max(0.0, min(60.0, float(options.get("outro_sec", 11.0) or 0.0)))

            def shorts_task(log, progress, cancel):
                log(f"FFmpeg: {version}")
                files = self._cut_shorts_file(
                    ffmpeg, source, code, settings, "libx264", outro_sec, log, cancel,
                )
                progress("Нарезка Shorts завершена", 100)
                log(f"Готово Shorts: {len(files)} шт. в папке shorts.")

            self.jobs.start("FFmpeg · нарезка Shorts", shorts_task)
            return

        if action == "claude_export":
            aspect_ratio = validate_aspect_ratio(options.get("aspect_ratio"))
            fps = int(options.get("fps", 30))
            if aspect_ratio == "9:16":
                fps = SHORTS_FPS
            if fps not in {24, 30, 60}:
                raise ValueError("Выберите частоту кадров 24, 30 или 60 fps.")
            width = SHORTS_WIDTH if aspect_ratio == "9:16" else int(options.get("width", 1920))
            height = SHORTS_HEIGHT if aspect_ratio == "9:16" else int(options.get("height", 1080))
            framing_preset = validate_framing_preset(options.get("framing_preset") or "ken_burns_alternating")
            raw_transition_mode = str(options.get("transition_mode") or "xfade").strip().lower()
            if raw_transition_mode not in {"fade", "xfade"}:
                raw_transition_mode = "xfade"
            transition_sec = float(options.get("transition_sec", DEFAULT_CROSSFADE_SEC))
            raw_pad_tail = options.get("audio_pad_tail_sec", DEFAULT_AUDIO_PAD_TAIL_SEC)
            audio_pad_tail = float(DEFAULT_AUDIO_PAD_TAIL_SEC if raw_pad_tail is None else raw_pad_tail)
            pack_zip = bool(options.get("pack_zip", False))

            image_files = find_images(assets)
            match_scene_images_from_paths(scenes, image_files)
            timeline_plan = build_timeline_plan(scenes, fps, default_duration_sec=DEFAULT_FALLBACK_SCENE_SEC)
            missing_images = [
                f"{item.scene.number:03d}"
                for item in timeline_plan.scheduled
                if not item.scene.image_path or not item.scene.image_path.is_file()
            ]
            if missing_images:
                raise ValueError(
                    "Не найдены фото сцен для пакета Claude: " + ", ".join(missing_images) + ". Сначала подготовьте картинки всех активных сцен."
                )

            # Resolve preferred language for voiceover audio + voiceover_text
            raw_lang = str(options.get("language") or "").strip().lower()
            if not raw_lang:
                opt_langs = normalize_languages(options.get("languages") or [], include_source=False)
                native_langs = native_narration_languages(scenes)
                if opt_langs:
                    # Prefer a non-EN language if selected and present, else first selected
                    non_en = [c for c in opt_langs if c != "en"]
                    raw_lang = non_en[0] if non_en else opt_langs[0]
                elif native_langs:
                    raw_lang = native_langs[0]
                else:
                    raw_lang = "en"
            chosen_lang = raw_lang if raw_lang in VOICE_LANGUAGES else "en"

            all_audio = find_audio_files(assets)
            if chosen_lang == "en":
                match_scene_audio_from_paths(scenes, all_audio)
                audio_by_scene = {s.number: s.audio_path for s in scenes if s.audio_path and s.audio_path.is_file()}
            else:
                audio_by_scene = match_scene_audio_language_from_paths(scenes, all_audio, chosen_lang)
                if not audio_by_scene:
                    # Fallback to any matched scene audio if language subfolder has none yet
                    match_scene_audio_from_paths(scenes, all_audio)
                    audio_by_scene = {s.number: s.audio_path for s in scenes if s.audio_path and s.audio_path.is_file()}

            use_ready_text = self._parse_use_ready_text(options)
            narration_by_scene: dict[int, str] = {}
            if chosen_lang == "en":
                for s in scenes:
                    narration_by_scene[s.number] = s.narration
            else:
                cached = self._load_cached_translations(scenes, chosen_lang)
                for s in scenes:
                    native_txt = s.native_narration(chosen_lang) if hasattr(s, "native_narration") else ""
                    narration_by_scene[s.number] = native_txt or cached.get(s.number) or s.narration
                # If translator is installed and some scenes still lack translated text, translate cleanly
                missing_vo = [s for s in scenes if s.narration.strip() and not (s.native_narration(chosen_lang) or cached.get(s.number))]
                if missing_vo and not use_ready_text and is_language_installed(chosen_lang):
                    try:
                        extra = self._ensure_translated_narrations(missing_vo, chosen_lang)
                        narration_by_scene.update(extra)
                    except Exception:
                        pass

            ffmpeg_bin = find_ffmpeg(self.saved_ffmpeg_path() or None)
            project_title = str(self.current_name or "").strip() or "FlowBatch Project"
            target_project_dir = self.project_dir

            def claude_task(log, progress, cancel):
                export_claude_package(
                    project_name=project_title,
                    project_dir=target_project_dir,
                    scenes=scenes,
                    audio_by_scene=audio_by_scene,
                    narration_by_scene=narration_by_scene,
                    width=width,
                    height=height,
                    aspect_ratio=aspect_ratio,
                    fps=fps,
                    framing_preset=framing_preset,
                    transition_mode=raw_transition_mode,
                    transition_sec=transition_sec,
                    audio_pad_tail_sec=audio_pad_tail,
                    audio_driven_duration=True,
                    pack_zip=pack_zip,
                    ffmpeg=ffmpeg_bin,
                    log=log,
                    progress=progress,
                    cancel_event=cancel,
                )

            self.jobs.start(f"Claude · экспорт пакета ({chosen_lang.upper()})", claude_task)
            return

        raise ValueError("Неизвестный тип задачи.")


def _is_local_origin(origin: str) -> bool:
    """Requests without Origin come from tools on this machine; browser requests must come from loopback."""
    if not origin:
        return True
    return (urlparse(origin).hostname or "") in {"127.0.0.1", "localhost"}


class FlowBatchHandler(BaseHTTPRequestHandler):
    server_version = "FlowBatchLocal/1.16.8"

    @property
    def state(self) -> WebState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args) -> None:
        return

    def _send_bytes(self, data: bytes, content_type: str, status: int = 200, filename: str | None = None) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            response_path = urlparse(getattr(self, "path", "")).path
            if response_path.startswith(("/api/flow/", "/api/voice/", "/api/pipeline/navigation", "/api/pipeline/ack")) or response_path == "/api/extension/health":
                origin = self.headers.get("Origin", "")
                if origin.startswith("chrome-extension://"):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type")
            if filename:
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename)}")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # The browser may navigate away or cancel one of its polling fetches.
            # This is a normal client disconnect, not an application error.
            self.close_connection = True

    def _send_api_error(self, exc: BaseException, method: str, path: str | None = None) -> None:
        path = path if path is not None else urlparse(self.path).path
        self.state.record_request_error(exc, method, path)
        status, payload = api_error_payload(exc)
        try:
            self._send_json(payload, status)
        except Exception:  # the client may already be gone
            pass

    def _send_json(self, payload: dict, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(data, "application/json; charset=utf-8", status)

    def _read_json(self, max_bytes: int = 2 * 1024 * 1024) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > max_bytes:
            raise ValueError("JSON-запрос слишком большой.")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Ожидается JSON-объект.")
        return data

    def do_OPTIONS(self) -> None:
        options_path = urlparse(self.path).path
        if not (options_path.startswith(("/api/flow/", "/api/voice/", "/api/pipeline/navigation", "/api/pipeline/ack")) or options_path == "/api/extension/health"):
            self.send_error(404)
            return
        origin = self.headers.get("Origin", "")
        if not origin.startswith("chrome-extension://"):
            self.send_error(403)
            return
        try:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            if self.headers.get("Access-Control-Request-Private-Network", "").lower() == "true":
                self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def do_GET(self) -> None:
        try:
            self._route_get()
        except Exception as exc:  # noqa: BLE001 - every failure leaves as JSON with a real status code
            self._send_api_error(exc, "GET")

    def _route_get(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/extension/screenshot/pending":
            self._send_json(self.state.pending_extension_screenshot())
            return
        if parsed.path == "/api/app/update":
            self._send_json(self.state.app_update_status(refresh="refresh=1" in (parsed.query or "")))
            return
        if parsed.path == "/api/errors":
            limit = int(parse_qs(parsed.query).get("limit", ["200"])[0] or 200)
            self._send_json({
                "count": self.state.errors.count(),
                "items": list(reversed(self.state.errors.recent(limit))),
                "text": self.state.errors.as_text(),
            })
            return
        if parsed.path == "/api/errors/download":
            name = f"flowbatch_errors_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
            self._send_bytes(self.state.errors.as_text().encode("utf-8"), "text/plain; charset=utf-8", filename=name)
            return
        if parsed.path in {"/", "/index.html"}:
            try:
                self._send_bytes(UI_PATH.read_bytes(), "text/html; charset=utf-8")
            except OSError:
                self._send_json({"error": "Не найден webui/index.html"}, 500)
            return
        if parsed.path == "/api/extension/health":
            self._send_json({"ok": True, "service": "FlowBatch Studio"})
            return
        if parsed.path == "/api/flow/status":
            self._send_json(self.state.flow_queue_snapshot(touch_extension=True))
            return
        if parsed.path == "/api/flow/next":
            self._send_json(self.state.next_flow_prompt())
            return
        if parsed.path == "/api/flow/reference":
            self._send_json({"ok": True, **self.state.flow_reference_payload()})
            return
        if parsed.path == "/api/flow/reference/preview":
            active = self.state._active_flow_ref_path()
            if active is None or not active.is_file():
                self._send_json({"error": "Референс персонажа не загружен."}, 404)
                return
            mime = mimetypes.guess_type(active.name)[0] or "image/png"
            self._send_bytes(active.read_bytes(), mime)
            return
        if parsed.path == "/api/edge-voice/voices":
            self._send_json({"ok": True, **self.state.edge_voice_snapshot()})
            return
        if parsed.path == "/api/voice/status":
            self._send_json(self.state.voice_queue_snapshot(touch_extension=True))
            return
        if parsed.path == "/api/voice/next":
            self._send_json(self.state.next_voice_item())
            return
        if parsed.path == "/api/shorts":
            self._send_json({"ok": True, **self.state.shorts_status()})
            return
        if parsed.path == "/api/claude-export/status":
            self._send_json({"ok": True, **self.state.claude_export_snapshot()})
            return
        if parsed.path == "/api/claude-export/prompt":
            p = (self.state.project_dir / "claude_export" / "CLAUDE_PROMPT.txt").resolve()
            if not p.is_file():
                self._send_json({"ok": False, "error": "CLAUDE_PROMPT.txt ещё не собран."}, 404)
                return
            self._send_json({"ok": True, "prompt": p.read_text(encoding="utf-8")})
            return
        if parsed.path == "/api/claude-export/file":
            query = parse_qs(parsed.query)
            kind = str(query.get("kind", [""])[0] or "").strip().lower()
            try:
                proj_root = self.state.project_dir.resolve()
                if kind == "manifest":
                    file_path = (proj_root / "claude_export" / "manifest.json").resolve()
                elif kind == "prompt":
                    file_path = (proj_root / "claude_export" / "CLAUDE_PROMPT.txt").resolve()
                elif kind == "zip":
                    zips = sorted(proj_root.glob("*_claude_pack.zip"), key=lambda z: z.stat().st_mtime, reverse=True)
                    if not zips:
                        raise FileNotFoundError
                    file_path = zips[0].resolve()
                else:
                    raise FileNotFoundError
                if proj_root not in file_path.parents or not file_path.is_file():
                    raise FileNotFoundError
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(file_path.name)[0] or "application/octet-stream")
                self.send_header("Content-Length", str(file_path.stat().st_size))
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(file_path.name)}")
                self.end_headers()
                with file_path.open("rb") as src:
                    shutil.copyfileobj(src, self.wfile)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            except Exception:
                self._send_json({"error": "Файл экспорта Claude не найден."}, 404)
            return
        if parsed.path == "/api/subtitles/alignment":
            self._send_json({"ok": True, **self.state.word_align_status()})
            return
        if parsed.path == "/api/voice/languages":
            self._send_json(self.state.voice_language_catalog())
            return
        if parsed.path == "/api/state":
            self._send_json(self.state.state_snapshot())
            return
        if parsed.path == "/api/pipeline":
            self._send_json({"ok": True, "pipeline": self.state.pipeline.snapshot()})
            return
        if parsed.path == "/api/telegram":
            self._send_json({"ok": True, "telegram": self.state.telegram_status()})
            return
        if parsed.path == "/api/pipeline/navigation":
            self._send_json({"ok": True, "navigation": self.state.pipeline.navigation_request()})
            return
        if parsed.path == "/api/prompts":
            try:
                if not self.state.master_path.is_file():
                    raise ValueError("Сначала загрузите мастер-промпт TXT или DOCX.")
                _, parsed_scenes = load_master_prompt(self.state.master_path)
                self._send_json({
                    "prompts": [
                        {"number": scene.number, "prompt": _image_prompt(scene.prompt), "narration": scene.narration}
                        for scene in parsed_scenes
                    ]
                })
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        if parsed.path == "/api/music/status":
            try:
                self._send_json(self.state.music_status())
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)
            return
        if parsed.path == "/api/music/preview":
            query = parse_qs(parsed.query)
            try:
                path = self.state.music_preview_file(query.get("preset", ["epic_drone"])[0], query.get("track", [""])[0])
                data = path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            except (MusicError, ValueError) as exc:
                self._send_json({"error": str(exc)}, 400)
            return
        if parsed.path == "/api/file":
            query = parse_qs(parsed.query)
            try:
                name = _safe_relative(query.get("name", [""])[0])
                file_path = (self.state.output_dir / name).resolve()
                root = self.state.output_dir.resolve()
                if root not in file_path.parents or not file_path.is_file():
                    raise FileNotFoundError
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(file_path.name)[0] or "application/octet-stream")
                self.send_header("Content-Length", str(file_path.stat().st_size))
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(file_path.name)}")
                self.end_headers()
                with file_path.open("rb") as src:
                    shutil.copyfileobj(src, self.wfile)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
                return
            except Exception:
                self._send_json({"error": "Файл не найден."}, 404)
            return
        if parsed.path == "/api/project-asset":
            # A scene's voice file or picture (1.16.0: scene thumbnails) from the project's assets folder.
            try:
                rel = _safe_relative(parse_qs(parsed.query).get("path", [""])[0])
                root = self.state.assets_dir.resolve()
                file_path = (root / rel).resolve()
                suffix = file_path.suffix.lower()
                if root not in file_path.parents or not file_path.is_file() or suffix not in (AUDIO_EXTENSIONS | IMAGE_EXTENSIONS):
                    raise FileNotFoundError
                fallback_type = "image/jpeg" if suffix in IMAGE_EXTENSIONS else "audio/wav"
                stat = file_path.stat()
                # 1.16.1: the tag changes when a picture is regenerated (new mtime or size), so the browser
                # never shows an old thumbnail; an unchanged picture answers 304 without its bytes.
                etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(file_path.name)[0] or fallback_type)
                self.send_header("Content-Length", str(stat.st_size))
                self.send_header("Cache-Control", "no-cache")
                self.send_header("ETag", etag)
                self.end_headers()
                with file_path.open("rb") as src:
                    shutil.copyfileobj(src, self.wfile)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
                return
            except Exception:
                self._send_json({"error": "Аудио не найдено."}, 404)
            return
        if parsed.path == "/api/preview":
            query = parse_qs(parsed.query)
            try:
                name = _safe_relative(query.get("name", ["final_video.mp4"])[0])
                file_path = (self.state.output_dir / name).resolve()
                root = self.state.output_dir.resolve()
                if root not in file_path.parents or not file_path.is_file():
                    raise FileNotFoundError
                size = file_path.stat().st_size
                range_header = self.headers.get("Range", "")
                start, end, status = 0, max(0, size - 1), 200
                if range_header:
                    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
                    if not match or size == 0:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    left, right = match.groups()
                    if left:
                        start = int(left)
                        end = int(right) if right else size - 1
                    else:
                        length = int(right or 0)
                        start = max(0, size - length)
                        end = size - 1
                    if start >= size or end < start:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    end = min(end, size - 1)
                    status = 206
                length = max(0, end - start + 1)
                self.send_response(status)
                self.send_header("Content-Type", mimetypes.guess_type(file_path.name)[0] or "video/mp4")
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with file_path.open("rb") as src:
                    src.seek(start)
                    remaining = length
                    while remaining:
                        chunk = src.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
                return
            except Exception:
                self._send_json({"error": "Предпросмотр пока недоступен."}, 404)
            return
        self._send_json({"error": "Не найдено."}, 404)

    def _handle_shutdown(self) -> None:
        """POST /api/shutdown (1.16.2): stop all work, answer the page, then end the process.

        Requires the custom header X-FlowBatch-Action: a cross-site page cannot set it without a
        CORS preflight, which this server never grants. Without confirm=true, active work is only reported.
        """
        if self.headers.get("X-FlowBatch-Action") != "shutdown" or not _is_local_origin(self.headers.get("Origin", "")):
            self._send_json({"ok": False, "error": "Запрос на остановку отклонён."}, status=403)
            return
        data = self._read_json(max_bytes=4096)
        busy = self.state.shutdown_blockers()
        if busy and not data.get("confirm"):
            self._send_json({"ok": False, "needs_confirmation": True, "busy": busy})
            return
        report = self.state.shutdown_studio()
        self._send_json({"ok": True, "stopped": report})
        timer = threading.Timer(0.3, os._exit, args=(0,))  # after the response has left the socket
        timer.daemon = True
        timer.start()

    def _handle_app_update(self) -> None:
        """POST /api/app/update/install (1.16.2): download the release, stop this studio, start the installer helper.

        Same protection as /api/shutdown: the custom header and a local Origin. Without confirm=true, active work is
        only reported. The helper (the new exe) copies itself over the installed copy and starts it again."""
        if self.headers.get("X-FlowBatch-Action") != "update" or not _is_local_origin(self.headers.get("Origin", "")):
            self._send_json({"ok": False, "error": "Запрос на обновление отклонён."}, status=403)
            return
        data = self._read_json(max_bytes=4096)
        busy = self.state.shutdown_blockers()
        if busy and not data.get("confirm"):
            self._send_json({"ok": False, "needs_confirmation": True, "busy": busy})
            return
        try:
            answer = self.state.start_app_update()
        except (ValueError, UpdateError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        self._send_json({"ok": True, "updating": True, **answer})
        timer = threading.Timer(0.3, os._exit, args=(0,))  # the helper waits for this process to be gone
        timer.daemon = True
        timer.start()

    def do_POST(self) -> None:
        try:
            self._route_post()
        except Exception as exc:  # noqa: BLE001 - every failure leaves as JSON with a real status code
            self._send_api_error(exc, "POST")

    def _route_post(self) -> None:
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/shutdown":
                self._handle_shutdown()
                return
            if parsed.path == "/api/app/update/install":
                self._handle_app_update()
                return
            if parsed.path == "/api/errors/clear":
                self.state.errors.clear()
                self._send_json({"ok": True})
                return
            if parsed.path == "/api/errors/client":
                # Red messages shown in the program page are recorded here, so nothing the user saw is lost.
                data = self._read_json(max_bytes=16 * 1024)
                message = str(data.get("message") or "")[:1500]
                if message and not self.state.errors.seen_recently(message):
                    self.state.record_error(
                        str(data.get("source") or "интерфейс")[:60],
                        message,
                        str(data.get("details") or "")[:2000],
                    )
                self._send_json({"ok": True})
                return
            if parsed.path == "/api/subtitles/alignment/install":
                self._send_json({"ok": True, **self.state.start_word_align_install()})
                return
            if parsed.path == "/api/subtitles/alignment/remove":
                self._send_json({"ok": True, **self.state.remove_word_align()})
                return
            if parsed.path == "/api/outputs/delete":
                data = self._read_json()
                self._send_json({"ok": True, **self.state.delete_final_video(str(data.get("name") or ""))})
                return
            if parsed.path == "/api/voice/languages/install":
                data = self._read_json()
                self._send_json({"ok": True, **self.state.start_language_install(str(data.get("language") or ""))})
                return
            if parsed.path == "/api/chatterbox/profiles/upload":
                query = parse_qs(parsed.query)
                name = query.get("name", [""])[0]
                language = query.get("language", [""])[0]
                filename = query.get("filename", [""])[0]
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length <= 0 or length > 200 * 1024 * 1024:
                    raise ValueError("Файл голоса должен быть непустым и не больше 200 МБ.")
                suffix = Path(filename).suffix.lower() or ".wav"
                with tempfile.TemporaryDirectory() as temporary:
                    source = Path(temporary) / f"voice{suffix}"
                    remaining = length
                    with source.open("wb") as handle:
                        while remaining:
                            chunk = self.rfile.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise ValueError("Загрузка оборвалась до получения всего файла.")
                            handle.write(chunk)
                            remaining -= len(chunk)
                    result = self.state.create_chatterbox_profile(name, language, source)
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/chatterbox/profiles/delete":
                data = self._read_json()
                self._send_json({"ok": True, **self.state.delete_chatterbox_profile(str(data.get("id") or ""))})
                return
            if parsed.path == "/api/chatterbox/profile-audio":
                data = self._read_json()
                self._send_json({"ok": True, **self.state.chatterbox_profile_audio(str(data.get("id") or ""))})
                return
            if parsed.path == "/api/local-voice/install":
                self._send_json({"ok": True, **self.state.install_local_voice()})
                return
            if parsed.path == "/api/local-voice/start":
                data = self._read_json()
                self._send_json({"ok": True, **self.state.start_local_voice(data)})
                return
            if parsed.path == "/api/local-voice/stop":
                self._send_json({"ok": True, **self.state.stop_local_voice()})
                return
            if parsed.path == "/api/edge-voice/start":
                data = self._read_json()
                self._send_json({"ok": True, **self.state.start_edge_voice(data)})
                return
            if parsed.path == "/api/edge-voice/stop":
                self._send_json({"ok": True, **self.state.stop_local_voice()})
                return
            if parsed.path == "/api/flow/reference/settings":
                data = self._read_json()
                self._send_json({"ok": True, "reference": self.state.save_flow_ref_settings(data)})
                return
            if parsed.path == "/api/flow/reference/clear":
                data = self._read_json()
                which = str(data.get("which") or "all").strip().lower()
                self._send_json({"ok": True, "reference": self.state.clear_flow_reference(which)})
                return
            if parsed.path == "/api/voice/plan":
                data = self._read_json()
                # "Nothing to add" is a normal answer for the plan (the page asks it on every settings change).
                result = self.state.plan_voice_queue(data, allow_empty=True)
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/voice/queue":
                data = self._read_json()
                if not data.get("plan_token"):
                    raise ValueError("Сначала запросите план озвучки и подтвердите количество TTS-запросов и диапазоны сцен.")
                result = self.state.start_voice_queue(data)
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/voice/stop":
                result = self.state.stop_voice_queue()
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/voice/retry":
                result = self.state.retry_held_voice_scene()
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/voice/continue":
                result = self.state.continue_held_voice_scene()
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/extension/screenshot":
                result = self.state.receive_extension_screenshot(self._read_json())
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/extension/screenshot/failed":
                self._send_json(self.state.fail_extension_screenshot(self._read_json()))
                return
            if parsed.path == "/api/voice/skipped/clear":
                self._read_json()
                self._send_json({"ok": True, **self.state.clear_voice_skipped()})
                return
            if parsed.path == "/api/voice/requeue":
                data = self._read_json()
                result = self.state.requeue_voice_batch(
                    str(data.get("batch_id", "") or ""), str(data.get("language", "en") or "en"), str(data.get("message", "") or "")
                )
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/voice/report-batch":
                data = self._read_json(max_bytes=64 * 1024 * 1024)
                result = self.state.report_voice_batch_result(
                    str(data.get("batch_id", "")),
                    str(data.get("result", "")),
                    language=str(data.get("language", "en")),
                    segments=data.get("segments"),
                    message=str(data.get("message", "")),
                    split_quality=str(data.get("split_quality", "")),
                )
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/voice/report":
                data = self._read_json(max_bytes=64 * 1024 * 1024)
                result = self.state.report_voice_result(
                    int(data.get("number", 0)),
                    str(data.get("result", "")),
                    language=str(data.get("language", "en")),
                    audio_base64=str(data.get("audio_base64", "")),
                    mime=str(data.get("mime", "audio/wav")),
                    ext=str(data.get("ext", "wav")),
                    message=str(data.get("message", "")),
                )
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/flow/queue":
                data = self._read_json()
                result = self.state.start_flow_queue(data)
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/flow/log":
                data = self._read_json()
                raw_num = data.get("number")
                result = self.state.log_flow_step(
                    int(raw_num) if raw_num is not None else None,
                    str(data.get("stage", "") or ""),
                    str(data.get("message", "") or ""),
                )
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/flow/diagnostic":
                data = self._read_json(max_bytes=12 * 1024 * 1024)
                result = self.state.save_flow_diagnostic(
                    int(data.get("number", 0) or 0),
                    str(data.get("stage", "") or ""),
                    reason=str(data.get("reason", "") or ""),
                    screenshot_data_url=str(data.get("screenshot", "") or ""),
                    dom_summary=str(data.get("html", "") or ""),
                    page_url=str(data.get("url", "") or ""),
                )
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/flow/stop":
                result = self.state.stop_flow_queue()
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/flow/retry":
                result = self.state.retry_current_flow()
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/flow/requeue":
                data = self._read_json()
                result = self.state.requeue_flow_scene(
                    int(data.get("number", 0)), str(data.get("lease_id", "") or ""), str(data.get("message", "") or "")
                )
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/flow/image":
                origin = self.headers.get("Origin", "")
                if not origin.startswith("chrome-extension://") or not urlparse(origin).netloc:
                    raise ValueError("Сохранять результат Flow может только установленное расширение FlowBatch.")
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length <= 0 or length > MAX_FLOW_IMAGE_BYTES:
                    raise ValueError("Размер Flow-изображения должен быть больше нуля и не превышать 24 МиБ.")
                number = int(parse_qs(parsed.query).get("number", ["0"])[0])
                chunks = []
                remaining = length
                while remaining:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise ValueError("Передача изображения Flow оборвалась до получения всего файла.")
                    chunks.append(chunk)
                    remaining -= len(chunk)
                lease_id = parse_qs(parsed.query).get("lease_id", [""])[0]
                result = self.state.save_flow_image(
                    number, b"".join(chunks), self.headers.get("Content-Type", ""), lease_id=lease_id
                )
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/flow/report":
                data = self._read_json()
                result = self.state.report_flow_result(
                    int(data.get("number", 0)),
                    str(data.get("result", "")),
                    str(data.get("message", "")),
                    retryable=data.get("retryable") is True,
                    attempt=int(data.get("attempt", 0)),
                    lease_id=str(data.get("lease_id", "") or ""),
                )
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/assets/delete":
                data = self._read_json()
                result = self.state.delete_generated_media(data.get("kind", ""), data.get("number"))
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/project/create":
                data = self._read_json()
                project = self.state.create_project(data.get("name", ""))
                self._send_json({"ok": True, "project": project})
                return
            if parsed.path == "/api/project/delete":
                data = self._read_json()
                result = self.state.delete_project(data.get("slug", ""), data.get("confirmation", ""))
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/project":
                data = self._read_json()
                project = self.state.open_project(data["slug"]) if data.get("slug") else self.state.select_project(data.get("name", "Мой проект"))
                self._send_json({"ok": True, "project": project})
                return
            if parsed.path == "/api/upload":
                query = parse_qs(parsed.query)
                kind = query.get("kind", [""])[0]
                filename = query.get("filename", [""])[0]
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length <= 0 or length > MAX_UPLOAD_BYTES:
                    raise ValueError("Размер файла должен быть больше нуля и не превышать 1,5 ГБ.")
                with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as payload:
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise ValueError("Загрузка оборвалась до получения всего файла.")
                        payload.write(chunk)
                        remaining -= len(chunk)
                    payload.seek(0)
                    result = self.state.save_upload_stream(kind, filename, payload, length)
                self.state.jobs.log(f"Файл загружен: {result['saved']} · {result['size'] / 1048576:.1f} МБ.")
                self._send_json({"ok": True, **result})
                return
            if parsed.path == "/api/ffmpeg/path":
                data = self._read_json()
                self._send_json({"ok": True, "ffmpeg": self.state.set_ffmpeg_path(str(data.get("path", "")))})
                return
            if parsed.path == "/api/data-dir/pick":
                self._send_json({"ok": True, **self.state.pick_storage_dir()})
                return
            if parsed.path == "/api/data-dir":
                data = self._read_json()
                self._send_json({"ok": True, "data_dir": self.state.set_data_dir(str(data.get("path", "")))})
                return
            if parsed.path == "/api/pipeline/start":
                data = self._read_json()
                self._send_json({"ok": True, "pipeline": self.state.pipeline_start_request(data)})
                return
            if parsed.path == "/api/telegram/token":
                data = self._read_json()
                self._send_json({"ok": True, "telegram": self.state.telegram_set_token(str(data.get("token", "")))})
                return
            if parsed.path == "/api/telegram/unpair":
                self._send_json({"ok": True, "telegram": self.state.telegram_unpair()})
                return
            if parsed.path == "/api/telegram/new-code":
                self._send_json({"ok": True, "telegram": self.state.telegram_new_code()})
                return
            if parsed.path == "/api/pipeline/ack":
                data = self._read_json()
                self._send_json({"ok": True, **self.state.pipeline.acknowledge_navigation(int(data.get("seq", 0)))})
                return
            if parsed.path == "/api/pipeline/stop":
                self._send_json({"ok": True, "pipeline": self.state.pipeline.stop()})
                return
            if parsed.path == "/api/ffmpeg/recheck":
                self.state.recheck_ffmpeg()
                self._send_json({"ok": True})
                return
            if parsed.path == "/api/task":
                data = self._read_json()
                self.state.start_task(str(data.get("action", "")), data.get("options") or {})
                self._send_json({"ok": True})
                return
            if parsed.path == "/api/claude-export/open-folder":
                self._send_json({"ok": True, **self.state.open_claude_export_folder()})
                return
            if parsed.path == "/api/stop":
                self.state.jobs.stop()
                self._send_json({"ok": True})
                return
            if parsed.path == "/api/auth/start":
                data = self._read_json()
                self.state.start_signin(str(data.get("service", "flow")))
                self._send_json({"ok": True})
                return
            if parsed.path == "/api/auth/finish":
                self.state.finish_signin()
                self._send_json({"ok": True})
                return
            self._send_json({"ok": False, "error": "Не найдено."}, 404)
        except Exception as exc:
            self._send_api_error(exc, "POST", parsed.path)


# Local ports FlowBatch may use, in order. The Chrome extension probes the same list (and the
# manifest lists the same origins), so a fallback port is still found automatically.
LOCAL_PORTS: tuple[int, ...] = (8765, 8766, 8767, 8768, 8769, 8770, 8080)


def _port_bind_message(host: str, port: int, exc: OSError) -> str:
    code = getattr(exc, "winerror", None) or exc.errno
    detail = f"[WinError {code}] {exc.strerror or exc}" if getattr(exc, "winerror", None) else str(exc)
    if code in (10013, 13):
        cause = (
            "Windows запретила доступ к этому порту. Обычно порт входит в зарезервированный диапазон "
            "(Hyper-V, WSL, Docker) или его перехватила защитная программа."
        )
    elif code in (10048, 98):
        cause = "Порт уже занят другой программой или другой копией FlowBatch."
    else:
        cause = "Не удалось открыть локальный порт."
    return (
        f"Не удалось занять порт {port} на {host}: {detail}. {cause}\n"
        "Что сделать:\n"
        f"  1) Закройте другую копию FlowBatch и программы на этом порту; проверка: netstat -ano | findstr :{port}\n"
        "  2) Проверьте зарезервированные порты (cmd): netsh interface ipv4 show excludedportrange protocol=tcp\n"
        "  3) Закройте FlowBatch Studio и запустите FlowBatchStudio.exe снова: программа сама попробует порты "
        + ", ".join(str(item) for item in LOCAL_PORTS)
        + ".\n"
        "Если закрыты все эти порты, сообщите вывод команды из пункта 2."
    )


def _bind_first_free_port(host: str, port: int, explicit: bool) -> tuple[ThreadingHTTPServer, int]:
    """Bind the requested port; without an explicit --port, fall back to the other LOCAL_PORTS.

    Windows can reserve or block a port (WinError 10013) or another program can hold it (10048).
    An explicit --port is never changed silently.
    """
    candidates = [port] if explicit else [port] + [item for item in LOCAL_PORTS if item != port]
    first_error: OSError | None = None
    for candidate in candidates:
        try:
            return ThreadingHTTPServer((host, candidate), FlowBatchHandler), candidate
        except OSError as exc:
            first_error = first_error or exc
    assert first_error is not None
    if explicit:
        raise RuntimeError(_port_bind_message(host, port, first_error)) from first_error
    raise RuntimeError(
        _port_bind_message(host, port, first_error)
        + f"\nПробовались порты: {', '.join(str(item) for item in candidates)}."
    ) from first_error


def serve(
    host: str = "127.0.0.1",
    port: int = 8766,
    workspace: str | Path | None = None,
    open_browser: bool = True,
    explicit_port: bool = True,
    pin_on_top: bool = False,
) -> None:
    data_dir = Path(workspace or (Path.home() / "FlowBatchStudioData"))
    state = WebState(data_dir)
    server, port = _bind_first_free_port(host, port, explicit_port)
    server.daemon_threads = True
    server.state = state  # type: ignore[attr-defined]
    url_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    url = f"http://{url_host}:{port}/"
    print(f"FlowBatch Studio web GUI: {url}", flush=True)
    if port != LOCAL_PORTS[0] and not explicit_port:
        print(
            f"Порт {LOCAL_PORTS[0]} занят или закрыт Windows; FlowBatch открыт на порту {port}. "
            "Расширение Chrome проверит этот порт автоматически.",
            flush=True,
        )
    print(f"Workspace: {data_dir.resolve()}", flush=True)
    if open_browser:
        threading.Timer(0.75, lambda: open_program_window(url, pin_on_top=pin_on_top)).start()
    try:
        server.serve_forever(poll_interval=0.35)
    except KeyboardInterrupt:
        print("Stopping FlowBatch Studio…", flush=True)
    finally:
        state.finish_signin()
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="FlowBatch Studio browser GUI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--topmost", action="store_true", help="Открыть программу отдельным окном поверх других приложений (Windows)")
    args = parser.parse_args()
    serve(args.host, args.port, args.workspace, not args.no_open, pin_on_top=args.topmost)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
