from __future__ import annotations

import random
import re

DEFAULT_VOICE_MODEL_ID = "gemini-2.5-pro-preview-tts"
# Google AI Studio TTS models documented as available on 2026-10-27.
VOICE_MODELS: tuple[tuple[str, str, str], ...] = (
    ("gemini-3.8-flash-tts", "Gemini 3.8 Flash TTS", "Флагманское качество · GA · стиль не вставляется; только narration, Scene не меняется"),
    ("gemini-3.8-flash-lite-tts", "Gemini 3.8 Flash-Lite TTS", "Быстрее и экономичнее · GA · стиль не вставляется; только narration, Scene не меняется"),
    ("gemini-3.1-flash-tts-preview", "Gemini 3.1 Flash TTS Preview", "Предварительная версия · низкая задержка"),
    ("gemini-2.5-pro-preview-tts", "Gemini 2.5 Pro Preview TTS", "Текущая модель · отключение запланировано на 17.11.2026"),
    ("gemini-2.5-flash-preview-tts", "Gemini 2.5 Flash Preview TTS", "Предварительная версия · отключение запланировано на 17.11.2026"),
)
VOICE_MODEL_IDS = frozenset(model_id for model_id, _, _ in VOICE_MODELS)
VOICE_MODEL_ID = DEFAULT_VOICE_MODEL_ID  # Backward-compatible default.
AI_STUDIO_VOICE_BASE_URL = "https://aistudio.google.com/generate-speech?model="
AI_STUDIO_VOICE_URL = f"{AI_STUDIO_VOICE_BASE_URL}{DEFAULT_VOICE_MODEL_ID}"
DEFAULT_VOICE_DIRECTION = (
    "Read as a natural human documentary narrator: warm, clear, steady and conversational. "
    "Use subtle, varied short pauses at natural sentence boundaries; avoid a robotic or overly theatrical delivery. "
    "Speak only the narration, not these instructions."
)

VOICE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Zephyr", "Bright"),
    ("Puck", "Upbeat"),
    ("Charon", "Informative"),
    ("Kore", "Firm"),
    ("Fenrir", "Excitable"),
    ("Leda", "Youthful"),
    ("Orus", "Firm"),
    ("Aoede", "Breezy"),
    ("Callirrhoe", "Easy-going"),
    ("Autonoe", "Bright"),
    ("Enceladus", "Breathy"),
    ("Iapetus", "Clear"),
    ("Umbriel", "Easy-going"),
    ("Algieba", "Smooth"),
    ("Despina", "Smooth"),
    ("Erinome", "Clear"),
    ("Algenib", "Gravelly"),
    ("Rasalgethi", "Informative"),
    ("Laomedeia", "Upbeat"),
    ("Achernar", "Soft"),
    ("Alnilam", "Firm"),
    ("Schedar", "Even"),
    ("Gacrux", "Mature"),
    ("Pulcherrima", "Forward"),
    ("Achird", "Friendly"),
    ("Zubenelgenubi", "Casual"),
    ("Vindemiatrix", "Gentle"),
    ("Sadachbia", "Lively"),
    ("Sadaltager", "Knowledgeable"),
    ("Sulafat", "Warm"),
)

_ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e", "u.s", "u.k"
}


def add_random_short_pause_cues(text: str, *, seed: int | str | None = None) -> str:
    """Add occasional TTS-native pause cues without splitting or rewriting narration."""
    text = str(text or "").strip()
    if not text:
        return ""
    boundaries: list[int] = []
    for match in re.finditer(r"[.!?…]+[\"'”’)}\]]*\s+(?=\S)", text):
        prefix = text[: match.start()].rstrip()
        token = re.search(r"([A-Za-z.]+)$", prefix)
        if token and token.group(1).rstrip(".").casefold() in _ABBREVIATIONS:
            continue
        boundaries.append(match.end())
    if not boundaries:
        return text

    rng = random.Random(seed)
    selected = {position for position in boundaries if rng.random() < 0.38}
    # At least one subtle cue for longer multi-sentence narration, but never add one
    # after every sentence; the TTS style instruction handles the remaining cadence.
    if not selected and len(boundaries) >= 2:
        selected.add(rng.choice(boundaries))

    result = text
    for position in sorted(selected, reverse=True):
        result = result[:position] + "<short pause> " + result[position:]
    return result


def build_tts_prompt(text: str, direction: str = DEFAULT_VOICE_DIRECTION, *, seed: int | str | None = None) -> str:
    """Build a single AI Studio request per scene, with optional native pause annotations."""
    narration = str(text or "").strip()
    if not narration:
        return ""
    style = str(direction or DEFAULT_VOICE_DIRECTION).strip()
    if not style:
        style = DEFAULT_VOICE_DIRECTION
    annotated = add_random_short_pause_cues(narration, seed=seed)
    return f"{style}\n\nNarration:\n{annotated}"
