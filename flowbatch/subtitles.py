from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Iterable, Sequence

from .models import ScheduledScene

_WORD_END = re.compile(r"[.!?…]+$")
_SOFT_END = re.compile(r"[,;:—–]+$")


@dataclass(slots=True)
class WordTiming:
    raw: str
    text: str
    start: float
    end: float
    weight: int


@dataclass(slots=True)
class KaraokeGroup:
    start: float
    end: float
    words: list[WordTiming]

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words if word.text)


def _word_weight(word: str) -> int:
    letters = sum(1 for char in word if char.isalnum())
    punctuation = 4 if _WORD_END.search(word) else 2 if _SOFT_END.search(word) else 0
    return letters + 2 + punctuation


def _display_word(word: str) -> str:
    value = re.sub(r"^[«\"“(]+", "", word)
    value = re.sub(r"[.,;:…!?»\"”’)]$", "", value)
    return value or word.strip()


# A pause at least this long separates two sentences in the TTS audio. Shorter pauses
# (commas, breaths) are treated as part of the same speech chunk.
SENTENCE_PAUSE_SECONDS = 0.30


def speech_chunks(speech: Iterable[tuple[float, float]] | None, duration: float) -> list[tuple[float, float]]:
    """Merge detected speech intervals that are separated by short pauses only."""
    intervals = []
    for start, end in speech or []:
        start = max(0.0, float(start))
        end = min(float(duration), float(end))
        if end > start:
            intervals.append((start, end))
    intervals.sort()
    chunks: list[tuple[float, float]] = []
    for start, end in intervals:
        if chunks and start - chunks[-1][1] < SENTENCE_PAUSE_SECONDS:
            chunks[-1] = (chunks[-1][0], max(chunks[-1][1], end))
        else:
            chunks.append((start, end))
    return chunks


# Gaps shorter than this between two cues are bridged instead of showing an empty frame.
# Anything under ~0.6 s reads as the caption blinking; longer pauses between phrases stay empty.
SHORT_GAP_SECONDS = 0.6


def _is_speech_aligned(speech: Iterable[tuple[float, float]] | None, duration: float) -> bool:
    return bool(speech_chunks(speech, duration))


def _sentence_ranges(raws: list[str]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    start = 0
    for index, raw in enumerate(raws):
        if _WORD_END.search(raw):
            ranges.append((start, index + 1))
            start = index + 1
    if start < len(raws):
        ranges.append((start, len(raws)))
    return ranges


def _place_words(
    weights: list[int], indexes: range, start: float, end: float, spans: list[tuple[float, float] | None]
) -> None:
    total = max(1, sum(weights[index] for index in indexes))
    cursor = 0
    for index in indexes:
        left = start + cursor / total * (end - start)
        cursor += weights[index]
        right = start + cursor / total * (end - start)
        spans[index] = (left, right)


def _word_spans(
    weights: list[int], raws: list[str], duration: float, speech: Iterable[tuple[float, float]] | None
) -> list[tuple[float, float]]:
    """Place each word on the scene timeline.

    Without speech data the scene is split proportionally to word weight (the old behaviour).
    With speech data words follow the real speech: sentences are bound to speech chunks when
    their counts match, otherwise words are spread over the speech time only, so silences
    between sentences no longer push the captions out of sync.
    """
    chunks = speech_chunks(speech, duration)
    if not chunks:
        total = max(1, sum(weights))
        spans: list[tuple[float, float]] = []
        cursor = 0.0
        for weight in weights:
            start = cursor / total * duration
            cursor += weight
            spans.append((start, cursor / total * duration))
        return spans

    spans_opt: list[tuple[float, float] | None] = [None] * len(weights)
    sentences = _sentence_ranges(raws)
    if len(sentences) == len(chunks):
        for (first, last), (start, end) in zip(sentences, chunks):
            _place_words(weights, range(first, last), start, end, spans_opt)
    else:
        speech_total = sum(end - start for start, end in chunks)

        def to_timeline(position: float) -> float:
            left = position
            for start, end in chunks:
                length = end - start
                if left <= length:
                    return start + left
                left -= length
            return chunks[-1][1]

        total = max(1, sum(weights))
        cursor = 0
        for index, weight in enumerate(weights):
            begin = cursor / total * speech_total
            cursor += weight
            finish = cursor / total * speech_total
            spans_opt[index] = (to_timeline(begin), to_timeline(finish))
    return [span if span is not None else (0.0, 0.0) for span in spans_opt]


def _exact_spans(word_spans, count: int, duration: float) -> list[tuple[float, float]] | None:
    """Use word times from forced alignment when they match the words one to one."""
    if word_spans is None or len(word_spans) != count:
        return None
    result = []
    for start, end in word_spans:
        start = min(max(0.0, float(start)), duration)
        end = min(max(start, float(end)), duration)
        result.append((start, end))
    return result


def karaoke_groups(
    text: str,
    duration: float,
    speech: Iterable[tuple[float, float]] | None = None,
    word_spans: Sequence[tuple[float, float]] | None = None,
    max_chars: int = 22,
) -> list[KaraokeGroup]:
    """Match FlowBatch's 2–3-word karaoke grouping.

    `speech` is an optional list of (start, end) speech intervals inside the scene audio, in
    seconds from the scene start. When it is given, captions follow the real pauses in speech.
    `word_spans` (optional) are per-word (start, end) times from text alignment of the same audio;
    they take priority over `speech` when their count matches the words.
    """
    words = re.sub(r"\s+", " ", str(text or "")).strip().split(" ")
    words = [word for word in words if word]
    if not words or duration <= 0:
        return []

    weights = [_word_weight(word) for word in words]
    aligned_spans = _exact_spans(word_spans, len(words), duration)
    spans = aligned_spans if aligned_spans is not None else _word_spans(weights, words, duration, speech)
    timed: list[WordTiming] = []
    cursor = 0.0
    for raw, weight, (start, end) in zip(words, weights, spans):
        start = min(max(start, cursor), duration)
        end = min(max(end, start), duration)
        cursor = end
        timed.append(WordTiming(raw=raw, text=_display_word(raw), start=start, end=end, weight=weight))

    groups: list[KaraokeGroup] = []
    current: list[WordTiming] = []
    current_chars = 0

    def flush() -> None:
        nonlocal current, current_chars
        if current:
            groups.append(KaraokeGroup(current[0].start, current[-1].end, current))
            current = []
            current_chars = 0

    for word in timed:
        if current and (len(current) >= 3 or current_chars + len(word.text) > max_chars):
            flush()
        current.append(word)
        current_chars += len(word.text) + 1
        if _WORD_END.search(word.raw) or (_SOFT_END.search(word.raw) and len(current) >= 2):
            flush()
    flush()

    if aligned_spans is not None or _is_speech_aligned(speech, duration):
        # A cue appears with its first spoken word and leaves after its last word. Short gaps
        # are bridged so the caption does not blink; long pauses stay empty, as in the voice.
        for index, group in enumerate(groups):
            group.start = group.words[0].start
            group.end = max(group.start + 0.01, group.words[-1].end)
            if index + 1 < len(groups):
                next_start = groups[index + 1].words[0].start
                if next_start - group.end < SHORT_GAP_SECONDS:
                    group.end = max(group.end, next_start)
        groups[-1].end = duration
        return groups

    # Without speech data keep cues contiguous and end the final cue exactly with the scene.
    previous_end = 0.0
    for index, group in enumerate(groups):
        group.start = previous_end
        if index == len(groups) - 1:
            group.end = duration
        else:
            group.end = max(group.start + 0.01, group.end)
        previous_end = group.end
    return groups


def _ass_time(seconds: float) -> str:
    total_cs = max(0, round(seconds * 100))
    hours, remain = divmod(total_cs, 360000)
    minutes, remain = divmod(remain, 6000)
    whole_seconds, centiseconds = divmod(remain, 100)
    return f"{hours}:{minutes:02d}:{whole_seconds:02d}.{centiseconds:02d}"


def _ass_rgb(hex_color: str) -> str:
    color = str(hex_color or "#ff2a2a").strip().lstrip("#")
    if len(color) == 3:
        color = "".join(ch * 2 for ch in color)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", color):
        color = "ff2a2a"
    red, green, blue = color[0:2], color[2:4], color[4:6]
    # ASS uses AABBGGRR order. Alpha 00 is fully opaque.
    return f"&H00{blue.upper()}{green.upper()}{red.upper()}&"


def _escape_ass_text(text: str) -> str:
    value = str(text or "")
    value = value.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
    value = value.replace("\r", " ").replace("\n", " ")
    return value


def make_ass(
    scenes: Iterable[ScheduledScene],
    width: int = 1280,
    height: int = 720,
    style: str = "karaoke",
    highlight_color: str = "#ff2a2a",
    font_name: str = "Arial Black",
    text_color: str = "#ffffff",
    outline_color: str = "#000000",
    font_scale: float = 100,
    bottom_margin_percent: float = 10.5,
    outline_percent: float = 20,
    box_color: str = "#000000",
    box_opacity: float = 40,
    speech_by_scene: dict[int, list[tuple[float, float]]] | None = None,
    word_spans_by_scene: dict[int, list[tuple[float, float]]] | None = None,
    vertical: bool = False,
) -> str:
    """Build an ASS subtitle file with the extension's karaoke/outline/classic looks.

    Karaoke highlighting is encoded as short phrase events so only the currently
    spoken word uses the highlight color while the surrounding words use text_color.
    """
    style = style.lower().strip()
    if style not in {"karaoke", "outline", "classic"}:
        style = "karaoke"
    def bounded(value: float, default: float, minimum: float, maximum: float) -> float:
        try:
            result = float(value)
        except (TypeError, ValueError):
            result = default
        if not math.isfinite(result):
            result = default
        return max(minimum, min(maximum, result))

    font_name = re.sub(r"[,\r\n]", "", str(font_name or "Arial Black")).strip()[:64] or "Arial Black"
    font_scale = bounded(font_scale, 100, 50, 200)
    bottom_margin_percent = bounded(bottom_margin_percent, 10.5, 4, 30)
    if vertical:  # 1.15.48: 9:16 Shorts captions sit at least 420 px above the bottom on 1920 px
        bottom_margin_percent = max(bottom_margin_percent, 22.0)
    outline_percent = bounded(outline_percent, 20, 0, 40)
    box_opacity = bounded(box_opacity, 40, 0, 100)
    color = _ass_rgb(highlight_color)
    primary = _ass_rgb(text_color)
    ass_outline_color = _ass_rgb(outline_color)
    ass_box_color = _ass_rgb(box_color)
    base_size = round(height * (0.092 if style == "karaoke" else 0.066 if style == "outline" else 0.052))
    if vertical:
        base_size = round(height * 0.05)  # about 96 px on 1920 px: big, bold, 2–3 words per line
    size = max(1, round(base_size * font_scale / 100))
    outline = max(0, round(size * outline_percent / 100))
    if style == "classic":
        background_alpha = round(255 * (100 - box_opacity) / 100)
        back_color = f"&H{background_alpha:02X}{ass_box_color[4:10]}&"
        border_style, shadow = 3, 0
    elif style == "outline":
        border_style, shadow, back_color = 1, max(1, round(size * 0.06)), "&H64000000&"
    else:
        border_style, shadow, back_color = 1, max(1, round(size * 0.07)), "&H64000000&"

    margin_v = round(height * 0.22) if vertical else 55
    style_line = (
        f"Style: Default,{font_name},{size},{primary},{primary},{ass_outline_color},{back_color},"
        f"-1,0,0,0,100,100,0,0,{border_style},{outline},{shadow},2,50,50,{margin_v},1"
    )
    header = "\n".join(
        [
            "[Script Info]",
            "Title: FlowBatch Studio subtitles",
            "ScriptType: v4.00+",
            "WrapStyle: 2",
            "ScaledBorderAndShadow: yes",
            f"PlayResX: {width}",
            f"PlayResY: {height}",
            "YCbCr Matrix: TV.709",
            "",
            "[V4+ Styles]",
            "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
            style_line,
            "",
            "[Events]",
            "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
        ]
    )

    events: list[tuple[float, str]] = []
    for scheduled in scenes:
        text = scheduled.scene.narration.strip()
        if not text:
            continue
        duration = scheduled.end_sec - scheduled.start_sec
        if duration <= 0:
            continue
        speech = (speech_by_scene or {}).get(scheduled.scene.number)
        word_spans = (word_spans_by_scene or {}).get(scheduled.scene.number)
        groups = karaoke_groups(text, duration, speech, word_spans, max_chars=14 if vertical else 22)
        for group in groups:
            group_start = scheduled.start_sec + group.start
            group_end = scheduled.start_sec + group.end
            if style == "karaoke":
                shown = [word.text.upper() for word in group.words]
                words = group.words
                for active, word in enumerate(words):
                    # Keep the caption on screen until the next spoken word starts. Ending each event
                    # at the word's own end leaves a blank frame between words (the caption blinks).
                    if word.end - word.start < 0.01:
                        continue  # zero-length word (no speech found): the next word takes over
                    start = scheduled.start_sec + word.start
                    next_start = next(
                        (later.start for later in words[active + 1:] if later.end - later.start >= 0.01),
                        group.end,
                    )
                    end = scheduled.start_sec + max(word.end, next_start)
                    pieces = []
                    for index, shown_word in enumerate(shown):
                        escaped = _escape_ass_text(shown_word)
                        word_color = color if index == active else primary
                        pieces.append(f"{{\\c{word_color}}}{escaped}")
                    caption = " ".join(pieces)
                    y = round(height * (100 - bottom_margin_percent) / 100)
                    caption = f"{{\\an2\\pos({width // 2},{y})\\bord{outline}\\shad{shadow}}}{caption}"
                    line = (
                        f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Default,,0,0,0,,{caption}"
                    )
                    events.append((start, line))
            else:
                phrase = _escape_ass_text(group.text)
                if not phrase:
                    continue
                y = round(height * (100 - bottom_margin_percent) / 100)
                caption = f"{{\\an2\\pos({width // 2},{y})\\bord{outline}\\shad{shadow}}}{phrase}"
                line = (
                    f"Dialogue: 0,{_ass_time(group_start)},{_ass_time(group_end)},Default,,0,0,0,,{caption}"
                )
                events.append((group_start, line))

    events.sort(key=lambda item: item[0])
    return header + "\n" + "\n".join(line for _, line in events) + "\n"


def make_srt(
    scenes: Iterable[ScheduledScene],
    speech_by_scene: dict[int, list[tuple[float, float]]] | None = None,
    word_spans_by_scene: dict[int, list[tuple[float, float]]] | None = None,
) -> str:
    cues: list[tuple[float, float, str]] = []
    for scheduled in scenes:
        text = scheduled.scene.narration.strip()
        if not text:
            continue
        duration = scheduled.end_sec - scheduled.start_sec
        speech = (speech_by_scene or {}).get(scheduled.scene.number)
        word_spans = (word_spans_by_scene or {}).get(scheduled.scene.number)
        for group in karaoke_groups(text, duration, speech, word_spans):
            phrase = group.text.strip()
            if phrase:
                cues.append((scheduled.start_sec + group.start, scheduled.start_sec + group.end, phrase))
    cues.sort(key=lambda cue: cue[0])

    def srt_time(value: float) -> str:
        milliseconds = max(0, round(value * 1000))
        hours, milliseconds = divmod(milliseconds, 3_600_000)
        minutes, milliseconds = divmod(milliseconds, 60_000)
        seconds, milliseconds = divmod(milliseconds, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"

    output: list[str] = []
    for index, (start, end, phrase) in enumerate(cues, 1):
        output.extend([str(index), f"{srt_time(start)} --> {srt_time(end)}", phrase, ""])
    return "\n".join(output)
