"""Voice profiles for the local Chatterbox voice-over.

A profile is one short clean recording of a voice (6–15 seconds of speech is best).
The user drops a file into the app; FlowBatch creates the folder, converts the file
to a reference WAV and writes profile.json. Nothing has to be arranged by hand.

Chatterbox has no built-in voice list: the reference recording decides how the voice
sounds, so a profile is the only "trained" voice the app knows about. Profiles are
stored under <program folder>/tts_local/chatterbox/profiles/<id>/.

Stress for Russian is added with ruaccent (CPU) and written as an accent mark after
the stressed vowel, which is the form that sounded best in the tests.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
import wave
from pathlib import Path
from typing import Callable

# The 23 languages of Chatterbox Multilingual (ChatterboxMultilingualTTS.get_supported_languages).
CHATTERBOX_LANGUAGES: dict[str, str] = {
    "ar": "Арабский",
    "da": "Датский",
    "de": "Немецкий",
    "el": "Греческий",
    "en": "Английский",
    "es": "Испанский",
    "fi": "Финский",
    "fr": "Французский",
    "he": "Иврит",
    "hi": "Хинди",
    "it": "Итальянский",
    "ja": "Японский",
    "ko": "Корейский",
    "ms": "Малайский",
    "nl": "Нидерландский",
    "no": "Норвежский",
    "pl": "Польский",
    "pt": "Португальский",
    "ru": "Русский",
    "sv": "Шведский",
    "sw": "Суахили",
    "tr": "Турецкий",
    "zh": "Китайский",
}

# Languages Chatterbox does not support natively (ResembleAI/chatterbox 0.1.7 has 23 language tokens and lacks `uk`).
NOT_SUPPORTED_NOTE = {
    "uk": "Украинский не входит в 23 нативных языка модели Chatterbox: используйте нейросетевые голоса Edge-TTS (uk-UA-OstapNeural / uk-UA-PolinaNeural) или Google AI Studio.",
}

MIN_SECONDS = 3.0
MAX_SECONDS = 30.0
RECOMMENDED_MIN_SECONDS = 6.0
RECOMMENDED_MAX_SECONDS = 15.0
MAX_NAME_LENGTH = 60
ALLOWED_SUFFIXES = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac"}

_VOWELS = "аеёиоуыэюяАЕЁИОУЫЭЮЯ"
_PLUS_STRESS = re.compile("\\+([" + _VOWELS + "])")


class ProfileError(ValueError):
    """A profile could not be created or read; the message is shown to the user."""


def language_choices() -> list[dict]:
    """Languages for the UI, sorted by name, with the Ukrainian note at the end."""
    items = [{"code": code, "name": name} for code, name in CHATTERBOX_LANGUAGES.items()]
    items.sort(key=lambda item: item["name"])
    return items


def unsupported_languages() -> list[dict]:
    return [{"code": code, "note": note} for code, note in NOT_SUPPORTED_NOTE.items()]


def stress_to_accent(text: str) -> str:
    """Turn ruaccent's «+гласная» marks into «гласная + combining acute»."""
    return _PLUS_STRESS.sub(lambda match: match.group(1) + "\u0301", text)


def wav_duration_seconds(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as wav:
            frames = wav.getnframes()
            rate = wav.getframerate()
    except (wave.Error, EOFError, OSError) as exc:
        raise ProfileError(f"Не удалось прочитать аудио: {exc}") from exc
    if rate <= 0:
        raise ProfileError("Не удалось определить частоту дискретизации файла.")
    return frames / rate


def convert_to_reference_wav(ffmpeg: str, source: Path, target: Path) -> None:
    """Mono 24 kHz WAV, the rate Chatterbox writes. Any format ffmpeg reads is accepted."""
    result = subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-i", str(source), "-vn", "-ac", "1", "-ar", "24000", "-acodec", "pcm_s16le", str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    if result.returncode != 0 or not Path(target).is_file():
        tail = [row for row in (result.stderr or "").splitlines() if row.strip()][-2:]
        raise ProfileError("Не удалось прочитать аудиофайл: " + (" ".join(tail) or "неизвестная ошибка ffmpeg"))


def slugify(name: str) -> str:
    """Folder-safe id part: letters and digits from any alphabet, dashes between words."""
    cleaned = re.sub(r"[^\w\s-]", "", name, flags=re.UNICODE).strip().lower()
    cleaned = re.sub(r"[\s_-]+", "-", cleaned)
    return cleaned[:40].strip("-") or "voice"


class ProfileStore:
    """Creates, lists and deletes voice profiles under one folder."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.profiles_dir = self.root / "chatterbox" / "profiles"

    # ----- reading -------------------------------------------------------
    def list(self) -> list[dict]:
        if not self.profiles_dir.is_dir():
            return []
        profiles = []
        for folder in sorted(self.profiles_dir.iterdir()):
            meta = self._read_meta(folder)
            if meta is not None:
                profiles.append(meta)
        profiles.sort(key=lambda item: item.get("created", 0))
        return profiles

    def get(self, profile_id: str) -> dict:
        folder = self._folder(profile_id)
        meta = self._read_meta(folder)
        if meta is None:
            raise ProfileError("Профиль не найден.")
        return meta

    def reference_path(self, profile_id: str) -> Path:
        folder = self._folder(profile_id)
        reference = folder / "reference.wav"
        if not reference.is_file():
            raise ProfileError("В профиле нет файла эталона.")
        return reference

    # ----- writing -------------------------------------------------------
    def create(
        self,
        name: str,
        language: str,
        source: Path,
        convert_to_wav: Callable[[Path, Path], None],
    ) -> dict:
        """Create a profile from a dropped file.

        convert_to_wav(source, target) must write a mono WAV to target (the app passes
        its ffmpeg conversion here); the duration is checked on the result.
        """
        clean_name = (name or "").strip()
        if not clean_name:
            raise ProfileError("Введите название голоса.")
        if len(clean_name) > MAX_NAME_LENGTH:
            raise ProfileError(f"Название длиннее {MAX_NAME_LENGTH} символов.")
        code = (language or "").strip().lower()
        if code not in CHATTERBOX_LANGUAGES:
            raise ProfileError("Выберите язык из списка поддерживаемых Chatterbox.")
        source = Path(source)
        if source.suffix.lower() not in ALLOWED_SUFFIXES:
            raise ProfileError("Нужен аудиофайл: WAV, MP3, M4A, FLAC, OGG или OPUS.")
        if not source.is_file():
            raise ProfileError("Файл не найден.")

        profile_id = f"{slugify(clean_name)}-{uuid.uuid4().hex[:6]}"
        folder = self.profiles_dir / profile_id
        folder.mkdir(parents=True, exist_ok=False)
        reference = folder / "reference.wav"
        try:
            convert_to_wav(source, reference)
            if not reference.is_file():
                raise ProfileError("Не удалось подготовить эталон из файла.")
            seconds = wav_duration_seconds(reference)
            if seconds < MIN_SECONDS:
                raise ProfileError(f"Запись слишком короткая ({seconds:.1f} с). Нужно хотя бы {MIN_SECONDS:.0f} с.")
            if seconds > MAX_SECONDS:
                raise ProfileError(f"Запись слишком длинная ({seconds:.1f} с). Возьмите фрагмент до {MAX_SECONDS:.0f} с.")
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise

        meta = {
            "id": profile_id,
            "name": clean_name,
            "language": code,
            "language_name": CHATTERBOX_LANGUAGES[code],
            "seconds": round(seconds, 1),
            "recommended": RECOMMENDED_MIN_SECONDS <= seconds <= RECOMMENDED_MAX_SECONDS,
            "source_name": source.name,
            "created": time.time(),
        }
        (folder / "profile.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return meta

    def delete(self, profile_id: str) -> None:
        folder = self._folder(profile_id)
        if not folder.is_dir():
            raise ProfileError("Профиль не найден.")
        shutil.rmtree(folder)

    # ----- helpers -------------------------------------------------------
    def _folder(self, profile_id: str) -> Path:
        if not profile_id or not re.fullmatch(r"[\w-]+", profile_id):
            raise ProfileError("Некорректный идентификатор профиля.")
        folder = (self.profiles_dir / profile_id).resolve()
        base = self.profiles_dir.resolve()
        if base not in folder.parents:
            raise ProfileError("Некорректный идентификатор профиля.")
        return folder

    def _read_meta(self, folder: Path) -> dict | None:
        meta_file = folder / "profile.json"
        if not meta_file.is_file() or not (folder / "reference.wav").is_file():
            return None
        try:
            return json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
