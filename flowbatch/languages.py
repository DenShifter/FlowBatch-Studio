"""Languages for voice-over and the matching video versions.

English is the source language and is always produced. Every other language is
translated offline with an Argos Translate package (English → language) and voiced by Gemini TTS.
Only the packages the user downloaded are used; nothing is installed or kept without a click.
"""

from __future__ import annotations

SOURCE_LANGUAGE = "en"

# code -> display name and Argos target code. Package sizes are not shown: they were not verified.
# The list is limited to languages that Gemini TTS lists as GA (Cloud TTS docs, Gemini-TTS
# "Available languages") AND that have an English → language package in the Argos index
# (argosopentech.com/argospm/index). Urdu is only Preview in Gemini TTS, so it is left out.
VOICE_LANGUAGES: dict[str, dict] = {
    "en": {"name": "English", "argos": None, "size": None},
    "ru": {"name": "Русский", "argos": "ru", "size": None},
    "uk": {"name": "Українська", "argos": "uk", "size": None},
    "de": {"name": "Deutsch", "argos": "de", "size": None},
    "fr": {"name": "Français", "argos": "fr", "size": None},
    "es": {"name": "Español", "argos": "es", "size": None},
    "it": {"name": "Italiano", "argos": "it", "size": None},
    "pt": {"name": "Português (Brasil)", "argos": "pb", "size": None},
    "pl": {"name": "Polski", "argos": "pl", "size": None},
    "nl": {"name": "Nederlands", "argos": "nl", "size": None},
    "ro": {"name": "Română", "argos": "ro", "size": None},
    "tr": {"name": "Türkçe", "argos": "tr", "size": None},
    "ar": {"name": "العربية", "argos": "ar", "size": None},
    "hi": {"name": "हिन्दी", "argos": "hi", "size": None},
    "id": {"name": "Bahasa Indonesia", "argos": "id", "size": None},
    "ja": {"name": "日本語", "argos": "ja", "size": None},
    "ko": {"name": "한국어", "argos": "ko", "size": None},
    "th": {"name": "ไทย", "argos": "th", "size": None},
    "bn": {"name": "বাংলা", "argos": "bn", "size": None},
    "vi": {"name": "Tiếng Việt", "argos": "vi", "size": None},
}

DEFAULT_VOICE_LANGUAGES = [SOURCE_LANGUAGE, "ru"]


def known_codes() -> set[str]:
    return set(VOICE_LANGUAGES)


def is_translated(code: str) -> bool:
    return code != SOURCE_LANGUAGE and code in VOICE_LANGUAGES


def normalize_languages(values, include_source: bool = True) -> list[str]:
    """English first, then the other chosen languages in catalogue order, without duplicates or unknown codes.

    include_source=False keeps exactly what was chosen: English is then optional (a Russian-only video or voice-over).
    """
    if isinstance(values, str):
        values = [values]
    chosen = {str(item or "").strip().lower() for item in (values or [])}
    if include_source:
        chosen.add(SOURCE_LANGUAGE)
    unknown = sorted(code for code in chosen if code and code not in VOICE_LANGUAGES)
    if unknown:
        raise ValueError(f"Неизвестный язык озвучки: {', '.join(unknown)}.")
    return [code for code in VOICE_LANGUAGES if code in chosen]


def audio_folder(code: str) -> str:
    """Folder inside audio_ai_studio/ for a language. English keeps the original root folder."""
    return "" if code == SOURCE_LANGUAGE else code


def language_name(code: str) -> str:
    return str(VOICE_LANGUAGES.get(code, {}).get("name") or code.upper())
