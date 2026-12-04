from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

from .models import SceneSpec

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".avif", ".heic", ".tif", ".tiff"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".opus", ".webm"}
_EXCLUDED_DIRS = {"flowbatch_output", "scene_clips", "__pycache__", ".git"}


def _iter_files(folder: Path):
    for path in folder.rglob("*"):
        if not path.is_file():
            continue
        if any(parent.name.casefold() in _EXCLUDED_DIRS for parent in path.parents):
            continue
        if any((parent / "render_manifest.json").is_file() for parent in path.parents):
            continue
        yield path


def _number_from_name(path: Path) -> int | None:
    stem = path.stem
    match = re.search(r"(?:scene|сцена)[_\s-]*0*(\d{1,6})", stem, re.I)
    if not match:
        match = re.match(r"\s*0*(\d{1,6})(?:\D|$)", stem)
    if not match:
        match = re.search(r"(?:^|\D)(\d{1,6})(?:\D|$)", stem)
    return int(match.group(1)) if match else None


def _natural_key(path: Path) -> tuple[int, str, str]:
    number = _number_from_name(path)
    return (number if number is not None else 1_000_000, path.stem.casefold(), str(path).casefold())


def _priority(path: Path) -> tuple[int, int, str]:
    stem = path.stem.casefold()
    parent = path.parent.name.casefold()
    preferred_name = 0 if re.match(r"(?:scene|сцена)[_\s-]*\d+|\d+", stem) else 1
    preferred_dir = 0 if parent in {"images", "photos", "pictures", "фото", "images_flow"} else 1
    return preferred_name, preferred_dir, str(path).casefold()


def find_images(root: str | Path) -> list[Path]:
    folder = Path(root).expanduser()
    if not folder.exists():
        return []
    paths = [path for path in _iter_files(folder) if path.suffix.lower() in IMAGE_EXTENSIONS]
    return sorted(paths, key=_natural_key)


def find_audio_files(root: str | Path) -> list[Path]:
    folder = Path(root).expanduser()
    if not folder.exists():
        return []
    paths = [path for path in _iter_files(folder) if path.suffix.lower() in AUDIO_EXTENSIONS]
    return sorted(paths, key=_natural_key)


def match_scene_images_from_paths(scenes: Iterable[SceneSpec], images: Iterable[Path]) -> list[str]:
    by_number: dict[int, list[Path]] = {}
    for image in images:
        number = _number_from_name(image)
        if number is not None:
            by_number.setdefault(number, []).append(image)
    missing: list[str] = []
    for scene in scenes:
        candidates = sorted(by_number.get(scene.number, []), key=_priority)
        if candidates:
            scene.image_path = candidates[0]
        else:
            scene.image_path = None
            missing.append(f"{scene.number:03d}")
    return missing


def match_scene_images(scenes: Iterable[SceneSpec], root: str | Path) -> list[str]:
    return match_scene_images_from_paths(scenes, find_images(root))


_LANGUAGE_WORDS = {
    "ru": ("ru", "rus", "russian", "рус", "русский"),
    "uk": ("uk", "ua", "ukr", "ukrainian", "укр", "українська"),
    "de": ("de", "deu", "german", "deutsch"),
    "fr": ("fr", "fra", "french", "français"),
    "es": ("es", "spa", "spanish", "español"),
    "it": ("it", "ita", "italian", "italiano"),
    "pt": ("pt", "por", "portuguese", "pt-br", "português"),
    "pl": ("pl", "pol", "polish", "polski"),
    "nl": ("nl", "nld", "dutch", "nederlands"),
    "ro": ("ro", "ron", "romanian", "română"),
    "tr": ("tr", "tur", "turkish", "türkçe"),
    "ar": ("ar", "ara", "arabic"),
    "hi": ("hi", "hin", "hindi"),
    "id": ("id", "ind", "indonesian"),
    "ja": ("ja", "jpn", "japanese"),
    "ko": ("ko", "kor", "korean"),
    "th": ("th", "tha", "thai"),
    "bn": ("bn", "ben", "bengali"),
    "ur": ("ur", "urd", "urdu"),
}
_ENGLISH_WORDS = ("en", "eng", "english", "english_audio", "audio_en")


def _language_word_map() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for code, words in _LANGUAGE_WORDS.items():
        for word in words:
            mapping[word.casefold()] = code
        mapping[f"audio_{code}"] = code
    return mapping


_WORD_TO_LANGUAGE = _language_word_map()
_STEM_PATTERN = re.compile(
    r"(?:^|[_. -])(" + "|".join(re.escape(word) for word in sorted(_WORD_TO_LANGUAGE, key=len, reverse=True)) + r")(?:$|[_. -])"
)
_ENGLISH_STEM_PATTERN = re.compile(r"(?:^|[_. -])(?:en|eng|english)(?:$|[_. -])")


def _audio_language(path: Path) -> str | None:
    """Language of an audio file from its folder or file name. None means English (legacy untagged files)."""
    # Only the immediate folder counts: a project named "Id" or "De" must not tag all of its audio.
    folder = path.parent.name.casefold()
    if folder in _WORD_TO_LANGUAGE:
        return _WORD_TO_LANGUAGE[folder]
    if folder in _ENGLISH_WORDS:
        return "en"
    stem = path.stem.casefold()
    found = _STEM_PATTERN.search(stem)
    if found:
        return _WORD_TO_LANGUAGE[found.group(1)]
    if _ENGLISH_STEM_PATTERN.search(stem):
        return "en"
    return None


def match_scene_audio_language_from_paths(
    scenes: Iterable[SceneSpec], audio: Iterable[Path], language: str = "en"
) -> dict[int, Path]:
    """Return numbered per-scene audio for one language (EN also accepts legacy untagged files)."""
    from .languages import VOICE_LANGUAGES

    language = str(language or "en").casefold()
    if language not in VOICE_LANGUAGES:
        raise ValueError(f"Неизвестный язык озвучки: {language}.")
    by_number: dict[int, list[Path]] = {}
    for path in audio:
        marker = _audio_language(path)
        if language == "en":
            if marker not in (None, "en"):
                continue
        elif marker != language:
            continue
        number = _number_from_name(path)
        if number is not None:
            by_number.setdefault(number, []).append(path)
    result: dict[int, Path] = {}
    for scene in scenes:
        candidates = sorted(by_number.get(scene.number, []), key=_priority)
        if candidates:
            result[scene.number] = candidates[0]
    return result


def match_scene_audio_from_paths(scenes: Iterable[SceneSpec], audio: Iterable[Path]) -> list[Path]:
    """Associate English/default numbered audio parts; translated tracks stay separate."""
    audio = [path for path in audio if _audio_language(path) in (None, "en")]
    scenes = list(scenes)
    for scene in scenes:
        scene.audio_path = None
    by_number: dict[int, list[Path]] = {}
    unnumbered: list[Path] = []
    for path in audio:
        number = _number_from_name(path)
        if number is None:
            unnumbered.append(path)
        else:
            by_number.setdefault(number, []).append(path)
    for scene in scenes:
        candidates = sorted(by_number.get(scene.number, []), key=_priority)
        if candidates:
            scene.audio_path = candidates[0]
    # If one full narration track exists, prefer it over numbered fragments.
    named_full = [p for p in unnumbered if re.search(r"full|joined|narration|voice|озвуч|свед", p.stem, re.I)]
    if named_full:
        return sorted(named_full, key=_natural_key)
    if unnumbered and not by_number:
        return sorted(unnumbered, key=_natural_key)
    if by_number:
        selected = [sorted(paths, key=_priority)[0] for _, paths in sorted(by_number.items())]
        return sorted(selected, key=_natural_key)
    return sorted(unnumbered, key=_natural_key)


def match_scene_audio(scenes: Iterable[SceneSpec], root: str | Path) -> list[Path]:
    return match_scene_audio_from_paths(scenes, find_audio_files(root))
