"""Edge-TTS engine integration for FlowBatch Studio (neural voices without Google AI Studio quota).

Provides curated neural narrators for Dutch (`nl-NL`), German (`de-DE`), Russian (`ru-RU`),
English (`en-US` / `en-GB`), and other supported languages, converting synthesized MP3 streams
directly into 24 kHz 16-bit PCM `.wav` files under `assets/audio_ai_studio/<lang>/NNN.wav` so
the FFmpeg renderer, karaoke subtitles, and audio-driven timeline work identically across engines.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .languages import VOICE_LANGUAGES, language_name
from .local_tts import LocalVoiceError
from .tts_normalizer import normalize_text_for_tts
from .voice import clean_narration_for_tts

# Curated neural voices per FlowBatch language code: (voice_id, display_label)
EDGE_TTS_VOICES: dict[str, tuple[tuple[str, str], ...]] = {
    "nl": (
        ("nl-NL-MaartenNeural", "nl-NL-MaartenNeural · Мужской (Нидерланды)"),
        ("nl-NL-ColetteNeural", "nl-NL-ColetteNeural · Женский (Нидерланды)"),
        ("nl-NL-FennaNeural", "nl-NL-FennaNeural · Женский, тёплый (Нидерланды)"),
        ("nl-BE-ArnaudNeural", "nl-BE-ArnaudNeural · Мужской (Бельгия / Фландрия)"),
        ("nl-BE-DenaNeural", "nl-BE-DenaNeural · Женский (Бельгия / Фландрия)"),
    ),
    "de": (
        ("de-DE-ConradNeural", "de-DE-ConradNeural · Мужской, документальный (Германия)"),
        ("de-DE-KillianNeural", "de-DE-KillianNeural · Мужской, мягкий (Германия)"),
        ("de-DE-KatjaNeural", "de-DE-KatjaNeural · Женский, чёткий (Германия)"),
        ("de-DE-FlorianMultilingualNeural", "de-DE-FlorianMultilingualNeural · Мужской Multilingual"),
        ("de-DE-SeraphinaMultilingualNeural", "de-DE-SeraphinaMultilingualNeural · Женский Multilingual"),
        ("de-AT-JonasNeural", "de-AT-JonasNeural · Мужской (Австрия)"),
        ("de-CH-JanNeural", "de-CH-JanNeural · Мужской (Швейцария)"),
    ),
    "ru": (
        ("ru-RU-DmitryNeural", "ru-RU-DmitryNeural · Мужской, дикторский"),
        ("ru-RU-SvetlanaNeural", "ru-RU-SvetlanaNeural · Женский, чёткий"),
    ),
    "en": (
        ("en-US-ChristopherNeural", "en-US-ChristopherNeural · Мужской, документальный (US)"),
        ("en-US-GuyNeural", "en-US-GuyNeural · Мужской, живой (US)"),
        ("en-US-AriaNeural", "en-US-AriaNeural · Женский, выразительный (US)"),
        ("en-GB-RyanNeural", "en-GB-RyanNeural · Мужской, британский (UK)"),
    ),
    "uk": (
        ("uk-UA-OstapNeural", "uk-UA-OstapNeural · Мужской, дикторский (Українська)"),
        ("uk-UA-PolinaNeural", "uk-UA-PolinaNeural · Женский, чёткий (Українська)"),
    ),
    "fr": (
        ("fr-FR-HenriNeural", "fr-FR-HenriNeural · Мужской"),
        ("fr-FR-DeniseNeural", "fr-FR-DeniseNeural · Женский"),
    ),
    "es": (
        ("es-ES-AlvaroNeural", "es-ES-AlvaroNeural · Мужской"),
        ("es-ES-ElviraNeural", "es-ES-ElviraNeural · Женский"),
    ),
    "it": (
        ("it-IT-DiegoNeural", "it-IT-DiegoNeural · Мужской"),
        ("it-IT-ElsaNeural", "it-IT-ElsaNeural · Женский"),
    ),
    "pt": (
        ("pt-BR-AntonioNeural", "pt-BR-AntonioNeural · Мужской (Brasil)"),
        ("pt-BR-FranciscaNeural", "pt-BR-FranciscaNeural · Женский (Brasil)"),
    ),
    "pl": (
        ("pl-PL-MarekNeural", "pl-PL-MarekNeural · Мужской"),
        ("pl-PL-ZofiaNeural", "pl-PL-ZofiaNeural · Женский"),
    ),
    "ro": (
        ("ro-RO-EmilNeural", "ro-RO-EmilNeural · Мужской"),
        ("ro-RO-AlinaNeural", "ro-RO-AlinaNeural · Женский"),
    ),
    "tr": (
        ("tr-TR-AhmetNeural", "tr-TR-AhmetNeural · Мужской"),
        ("tr-TR-EmelNeural", "tr-TR-EmelNeural · Женский"),
    ),
    "ar": (
        ("ar-SA-HamedNeural", "ar-SA-HamedNeural · Мужской"),
        ("ar-SA-ZariyahNeural", "ar-SA-ZariyahNeural · Женский"),
    ),
    "hi": (
        ("hi-IN-MadhurNeural", "hi-IN-MadhurNeural · Мужской"),
        ("hi-IN-SwaraNeural", "hi-IN-SwaraNeural · Женский"),
    ),
    "id": (
        ("id-ID-ArdiNeural", "id-ID-ArdiNeural · Мужской"),
        ("id-ID-GadisNeural", "id-ID-GadisNeural · Женский"),
    ),
    "ja": (
        ("ja-JP-KeitaNeural", "ja-JP-KeitaNeural · Мужской"),
        ("ja-JP-NanamiNeural", "ja-JP-NanamiNeural · Женский"),
    ),
    "ko": (
        ("ko-KR-InJoonNeural", "ko-KR-InJoonNeural · Мужской"),
        ("ko-KR-SunHiNeural", "ko-KR-SunHiNeural · Женский"),
    ),
    "th": (
        ("th-TH-NiwatNeural", "th-TH-NiwatNeural · Мужской"),
        ("th-TH-PremwadeeNeural", "th-TH-PremwadeeNeural · Женский"),
    ),
    "bn": (
        ("bn-BD-PradeepNeural", "bn-BD-PradeepNeural · Мужской"),
        ("bn-BD-NabanitaNeural", "bn-BD-NabanitaNeural · Женский"),
    ),
    "vi": (
        ("vi-VN-NamMinhNeural", "vi-VN-NamMinhNeural · Мужской"),
        ("vi-VN-HoaiMyNeural", "vi-VN-HoaiMyNeural · Женский"),
    ),
}

ALL_EDGE_VOICE_IDS: frozenset[str] = frozenset(
    voice_id for rows in EDGE_TTS_VOICES.values() for voice_id, _ in rows
)


def is_available() -> bool:
    try:
        import edge_tts  # noqa: F401
        return True
    except ImportError:
        return False


def voices_for_language(code: str) -> list[dict[str, str]]:
    lang = str(code or "").strip().lower()
    return [
        {"id": voice_id, "label": label}
        for voice_id, label in EDGE_TTS_VOICES.get(lang, ())
    ]


def default_voice_for_language(code: str) -> str:
    rows = EDGE_TTS_VOICES.get(str(code or "").strip().lower(), ())
    return rows[0][0] if rows else "en-US-ChristopherNeural"


def catalog_by_language() -> list[dict]:
    items = []
    for code in VOICE_LANGUAGES:
        voices = voices_for_language(code)
        if not voices:
            continue
        items.append({
            "code": code,
            "name": language_name(code),
            "default": voices[0]["id"],
            "voices": voices,
        })
    return items


def validate_edge_voice(code: str, voice_id: str | None) -> str:
    lang = str(code or "").strip().lower()
    chosen = str(voice_id or "").strip() or default_voice_for_language(lang)
    allowed = {vid for vid, _ in EDGE_TTS_VOICES.get(lang, ())}
    if allowed and chosen in allowed:
        return chosen
    # Also accept any standard Microsoft neural voice identifier matching `<ll>-<RR>-*Neural`.
    if chosen.endswith("Neural") and "-" in chosen:
        return chosen
    raise ValueError(f"Неизвестный голос Edge-TTS для языка «{language_name(lang)}»: {chosen}")


async def _synthesize_mp3_async(text: str, voice_id: str, mp3_path: Path, *, rate: str = "+0%") -> None:
    try:
        import edge_tts
    except ImportError as exc:
        raise LocalVoiceError(
            "Библиотека edge-tts не установлена. Выполните `pip install edge-tts` или перезапустите лаунчер."
        ) from exc

    communicate = edge_tts.Communicate(text=text, voice=voice_id, rate=rate)
    await communicate.save(str(mp3_path))


def _convert_mp3_to_wav(ffmpeg: str | None, mp3_path: Path, wav_path: Path) -> None:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    if not ffmpeg:
        raise LocalVoiceError("Для конвертации аудио Edge-TTS в WAV нужен FFmpeg. Проверьте вкладку «Загрузки».")
    tmp_wav = wav_path.with_name(f".{wav_path.name}.tmp.wav")
    cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-i",
        str(mp3_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "24000",
        "-acodec",
        "pcm_s16le",
        str(tmp_wav),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    if res.returncode != 0 or not tmp_wav.is_file() or tmp_wav.stat().st_size == 0:
        tmp_wav.unlink(missing_ok=True)
        err = " ".join((res.stderr or "").splitlines()[-2:]).strip() or "неизвестная ошибка ffmpeg"
        raise LocalVoiceError(f"Не удалось сохранить WAV из Edge-TTS: {err}")
    os.replace(tmp_wav, wav_path)


class EdgeTtsSynthesizer:
    """Adapter compatible with `LocalVoiceJob` (`synthesize(text, target)` + `close()`)."""

    def __init__(self, voice_id: str, ffmpeg: str | None, *, rate: str = "+0%", language: str | None = None) -> None:
        self.voice_id = voice_id
        self.ffmpeg = ffmpeg
        self.rate = rate
        inferred_lang = (language or voice_id.split("-", 1)[0] or "en").strip().lower()
        self.language = inferred_lang
        self.running_note = f"Edge-TTS ({voice_id}): озвучиваю сцены…"

    def synthesize(self, text: str, target: Path) -> None:
        cleaned = clean_narration_for_tts(text)
        cleaned = normalize_text_for_tts(cleaned, language=self.language)
        if not cleaned:
            raise LocalVoiceError("Текст сцены пуст после очистки ремарок.")
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp_dir:
            mp3_file = Path(tmp_dir) / "speech.mp3"
            try:
                asyncio.run(_synthesize_mp3_async(cleaned, self.voice_id, mp3_file, rate=self.rate))
            except LocalVoiceError:
                raise
            except Exception as exc:
                raise LocalVoiceError(f"Ошибка синтеза Edge-TTS ({self.voice_id}): {exc}") from exc
            if not mp3_file.is_file() or mp3_file.stat().st_size == 0:
                raise LocalVoiceError(f"Edge-TTS ({self.voice_id}) вернул пустой аудиопоток.")
            if target.suffix.lower() == ".mp3":
                shutil.copyfile(mp3_file, target)
            else:
                _convert_mp3_to_wav(self.ffmpeg, mp3_file, target)

    def close(self) -> None:
        return None
