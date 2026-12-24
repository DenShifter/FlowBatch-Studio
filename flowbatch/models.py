from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class SceneSpec:
    number: int
    prompt: str
    start_sec: float | None = None
    end_sec: float | None = None
    duration_sec: float | None = None
    narration: str = ""
    narration_ru: str = ""
    narration_nl: str = ""
    narration_de: str = ""
    narration_uk: str = ""
    narration_by_lang: dict[str, str] = field(default_factory=dict)
    source_line: int = 0
    warnings: list[str] = field(default_factory=list)
    image_path: Path | None = None
    audio_path: Path | None = None

    def native_narration(self, code: str) -> str:
        lang = str(code or "").strip().lower()
        if lang == "ru":
            return (self.narration_ru or self.narration_by_lang.get("ru") or "").strip()
        if lang == "nl":
            return (self.narration_nl or self.narration_by_lang.get("nl") or "").strip()
        if lang == "de":
            return (self.narration_de or self.narration_by_lang.get("de") or "").strip()
        if lang == "uk":
            return (self.narration_uk or self.narration_by_lang.get("uk") or "").strip()
        return str(self.narration_by_lang.get(lang) or "").strip()

    @property
    def resolved_duration(self) -> float | None:
        if self.start_sec is not None and self.end_sec is not None:
            return self.end_sec - self.start_sec
        return self.duration_sec

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "start_sec": self.start_sec,
            "end_sec": self.end_sec,
            "duration_sec": self.resolved_duration,
            "prompt": self.prompt,
            "narration": self.narration,
            "narration_ru": self.narration_ru,
            "narration_nl": self.narration_nl,
            "narration_de": self.narration_de,
            "narration_uk": self.narration_uk,
            "narration_by_lang": dict(self.narration_by_lang),
            "image_path": str(self.image_path) if self.image_path else None,
            "audio_path": str(self.audio_path) if self.audio_path else None,
            "warnings": list(self.warnings),
        }


@dataclass(slots=True)
class ScheduledScene:
    scene: SceneSpec
    start_frame: int
    end_frame: int
    frames: int
    start_sec: float
    end_sec: float


@dataclass(slots=True)
class TimelinePlan:
    scheduled: list[ScheduledScene]
    total_frames: int
    fps: int
    warnings: list[str] = field(default_factory=list)

    @property
    def duration_sec(self) -> float:
        return self.total_frames / self.fps


FRAMING_PRESETS = ("standard", "cinematic_tight", "dynamic_alternating", "ken_burns_alternating")
FRAMING_PRESET_LABELS = {
    "standard": "Стандарт: плавный наезд (как раньше)",
    "ken_burns_alternating": "Ken Burns: чередование плавного наезда (1.00→1.07) и отъезда (1.07→1.00)",
    "cinematic_tight": "Кинематографичный: плотный кадр, отъезд на каждой третьей сцене",
    "dynamic_alternating": "Динамичный: наезд, отъезд, панорама влево и вправо по очереди",
}


def validate_framing_preset(value) -> str:
    preset = str(value or "standard").strip() or "standard"
    if preset not in FRAMING_PRESETS:
        raise ValueError(f"Неизвестный пресет кадрирования: {preset}. Выберите: {', '.join(FRAMING_PRESETS)}.")
    return preset


# ---- 1.15.47: background music, auto-ducking, loudness ------------------------------------------------

BG_MUSIC_PRESET_LABELS = {
    "auto": "Авто (папка музыки + встроенный эмбиент)",
    "epic_drone": "Epic Cinematic Drone",
    "mystery_tension": "Mystery & Tension",
    "calm_chronicle": "Calm Chronicle",
    "library_only": "Только из папки",
}
BG_MUSIC_DEFAULT_VOLUME = 0.18


def validate_bg_music_options(options) -> dict:
    """Normalized background-music settings from a request or a saved render dict. Raises ValueError."""
    def flag(key: str, default: bool) -> bool:
        value = options.get(key, default)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    preset = str(options.get("bg_music_preset") or "auto").strip() or "auto"
    if preset not in BG_MUSIC_PRESET_LABELS:
        raise ValueError(f"Неизвестный стиль музыки: {preset}. Выберите: {', '.join(BG_MUSIC_PRESET_LABELS)}.")
    try:
        volume = float(options.get("bg_music_volume", BG_MUSIC_DEFAULT_VOLUME))
    except (TypeError, ValueError) as exc:
        raise ValueError("Громкость музыки должна быть числом от 0 до 0,5.") from exc
    if not 0.0 <= volume <= 0.5:
        raise ValueError("Громкость музыки: от 0% до 50%.")
    track = str(options.get("bg_music_track") or "").strip() or None
    if track and ("/" in track or "\\" in track):
        raise ValueError("Имя трека не должно содержать путь.")
    return {
        "bg_music_enabled": flag("bg_music_enabled", True),
        "bg_music_preset": preset,
        "bg_music_track": track,
        "bg_music_volume": volume,
        "audio_ducking_enabled": flag("audio_ducking_enabled", True),
        "loudnorm_enabled": flag("loudnorm_enabled", True),
    }


# ---- 1.15.48: YouTube Shorts (9:16) -------------------------------------------------------------

ASPECT_RATIOS = ("16:9", "9:16")
SHORTS_WIDTH = 1080
SHORTS_HEIGHT = 1920
SHORTS_FPS = 30
SHORTS_REFRAME_MODES = {"smart_crop": "Умный кроп", "blurred_bg": "Размытый фон"}
SHORTS_COUNT_RANGE = (1, 5)
SHORTS_DURATION_RANGE = (25.0, 55.0)
SHORTS_DEFAULT_COUNT = 2
SHORTS_DEFAULT_DURATION = 35.0
SHORTS_SKIP_HEAD_SEC = 5.0


def validate_aspect_ratio(value) -> str:
    text = str(value or "16:9").strip()
    if text not in ASPECT_RATIOS:
        raise ValueError("Формат кадра: 16:9 или 9:16.")
    return text


def validate_shorts_options(options) -> dict:
    """Normalized Shorts settings. Raises ValueError with a message for the user."""
    def flag(key: str, default: bool) -> bool:
        value = options.get(key, default)
        return bool(value) if isinstance(value, bool) else str(value).strip().lower() in {"1", "true", "yes", "on"}

    raw_count = options.get("shorts_count", SHORTS_DEFAULT_COUNT)
    try:
        count = int(raw_count if raw_count not in (None, "") else SHORTS_DEFAULT_COUNT)
    except (TypeError, ValueError) as exc:
        raise ValueError("Количество Shorts: целое число от 1 до 5.") from exc
    if not SHORTS_COUNT_RANGE[0] <= count <= SHORTS_COUNT_RANGE[1]:
        raise ValueError("Количество Shorts: от 1 до 5.")
    raw_duration = options.get("shorts_duration_sec", SHORTS_DEFAULT_DURATION)
    try:
        duration = float(raw_duration if raw_duration not in (None, "") else SHORTS_DEFAULT_DURATION)
    except (TypeError, ValueError) as exc:
        raise ValueError("Длительность Short: число от 25 до 55 секунд.") from exc
    if not SHORTS_DURATION_RANGE[0] <= duration <= SHORTS_DURATION_RANGE[1]:
        raise ValueError("Длительность Short: от 25 до 55 секунд.")
    mode = str(options.get("shorts_reframe_mode") or "smart_crop").strip()
    if mode not in SHORTS_REFRAME_MODES:
        raise ValueError("Режим кадрирования Shorts: умный кроп или размытый фон.")
    return {
        "shorts_count": count,
        "shorts_duration_sec": round(duration, 3),
        "shorts_reframe_mode": mode,
        "auto_slice_shorts": flag("auto_slice_shorts", False),
    }
