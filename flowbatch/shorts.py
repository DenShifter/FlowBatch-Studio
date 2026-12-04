"""YouTube Shorts (1.15.48): 9:16 clips cut from a finished 16:9 video.

Two jobs live here:
- choosing the windows: sentence and pause boundaries from the video's .srt, ranked by speech density,
  top N non-overlapping; without timings, N points spread over 10–85 % of the video;
- cutting each window to 1080×1920 with a reframing filter, vertical captions retimed to 0.0 s, and
  the same loudness target as the long video.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from .ffmpeg import (
    LOUDNESS_FILTER,
    _creation_flags,
    final_metadata_args,
    run_command,
    shorts_reframe_filter,
    video_encoder_args,
)
from .models import SHORTS_FPS, SHORTS_HEIGHT, SHORTS_SKIP_HEAD_SEC, SHORTS_WIDTH, SceneSpec, ScheduledScene
from .renderer import RenderError, _subtitles_filter
from .subtitles import make_ass

PAUSE_SEC = 0.45            # a silence this long is a boundary even without punctuation
MIN_FILL = 0.8               # a clip ends between 80 % and 100 % of the requested length, never past it
UNIFORM_RANGE = (0.10, 0.85)  # without timings: start points spread over this share of the video


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    width: int
    height: int
    has_audio: bool


_TIME = re.compile(r"(\d+):(\d{1,2}):(\d{1,2})[,.](\d{1,3})")


def _parse_time(value: str) -> float:
    match = _TIME.search(value)
    if not match:
        raise ValueError(f"Не понимаю время субтитров: {value!r}")
    hours, minutes, seconds, millis = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(millis.ljust(3, "0")) / 1000


def parse_srt(text: str) -> list[Cue]:
    """Cues from an SRT file. Formatting tags are dropped; empty or backwards cues are skipped."""
    cues: list[Cue] = []
    normalized = str(text or "").replace("\ufeff", "").replace("\r\n", "\n").strip()
    for block in re.split(r"\n\s*\n", normalized):
        lines = [line for line in block.split("\n") if line.strip()]
        index = 1 if lines and "-->" not in lines[0] else 0
        if index >= len(lines) or "-->" not in lines[index]:
            continue
        left, right = lines[index].split("-->", 1)
        start, end = _parse_time(left), _parse_time(right)
        body = re.sub(r"<[^>]+>|\{[^}]*\}", "", " ".join(line.strip() for line in lines[index + 1:])).strip()
        if body and end > start:
            cues.append(Cue(start, end, body))
    return cues


def load_cues(path: Path | None) -> list[Cue]:
    if path is None or not Path(path).is_file():
        return []
    try:
        return parse_srt(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []


_MEDIA_SIZE = re.compile(r", (\d{2,5})x(\d{2,5})[ ,]")
_MEDIA_DURATION = re.compile(r"Duration: (\d+):(\d{2}):(\d{2}(?:\.\d+)?)")


def probe_media(ffmpeg: str, path: Path) -> MediaInfo:
    """Duration, size and audio presence from `ffmpeg -i` (the bundled FFmpeg has no ffprobe)."""
    completed = subprocess.run(
        [str(ffmpeg), "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=_creation_flags(), timeout=120,
    )
    report = completed.stderr or ""
    duration = _MEDIA_DURATION.search(report)
    if not duration:
        raise RenderError(f"Не удалось прочитать длительность видео: {path.name}.")
    seconds = int(duration.group(1)) * 3600 + int(duration.group(2)) * 60 + float(duration.group(3))
    width = height = 0
    video_line = next((line for line in report.splitlines() if "Video:" in line), "")
    size = _MEDIA_SIZE.search(video_line)
    if size:
        width, height = int(size.group(1)), int(size.group(2))
    return MediaInfo(seconds, width, height, any("Audio:" in line for line in report.splitlines()))


def _ends_sentence(text: str) -> bool:
    return bool(re.search(r"[.!?…][\"»”')\]]*$", text.strip()))


def _boundaries(cues: Sequence[Cue]) -> tuple[list[float], list[float]]:
    """Possible clip starts and ends: after a sentence end or a pause of at least PAUSE_SEC."""
    starts: set[float] = set()
    ends: set[float] = set()
    for index, cue in enumerate(cues):
        previous = cues[index - 1] if index else None
        if previous is None or cue.start - previous.end >= PAUSE_SEC or _ends_sentence(previous.text):
            starts.add(round(cue.start, 3))
        following = cues[index + 1] if index + 1 < len(cues) else None
        if following is None or following.start - cue.end >= PAUSE_SEC or _ends_sentence(cue.text):
            ends.add(round(cue.end, 3))
    return sorted(starts), sorted(ends)


def _speech_seconds(cues: Sequence[Cue], start: float, end: float) -> float:
    return sum(max(0.0, min(cue.end, end) - max(cue.start, start)) for cue in cues)


def _overlaps(window: tuple[float, float], others: Sequence[tuple[float, float]]) -> bool:
    return any(window[0] < other[1] and other[0] < window[1] for other in others)


def _uniform_windows(duration: float, count: int, clip_sec: float, skip_head: float, limit: float):
    low = max(skip_head, UNIFORM_RANGE[0] * duration)
    high = min(UNIFORM_RANGE[1] * duration, limit - clip_sec)
    if high < low:  # short video: use the whole allowed span instead of the 10–85 % band
        low, high = skip_head, limit - clip_sec
    if high < low:
        raise ValueError("Видео слишком короткое для нарезки Shorts такой длительности.")
    if count == 1:
        starts = [(low + high) / 2]
    else:
        starts = [low + (high - low) * index / (count - 1) for index in range(count)]
    windows = [(round(start, 3), round(start + clip_sec, 3)) for start in starts]
    for left, right in zip(windows, windows[1:]):
        if left[1] > right[0]:
            raise ValueError(
                f"{count} Shorts по {clip_sec:.0f} с не помещаются без наложения в этом видео. Уменьшите количество или длительность."
            )
    return windows


def pick_windows(
    duration: float,
    count: int,
    clip_sec: float,
    cues: Sequence[Cue] = (),
    *,
    skip_head: float = SHORTS_SKIP_HEAD_SEC,
    outro_sec: float = 0.0,
) -> list[tuple[float, float]]:
    """Non-overlapping (start, end) windows, sorted by time.

    The first `skip_head` seconds and the end card (`outro_sec`) are never used.
    With cues, windows run from sentence/pause boundary to boundary and are ranked by speech density.
    Without cues, `count` start points are spread evenly over 10–85 % of the video.
    """
    if count < 1 or clip_sec <= 0:
        raise ValueError("Нужно хотя бы одно Short положительной длительности.")
    limit = duration - max(0.0, float(outro_sec or 0.0))
    if limit - skip_head < clip_sec:
        raise ValueError("Видео слишком короткое для нарезки Shorts такой длительности.")

    ranked: list[tuple[float, float, float]] = []
    if cues:
        starts, ends = _boundaries(cues)
        for start in starts:
            if start < skip_head or start + MIN_FILL * clip_sec > limit:
                continue
            upper = min(limit, start + clip_sec)
            options = [end for end in ends if start + MIN_FILL * clip_sec <= end <= upper]
            if not options:
                continue
            end = max(options)  # the latest sentence end that still fits the requested length
            density = _speech_seconds(cues, start, end) / (end - start)
            ranked.append((density, start, end))
    chosen: list[tuple[float, float]] = []
    for _density, start, end in sorted(ranked, key=lambda item: (-item[0], item[1])):
        if len(chosen) == count:
            break
        if not _overlaps((start, end), chosen):
            chosen.append((start, end))
    if len(chosen) < count:
        if not cues:
            return _uniform_windows(duration, count, clip_sec, skip_head, limit)  # raises if they would overlap
        # Not enough sentence-bounded windows: keep them and top up evenly, never overlapping them.
        chosen = _top_up_windows(duration, chosen, count, clip_sec, skip_head, limit)
        if len(chosen) < count:
            raise ValueError(f"{count} Shorts по {clip_sec:.0f} с не помещаются без наложения в этом видео.")
    return sorted(chosen)


def _top_up_windows(duration, chosen, count, clip_sec, skip_head, limit):
    filled = list(chosen)
    try:
        candidates = list(_uniform_windows(duration, count, clip_sec, skip_head, limit))
    except ValueError:  # evenly spaced windows would overlap: the fine grid below still tries
        candidates = []
    low, high = skip_head, limit - clip_sec
    steps = max(8, 8 * count)
    if high >= low:
        candidates += [(low + (high - low) * i / steps, 0.0) for i in range(steps + 1)]
    for start, _end in candidates:
        if len(filled) == count:
            break
        window = (float(start), float(start) + clip_sec)
        if window[1] <= limit and not _overlaps(window, filled):
            filled.append(window)
    return filled


def clip_ass(cues: Sequence[Cue], start: float, end: float, *, font_name: str = "Arial Black") -> str:
    """Vertical captions for one clip: the cues inside the window, retimed so the clip starts at 0.0 s."""
    schedules: list[ScheduledScene] = []
    for number, cue in enumerate(cues, start=1):
        if cue.end <= start or cue.start >= end:
            continue
        local_start = max(cue.start, start) - start
        local_end = min(cue.end, end) - start
        schedules.append(
            ScheduledScene(
                scene=SceneSpec(number=number, prompt="", narration=cue.text),
                start_frame=0,
                end_frame=max(1, round((local_end - local_start) * SHORTS_FPS)),
                frames=max(1, round((local_end - local_start) * SHORTS_FPS)),
                start_sec=local_start,
                end_sec=local_end,
            )
        )
    return make_ass(
        schedules, SHORTS_WIDTH, SHORTS_HEIGHT, style="karaoke", font_name=font_name,
        vertical=True,
    )


def render_short(
    ffmpeg: str,
    source: Path,
    output: Path,
    *,
    start: float,
    end: float,
    mode: str,
    subtitles_text: str,
    title: str | None,
    language: str | None,
    encoder: str = "libx264",
    log: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Cut one clip, reframe it to 1080×1920 and burn in the vertical captions."""
    duration = max(0.1, end - start)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="flowbatch_short_") as scratch:
        scratch_dir = Path(scratch)
        ass_path = scratch_dir / "captions.ass"
        ass_path.write_text(subtitles_text, encoding="utf-8-sig")
        graph = shorts_reframe_filter(mode, SHORTS_WIDTH, SHORTS_HEIGHT)
        graph += f";[v]{_subtitles_filter(ass_path, scratch_dir)}[vout]"
        command = [
            ffmpeg, "-hide_banner", "-y",
            "-ss", f"{start:.3f}", "-i", str(source), "-t", f"{duration:.3f}",
            "-filter_complex", graph,
            "-map", "[vout]", "-map", "0:a:0?",
            "-r", str(SHORTS_FPS), "-pix_fmt", "yuv420p",
            *video_encoder_args(encoder),
            "-af", LOUDNESS_FILTER,
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            *final_metadata_args(language, title),
            str(output),
        ]
        run_command(command, cwd=scratch_dir, log=log, expected_duration=duration, cancel_event=cancel_event)
    return output


def short_file_name(safe_title: str, index: int, language: str) -> str:
    return f"{safe_title}_short_{index}_{language}.mp4"


def slice_shorts(
    ffmpeg: str,
    source: Path,
    output_dir: Path,
    *,
    safe_title: str,
    language: str,
    count: int,
    duration_sec: float,
    mode: str,
    cues: Sequence[Cue] = (),
    outro_sec: float = 0.0,
    encoder: str = "libx264",
    title: str | None = None,
    log: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[Path]:
    """Cut `count` Shorts from one finished video into `output_dir`. Returns the written files."""
    info = probe_media(ffmpeg, source)
    windows = pick_windows(info.duration, count, duration_sec, cues, outro_sec=outro_sec)
    if log:
        log(f"Нарезка Shorts: {len(windows)} шт. по ~{duration_sec:.0f} с из «{source.name}» ({info.duration:.1f} с).")
    written: list[Path] = []
    for index, (start, end) in enumerate(windows, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise RenderError("Нарезка Shorts остановлена пользователем.")
        target = output_dir / short_file_name(safe_title, index, language)
        if log:
            log(f"Short {index}: {start:.1f}–{end:.1f} с → {target.name}")
        written.append(
            render_short(
                ffmpeg, source, target, start=start, end=end, mode=mode,
                subtitles_text=clip_ass(cues, start, end), title=title, language=language,
                encoder=encoder, log=log, cancel_event=cancel_event,
            )
        )
    return written
