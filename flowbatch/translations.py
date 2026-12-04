from __future__ import annotations

import json
import os
import re
import shutil
import threading
from functools import lru_cache
from pathlib import Path
from typing import Iterable, MutableMapping

from .languages import VOICE_LANGUAGES, language_name


class TranslationError(RuntimeError):
    """Raised when the local English translation package for a language is unavailable."""


_TRANSLATION_LOCK = threading.RLock()


def _argos_target(code: str) -> str:
    info = VOICE_LANGUAGES.get(code)
    if not info or not info.get("argos"):
        raise TranslationError(f"Для языка «{code}» нет офлайн-перевода English → язык.")
    return str(info["argos"])


def _has_usable_package(package_dir: Path) -> bool:
    return (
        (package_dir / "metadata.json").is_file()
        and (package_dir / "sentencepiece.model").is_file()
        and any(package_dir.rglob("model.bin"))
    )


# Argos names installed packages "en_uk" (current versions) or "translate-en_uk-1_4" (older ones).
_PACKAGE_NAME = re.compile(r"^(?:translate-)?en_([a-z]+)(?:-.*)?$")


def _package_language(package_dir: Path) -> str | None:
    """Return the code xx of an installed English → xx package folder, or None.

    Argos writes metadata.json with from_code/to_code, so that is the source of truth. The folder
    name is only a fallback for packages without readable metadata.
    """
    if not package_dir.is_dir() or not _has_usable_package(package_dir):
        return None
    try:
        metadata = json.loads((package_dir / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        metadata = {}
    if isinstance(metadata, dict) and metadata.get("from_code") and metadata.get("to_code"):
        return str(metadata["to_code"]) if metadata["from_code"] == "en" else None
    match = _PACKAGE_NAME.match(package_dir.name)
    return match.group(1) if match else None


def _iter_package_dirs(root: Path):
    try:
        yield from (path for path in root.iterdir() if path.is_dir())
    except OSError:
        return


def _copy_ascii_safe_packages(source_roots: list[Path], target_root: Path) -> None:
    """Copy intact English→language packages from a Unicode profile path to an ASCII path.

    CTranslate2/SentencePiece builds on Windows can fail to open model files below
    a non-ASCII user-profile path even when the files are present. Copying with
    Python's Unicode-aware filesystem API lets the native libraries use an ASCII
    package path without changing the model contents.
    """
    for source_root in source_roots:
        if not source_root.is_dir():
            continue
        for source_package in _iter_package_dirs(source_root):
            if _package_language(source_package) is None:
                continue
            target_package = target_root / source_package.name
            if _has_usable_package(target_package):
                continue
            try:
                if target_package.exists():
                    shutil.rmtree(target_package)
                shutil.copytree(source_package, target_package)
            except (OSError, shutil.Error):
                shutil.rmtree(target_package, ignore_errors=True)


def _writable_directory(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".flowbatch-write-test-{os.getpid()}"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _configure_argos_packages_dir(
    *,
    is_windows: bool | None = None,
    environ: MutableMapping[str, str] | None = None,
    home: Path | None = None,
) -> Path | None:
    """Point Argos at writable ASCII-only storage on Windows.

    The default Argos location is under the user's profile. A profile such as
    ``C:\\\\Users\\\\Даня`` can trigger native ``NOT_FOUND`` errors in SentencePiece.
    Prefer an existing ASCII override, otherwise copy the usable packages
    to ProgramData/Public and tell Argos to use that directory before import.
    """
    if is_windows is None:
        is_windows = os.name == "nt"
    if not is_windows:
        return None

    env = environ if environ is not None else os.environ
    home_dir = Path(home).expanduser() if home is not None else Path.home()
    configured = str(env.get("ARGOS_PACKAGES_DIR") or "").strip()
    configured_path = Path(configured).expanduser() if configured else None
    default_path = home_dir / ".local" / "share" / "argos-translate" / "packages"
    source_roots = [path for path in (configured_path, default_path) if path is not None]

    candidates: list[Path] = []
    if configured_path is not None and str(configured_path).isascii():
        candidates.append(configured_path)
    if str(default_path).isascii():
        candidates.append(default_path)

    program_data = Path(env.get("PROGRAMDATA") or "C:/ProgramData")
    public = Path(env.get("PUBLIC") or "C:/Users/Public")
    candidates.extend([
        program_data / "FlowBatchStudio" / "argos-packages",
        public / "Documents" / "FlowBatchStudio" / "argos-packages",
        Path("C:/FlowBatchStudioData/argos-packages"),
    ])

    tried: set[str] = set()
    for candidate in candidates:
        candidate_key = os.path.normcase(os.path.normpath(str(candidate)))
        if candidate_key in tried or not str(candidate).isascii():
            continue
        tried.add(candidate_key)
        if not _writable_directory(candidate):
            continue
        _copy_ascii_safe_packages(source_roots, candidate)
        env["ARGOS_PACKAGES_DIR"] = str(candidate)
        return candidate

    raise TranslationError(
        "Не удалось выбрать доступную папку Argos с ASCII-путём для Windows. "
        "Укажите ARGOS_PACKAGES_DIR, например C:\\FlowBatchStudioData\\argos-packages, "
        "и перезапустите FlowBatch."
    )


def _find_translation(code: str):
    """Return the installed English → code translation object, or None."""
    import argostranslate.translate as translate

    target = _argos_target(code)
    installed = translate.get_installed_languages()
    english = next((item for item in installed if item.code == "en"), None)
    other = next((item for item in installed if item.code == target), None)
    return english.get_translation(other) if english and other else None


def _package_roots() -> list[Path]:
    """Folders where Argos keeps its packages (no model is loaded to check this)."""
    roots: list[Path] = []
    configured = str(os.environ.get("ARGOS_PACKAGES_DIR") or "").strip()
    if configured:
        roots.append(Path(configured).expanduser())
    roots.append(Path.home() / ".local" / "share" / "argos-translate" / "packages")
    try:
        chosen = _configure_argos_packages_dir()
    except TranslationError:
        chosen = None
    if chosen is not None:
        roots.insert(0, chosen)
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def is_language_installed(code: str) -> bool:
    """True when the English → language package is on disk. Never downloads anything."""
    if code == "en":
        return True
    target = VOICE_LANGUAGES.get(code, {}).get("argos")
    if not target:
        return False
    for root in _package_roots():
        if any(_package_language(package_dir) == target for package_dir in _iter_package_dirs(root)):
            return True
    return False


def offline_translator_available() -> bool:
    """True when the argostranslate package is installed. Checked without importing it."""
    import importlib.util

    return importlib.util.find_spec("argostranslate") is not None


def install_language_package(code: str) -> None:
    """Download and install the English → language package. Called only after the user presses the button."""
    if code == "en":
        return
    target = _argos_target(code)
    name = language_name(code)
    _configure_argos_packages_dir()
    try:
        import argostranslate.package as package
    except ImportError as exc:
        raise TranslationError(
            "Офлайн-переводчик не установлен. Запустите FlowBatchStudio.exe и в трее выберите «Проверить и обновить зависимости»."
        ) from exc
    with _TRANSLATION_LOCK:
        if _find_translation(code) is not None:
            return
        try:
            package.update_package_index()
            available = package.get_available_packages()
            model = next((item for item in available if item.from_code == "en" and item.to_code == target), None)
            if model is None:
                raise TranslationError(f"В индексе Argos не найден пакет English → {name}.")
            model_path = model.download()
            package.install_from_path(model_path)
        except TranslationError:
            raise
        except Exception as exc:
            raise TranslationError(
                f"Не удалось скачать пакет перевода для «{name}». Нужны подключение к интернету и свободное место на диске. "
                f"Подробности: {exc}"
            ) from exc
        _load_translator.cache_clear()
        if _find_translation(code) is None:
            raise TranslationError(f"Пакет для «{name}» скачан, но не появился среди установленных переводов.")


@lru_cache(maxsize=None)
def _load_translator(code: str):
    """Load the installed Argos model for a language. It must already be installed."""
    _configure_argos_packages_dir()
    try:
        import argostranslate.translate  # noqa: F401
    except ImportError as exc:
        raise TranslationError(
            "Офлайн-переводчик не установлен. Запустите FlowBatchStudio.exe из новой папки и в трее выберите «Проверить и обновить зависимости»."
        ) from exc
    with _TRANSLATION_LOCK:
        try:
            translation = _find_translation(code)
        except Exception as exc:
            raise TranslationError(f"Не удалось открыть перевод English → {language_name(code)}: {exc}") from exc
        if translation is None:
            raise TranslationError(
                f"Пакет перевода English → {language_name(code)} не установлен. "
                "Откройте настройки озвучки и нажмите «Скачать» у этого языка."
            )
        return translation


def translate_english(texts: Iterable[str], code: str) -> list[str]:
    """Translate narration strings with the local Argos English → code model."""
    if code == "en":
        raise TranslationError("English уже является исходным языком.")
    values = [str(text or "").strip() for text in texts]
    if not values:
        return []
    if any(not value for value in values):
        raise TranslationError("В очередь перевода попал пустой текст narration.")
    translator = _load_translator(code)
    translated: list[str] = []
    with _TRANSLATION_LOCK:
        for value in values:
            try:
                result = str(translator.translate(value) or "").strip()
            except Exception as exc:
                raise TranslationError(f"Не удалось перевести narration: {exc}") from exc
            if not result:
                raise TranslationError(f"Офлайн-переводчик вернул пустой текст ({language_name(code)}).")
            translated.append(result)
    return translated


def translate_english_to_russian(texts: Iterable[str]) -> list[str]:
    """Kept for existing callers: English → Russian."""
    return translate_english(texts, "ru")
