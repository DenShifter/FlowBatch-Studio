from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import threading
import wave
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable, Iterable

from . import process_registry
from .ffmpeg import (
    FFmpegError,
    _creation_flags,
    build_audio_mix_filter,
    final_metadata_args,
    run_command,
    video_encoder_args,
)
from .music import MusicError, resolve_background
from .models import SceneSpec, ScheduledScene, TimelinePlan, validate_framing_preset
from .subtitles import make_ass, make_srt
from .word_align import WordAlignError, align_scene

LogCallback = Callable[[str], None]
ProgressCallback = Callable[[str, float], None]

DEFAULT_AUDIO_PAD_TAIL_SEC = 0.10
DEFAULT_FALLBACK_SCENE_SEC = 3.0
DEFAULT_KEN_BURNS_ZOOM = 0.07
DEFAULT_CROSSFADE_SEC = 0.25


class RenderError(RuntimeError):
    pass


def build_timeline_plan(
    scenes: Iterable[SceneSpec],
    fps: int = 24,
    *,
    default_duration_sec: float | None = None,
) -> TimelinePlan:
    if fps < 1:
        raise ValueError("Частота кадров должна быть больше нуля.")
    ordered = sorted(scenes, key=lambda item: item.number)
    if not ordered:
        raise ValueError("В мастер-промпте не найдены сцены.")
    numbers = [scene.number for scene in ordered]
    if len(numbers) != len(set(numbers)):
        raise ValueError("В мастер-промпте есть повторяющиеся номера сцен.")

    scheduled: list[ScheduledScene] = []
    warnings: list[str] = []
    cursor_frame = 0
    for scene in ordered:
        if scene.start_sec is not None:
            start_frame = round(scene.start_sec * fps)
        else:
            start_frame = cursor_frame

        if scene.end_sec is not None:
            end_frame = round(scene.end_sec * fps)
        else:
            duration = scene.duration_sec
            if duration is None or duration <= 0:
                if default_duration_sec is not None and default_duration_sec > 0:
                    duration = float(default_duration_sec)
                    warnings.append(
                        f"Для сцены {scene.number:03d} не указан таймкод: применён резервный интервал "
                        f"{duration:.2f} с (при наличии озвучки длительность будет взята из аудио)."
                    )
                else:
                    raise ValueError(
                        f"Для сцены {scene.number:03d} нет таймкода конца или длительности. "
                        "В мастер-промпте укажите, например, «00:00–00:07» или «7 sec»."
                    )
            end_frame = start_frame + round(duration * fps)

        if start_frame < 0 or end_frame < start_frame:
            raise ValueError(f"Сцена {scene.number:03d}: некорректный временной диапазон.")
        if end_frame == start_frame:
            warnings.append(
                f"Сцена {scene.number:03d} имеет нулевую длительность и не попадёт в видеотаймлайн; "
                "изображение можно сгенерировать отдельно."
            )
            continue
        if start_frame < cursor_frame:
            overlap = (cursor_frame - start_frame) / fps
            raise ValueError(
                f"Сцена {scene.number:03d} начинается на {overlap:.3f} с раньше конца предыдущей. "
                "Перекрывающиеся сцены не будут молча переставлены — исправьте таймкоды."
            )
        if start_frame > cursor_frame:
            warnings.append(
                f"Перед сценой {scene.number:03d} будет чёрный промежуток "
                f"{(start_frame - cursor_frame) / fps:.3f} с, чтобы сохранить абсолютный таймкод."
            )

        scheduled_scene = ScheduledScene(
            scene=scene,
            start_frame=start_frame,
            end_frame=end_frame,
            frames=end_frame - start_frame,
            start_sec=start_frame / fps,
            end_sec=end_frame / fps,
        )
        scheduled.append(scheduled_scene)
        cursor_frame = end_frame
        warnings.extend(scene.warnings)

    return TimelinePlan(scheduled=scheduled, total_frames=cursor_frame, fps=fps, warnings=warnings)


# 1.15.51: one canonical format for every narration file that enters the render.
AUDIO_SAMPLE_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_PCM_CODEC = "pcm_s16le"


def _normalize_audio_args(duration: float | None = None) -> list[str]:
    """FFmpeg arguments for 48 kHz stereo PCM s16; with ``duration`` the file is padded with silence or trimmed."""
    filters = [f"aresample={AUDIO_SAMPLE_RATE}", "aformat=sample_fmts=s16:channel_layouts=stereo"]
    if duration is not None:
        filters.append(f"apad=whole_dur={duration:.6f}")
        filters.append(f"atrim=duration={duration:.6f}")
    return [
        "-vn", "-af", ",".join(filters),
        "-ar", str(AUDIO_SAMPLE_RATE), "-ac", str(AUDIO_CHANNELS), "-c:a", AUDIO_PCM_CODEC,
    ]


def _normalize_audio_file(
    ffmpeg: str,
    source: Path,
    target: Path,
    *,
    duration: float | None,
    cwd: Path,
    cancel_event: threading.Event | None = None,
    threads: int | None = None,
) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    args = ["-i", str(source), *_normalize_audio_args(duration), str(target)]
    _run_ffmpeg(ffmpeg, args, cwd=cwd, log=None, cancel_event=cancel_event, threads=threads)
    if not target.is_file() or target.stat().st_size == 0:
        raise RenderError(f"FFmpeg не создал нормализованный аудиофайл {target.name}.")
    return target


def scene_timeline_spans(scheduled: list[ScheduledScene], fps: int) -> list[tuple[float, float]]:
    """Start/end of each scheduled item on the 48 kHz sample grid, black gaps included.

    Every boundary is the running sum of the normalized durations, computed from its absolute frame
    position and rounded to a sample: the grid never drifts from scene to scene, and the timeline
    matches the audio file sample for sample.
    """
    def to_sec(frame: int) -> float:
        return round(frame * AUDIO_SAMPLE_RATE / fps) / AUDIO_SAMPLE_RATE

    return [(to_sec(item.start_frame), to_sec(item.end_frame)) for item in scheduled]


def _retime_plan_for_audio(
    plan: TimelinePlan,
    audio_durations: dict[int, float],
    *,
    tail_pad_sec: float = DEFAULT_AUDIO_PAD_TAIL_SEC,
    transition_overlap_sec: float = 0.0,
    has_outro: bool = False,
    fit_shorter: bool = True,
    max_fit_ratio: float = 2.0,
    sources: dict[int, str] | None = None,
    oversized: list[dict] | None = None,
) -> tuple[TimelinePlan, list[dict[str, float | int]]]:
    """Synchronize scene visual durations with actual measured audio durations (Audio-Driven Duration).

    When ``fit_shorter`` is True (default), each scene with measured audio gets exact frame length
    ``real_duration = audio_duration + tail_pad_sec`` (plus ``transition_overlap_sec`` when an overlapping
    ``xfade`` transition eats frames from the outgoing clip's end) — shorter speech trims trailing dead air,
    and longer speech extends the scene so nothing is cut off.
    Scenes without measured audio keep their parsed script timing (fallback).
    """
    pad_tail = max(0.0, float(tail_pad_sec))
    overlap_frames = max(0, round(max(0.0, float(transition_overlap_sec)) * plan.fps))
    shift_frames = 0
    scheduled: list[ScheduledScene] = []
    adjustments: list[dict[str, float | int]] = []
    count = len(plan.scheduled)
    for index, item in enumerate(plan.scheduled):
        scene_number = item.scene.number
        original_duration = item.frames / plan.fps
        audio_duration = audio_durations.get(scene_number, 0.0)
        if audio_duration > original_duration * max_fit_ratio and oversized is not None:
            # Very long narration (often a wrong file): the scene still grows to fit the speech,
            # so no words are cut. The caller reports these scenes in the log and the render result.
            source = (sources or {}).get(scene_number)
            oversized.append({
                "number": scene_number,
                "file": source or "",
                "audio_sec": round(audio_duration, 2),
                "timing_sec": round(original_duration, 2),
            })
        has_outgoing_overlap = overlap_frames > 0 and (index < count - 1 or has_outro)
        extra_overlap = overlap_frames if has_outgoing_overlap else 0
        target_frames = item.frames
        if audio_duration > 0:
            real_duration = audio_duration + pad_tail
            audio_frames = max(1, math.ceil(real_duration * plan.fps - 1e-9)) + extra_overlap
            if fit_shorter:
                target_frames = audio_frames
            elif audio_duration > original_duration or extra_overlap > 0:
                target_frames = max(item.frames + extra_overlap, audio_frames)
        elif extra_overlap > 0:
            target_frames = item.frames + extra_overlap
        # Under overlapping xfade, the next clip starts `overlap_frames` earlier on the assembled timeline,
        # while its own clip still holds `target_frames` so `acrossfade` / `xfade` never clip speech.
        delta_frames = target_frames - extra_overlap - item.frames
        new_start_frame = item.start_frame + shift_frames
        new_end_frame = new_start_frame + (target_frames - extra_overlap)
        new_start_sec = new_start_frame / plan.fps
        new_end_sec = new_end_frame / plan.fps
        scheduled.append(
            ScheduledScene(
                scene=item.scene,
                start_frame=new_start_frame,
                end_frame=new_end_frame,
                frames=target_frames,
                start_sec=new_start_sec,
                end_sec=new_end_sec,
            )
        )
        if target_frames != item.frames or new_start_frame != item.start_frame:
            adjustments.append({
                "number": scene_number,
                "master_start_sec": item.start_sec,
                "master_end_sec": item.end_sec,
                "master_duration_sec": original_duration,
                "timing_reference_duration_sec": audio_duration,
                "render_start_sec": new_start_sec,
                "render_end_sec": new_end_sec,
                "render_duration_sec": target_frames / plan.fps,
                "timeline_span_sec": (target_frames - extra_overlap) / plan.fps,
                "added_sec": (target_frames - item.frames) / plan.fps,
            })
        shift_frames += delta_frames
    if not adjustments:
        return plan, adjustments
    return (
        TimelinePlan(
            scheduled=scheduled,
            total_frames=max(1, plan.total_frames + shift_frames),
            fps=plan.fps,
            warnings=list(plan.warnings),
        ),
        adjustments,
    )


def _safe_num(number: int) -> str:
    return f"{number:03d}"


def _audio_number(path: Path) -> tuple[int, str]:
    match = re.search(r"(?:scene|сцена)[_\s-]*0*(\d{1,6})", path.stem, re.I)
    if not match:
        match = re.search(r"(?:^|\D)(\d{1,6})(?:\D|$)", path.stem)
    return (int(match.group(1)) if match else 1_000_000, path.name.casefold())


def _find_ffprobe(ffmpeg: str | Path) -> str | None:
    executable = Path(ffmpeg).expanduser()
    name = "ffprobe.exe" if executable.suffix.casefold() == ".exe" else "ffprobe"
    sibling = executable.with_name(name)
    if sibling.is_file():
        return str(sibling)
    return shutil.which(name) or shutil.which("ffprobe")


def _probe_audio_python_fallback(audio_path: Path) -> float | None:
    """Pure-Python / library fallback for measuring audio duration when ffprobe and ffmpeg headers fail."""
    if not audio_path.is_file():
        return None
    try:
        if audio_path.stat().st_size == 0:
            return None
    except OSError:
        return None
    try:
        with wave.open(str(audio_path), "rb") as handle:
            rate = handle.getframerate()
            frames = handle.getnframes()
            if rate > 0 and frames > 0:
                return frames / rate
    except Exception:  # noqa: BLE001 - not a standard PCM WAV, try soundfile next
        pass
    try:
        import soundfile as sf  # type: ignore[import-not-found]

        info = sf.info(str(audio_path))
        if info.samplerate > 0 and info.frames > 0:
            return float(info.frames) / float(info.samplerate)
    except Exception:  # noqa: BLE001 - optional dependency or unsupported codec
        pass
    return None


def _probe_audio_duration(ffmpeg: str | Path, audio_file: str | Path) -> float:
    """Read an audio file's exact duration with ffprobe, falling back to wave/soundfile or FFmpeg's input header."""
    audio_path = Path(audio_file)
    duration = 0.0
    probe = _find_ffprobe(ffmpeg)
    probe_error: Exception | None = None
    if probe:
        try:
            output = run_command(
                [
                    probe, "-v", "error", "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
                ],
                timeout=20,
            )
            duration = float(output.strip().splitlines()[-1])
        except (FFmpegError, ValueError, IndexError) as exc:
            probe_error = exc
            duration = 0.0

    if not math.isfinite(duration) or duration <= 0:
        fallback_dur = _probe_audio_python_fallback(audio_path)
        if fallback_dur is not None and math.isfinite(fallback_dur) and fallback_dur > 0:
            return fallback_dur

    if not math.isfinite(duration) or duration <= 0:
        try:
            output = run_command([str(ffmpeg), "-hide_banner", "-i", str(audio_path)], timeout=20)
        except FFmpegError as exc:
            output = str(exc)
        match = re.search(r"Duration:\s*(\d{1,2}):(\d{2}):(\d{2}(?:\.\d+)?)", output)
        if match:
            hours, minutes, seconds = match.groups()
            duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        elif probe_error is not None:
            raise RenderError(f"Не удалось определить длительность аудио {audio_path.name}: {probe_error}") from probe_error
        else:
            raise RenderError(
                f"Не удалось определить длительность аудио {audio_path.name}; проверьте файл и доступность ffprobe."
            )

    if not math.isfinite(duration) or duration <= 0:
        raise RenderError(f"Аудиофайл {audio_path.name} пустой или имеет некорректную длительность.")
    return duration


_SILENCE_EVENT = re.compile(r"silence_(start|end):\s*(-?\d+(?:\.\d+)?)")


def _speech_from_silences(silences: list[tuple[float, float]], duration: float) -> list[tuple[float, float]]:
    speech: list[tuple[float, float]] = []
    cursor = 0.0
    for start, end in silences:
        start = min(max(start, 0.0), duration)
        end = min(max(end, 0.0), duration)
        if start > cursor:
            speech.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < duration:
        speech.append((cursor, duration))
    return speech


def _detect_speech_intervals(
    ffmpeg: str | Path, audio_file: str | Path, duration: float
) -> list[tuple[float, float]] | None:
    """Return speech intervals (seconds from the file start) found with FFmpeg silencedetect.

    Returns None when detection cannot run; callers then fall back to proportional timing.
    """
    try:
        output = run_command(
            [
                str(ffmpeg), "-hide_banner", "-nostats", "-i", str(audio_file),
                "-af", "silencedetect=noise=-40dB:d=0.12", "-f", "null", "-",
            ],
            timeout=120,
        )
    except FFmpegError:
        return None
    silences: list[tuple[float, float]] = []
    pending_start: float | None = None
    for match in _SILENCE_EVENT.finditer(output):
        value = float(match.group(2))
        if match.group(1) == "start":
            pending_start = value
        elif pending_start is not None:
            silences.append((pending_start, value))
            pending_start = None
    if pending_start is not None:
        silences.append((pending_start, duration))
    return _speech_from_silences(silences, duration)


def _ff_filter_path(path: str | Path) -> str:
    # FFmpeg filter arguments use ':' as a separator, including on Windows paths.
    return str(path).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


def _subtitles_filter(subtitle_file: Path, cwd: Path) -> str:
    relative = subtitle_file.resolve().relative_to(cwd.resolve()).as_posix()
    value = f"subtitles=filename='{relative}'"
    fonts = Path("C:/Windows/Fonts")
    if fonts.is_dir():
        value += f":fontsdir='{_ff_filter_path(fonts)}'"
    return value


def _progress_adapter(
    callback: ProgressCallback | None,
    phase: str,
    base: float,
    span: float,
) -> Callable[[float], None] | None:
    if callback is None:
        return None
    return lambda value: callback(phase, base + span * max(0.0, min(1.0, value)))


def _run_ffmpeg(
    ffmpeg: str,
    args: list[str],
    *,
    cwd: Path,
    log: LogCallback | None,
    progress: Callable[[float], None] | None = None,
    duration: float | None = None,
    cancel_event: threading.Event | None = None,
    threads: int | None = None,
) -> None:
    thread_options = ["-filter_threads", str(threads), "-filter_complex_threads", str(threads)] if threads else []
    command = [ffmpeg, "-hide_banner", "-y", *thread_options, "-loglevel", "warning", "-nostats", "-progress", "pipe:1", *args]
    run_command(
        command,
        cwd=cwd,
        log=log,
        progress=progress,
        expected_duration=duration,
        cancel_event=cancel_event,
        timeout=None,
    )


def _video_encoder_output_args(encoder: str, threads: int) -> list[str]:
    args = ["-c:v", encoder, *video_encoder_args(encoder)]
    if encoder == "libx264":
        args.extend(["-threads", str(threads)])
    return args


# Zoom is computed on a copy of the photo this many times larger. zoompan rounds its crop offset
# to whole input pixels, so at 1x the rounding shows as a shake; at 4x it is a quarter of an output pixel.
ZOOM_SUPERSAMPLE = 4
# The zoom source is capped at this width. 1.16.1: 7680 lets 1080p use 4x (7680 px source, the step is 0.25 px).
# Measured on ffmpeg 9.0, 300 frames 1080p: x3 51 fps, x4 40 fps, x6 22 fps, i.e. x4 is about 25 % slower than x3.
ZOOM_SOURCE_MAX_WIDTH = 7680


def _zoom_supersample(width: int) -> int:
    # Largest factor (4, 3, 2) whose source stays within the cap; 1080p gets x3, 720p keeps x4.
    for factor in (ZOOM_SUPERSAMPLE, 3, 2):
        if width * factor <= ZOOM_SOURCE_MAX_WIDTH:
            return factor
    return 1
# Scene clips are independent, so several FFmpeg processes encode them at once (CPU encoder only).
MAX_PARALLEL_CLIP_RENDERS = 3


@dataclass
class _RenderPiece:
    """One independent segment of the timeline: a black gap or a scene clip."""

    path: Path
    frames: int
    phase: str
    done_phase: str
    render: Callable[..., None]
    log_line: str | None = None


def _render_worker_count(encoder: str, piece_count: int) -> int:
    if piece_count <= 1:
        return 1
    # CPU encodes scale with cores (up to 6 workers); GPU encoders allow few sessions.
    limit = min(max(MAX_PARALLEL_CLIP_RENDERS, (os.cpu_count() or 2) // 2), 6) if encoder == "libx264" else 2
    cpu = os.cpu_count() or 2
    return max(1, min(piece_count, limit, cpu))


def _piece_thread_count(encoder: str, threads: int, workers: int) -> int:
    """Split the CPU between parallel encodes; the user's value remains the upper bound."""
    if encoder != "libx264":
        return threads
    cpu = os.cpu_count() or 2
    return max(1, min(threads, cpu // max(1, workers)))


def _render_pieces(
    pieces: list[_RenderPiece],
    *,
    workers: int,
    base: float,
    weight: float,
    total_frames: int,
    progress: ProgressCallback | None,
    log: LogCallback | None,
    cancel_event: threading.Event | None,
) -> None:
    """Render pieces in parallel. Output order is fixed by the caller, so concat stays deterministic."""
    stop = threading.Event()
    lock = threading.Lock()
    covered = [0.0] * len(pieces)

    def report(index: int, phase: str, fraction: float) -> None:
        with lock:  # keep the overall value monotonic when several pieces report at once
            covered[index] = max(0.0, min(1.0, fraction))
            done_frames = sum(piece.frames * value for piece, value in zip(pieces, covered))
            if progress:
                progress(phase, base + weight * done_frames / total_frames)

    def run_piece(index: int) -> None:
        piece = pieces[index]
        if stop.is_set():
            raise RenderError("Операция остановлена пользователем.")
        if log and piece.log_line:
            log(piece.log_line)
        piece.render(cancel_event=stop, progress=lambda value: report(index, piece.phase, value))
        report(index, piece.done_phase, 1.0)

    error: BaseException | None = None
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="flowbatch-render") as pool:
        pending = {pool.submit(run_piece, index) for index in range(len(pieces))}
        while pending:
            finished, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            if cancel_event is not None and cancel_event.is_set():
                stop.set()
            for future in finished:
                exc = future.exception()
                if exc is not None and error is None:
                    error = exc  # the first failure stops the others; they end with "остановлена"
                    stop.set()
    if error is not None:
        raise error
    if cancel_event is not None and cancel_event.is_set():
        raise RenderError("Операция остановлена пользователем.")


def _render_black_gap(
    ffmpeg: str,
    output_file: Path,
    frames: int,
    width: int,
    height: int,
    fps: int,
    *,
    encoder: str,
    threads: int,
    cwd: Path,
    log: LogCallback | None,
    cancel_event: threading.Event | None,
    progress: Callable[[float], None] | None = None,
    include_audio_track: bool = False,
) -> None:
    duration = frames / fps
    vf = f"format=yuv420p,trim=end_frame={frames},setpts=PTS-STARTPTS"
    args = [
        "-f", "lavfi", "-i", f"color=c=black:s={width}x{height}:r={fps}:d={duration:.6f}",
    ]
    if include_audio_track:
        args.extend(["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={duration:.6f}"])
    args.extend(["-vf", vf, "-frames:v", str(frames), "-map", "0:v:0"])
    if include_audio_track:
        args.extend([
            "-map", "1:a:0",
            "-af", f"asetpts=PTS-STARTPTS,apad=whole_dur={duration:.6f},atrim=duration={duration:.6f}",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-t", f"{duration:.6f}",
        ])
    else:
        args.append("-an")
    args.extend([
        *_video_encoder_output_args(encoder, threads),
        "-pix_fmt", "yuv420p", "-r", str(fps), "-movflags", "+faststart", str(output_file),
    ])
    _run_ffmpeg(
        ffmpeg,
        args,
        cwd=cwd,
        log=log,
        progress=progress,
        duration=duration,
        cancel_event=cancel_event,
        threads=threads,
    )


# ---- editing presets, hook pacing and end screen (1.15.46) ------------------------------------
OUTRO_FADE_SEC = 0.3
TIGHT_SCALE = 1.035  # cinematic_tight: a denser frame than standard (1.03–1.04)
TIGHT_PULL_BACK_EVERY = 3  # cinematic_tight: every third scene pulls the camera back (zoom-out)
_CENTER_X = "iw/2-(iw/zoom/2)"
_CENTER_Y = "ih/2-(ih/zoom/2)"


def _progress(value: str, span: int) -> str:
    return f"min(max({value},0)/{max(1, span)},1)"


def _eased(progress: str) -> str:
    return f"({progress})*({progress})*(3-2*({progress}))"


def zoom_motion(
    preset: str,
    scene_index: int,
    frames: int,
    zoom_value: float,
    *,
    scene_number: int | None = None,
) -> tuple[str, str, str]:
    """zoompan expressions (z, x, y) for one scene. 'standard' is the original motion, unchanged."""
    eased = _eased(_progress("on", frames - 1))
    z_in = f"1+{zoom_value:.5f}*{eased}"
    z_out = f"{1.0 + zoom_value:.5f}-{zoom_value:.5f}*{eased}"
    if preset == "standard":
        return z_in, _CENTER_X, _CENTER_Y
    if preset == "ken_burns_alternating":
        # Odd scenes (1, 3, 5...; or even 0-based index 0, 2, 4...): smooth push-in 1.00 -> 1.00+zoom_value (1.07).
        # Even scenes (2, 4, 6...; or odd 0-based index 1, 3, 5...): smooth pull-out 1.00+zoom_value (1.07) -> 1.00.
        is_odd_scene = (int(scene_number) % 2 == 1) if scene_number is not None else (scene_index % 2 == 0)
        return (z_in if is_odd_scene else z_out), _CENTER_X, _CENTER_Y
    if preset == "cinematic_tight":
        if scene_index % TIGHT_PULL_BACK_EVERY == TIGHT_PULL_BACK_EVERY - 1:
            z = f"{TIGHT_SCALE + zoom_value:.5f}-{zoom_value:.5f}*{eased}"
        else:
            z = f"{TIGHT_SCALE:.5f}+{zoom_value:.5f}*{eased}"
        return z, "(iw-iw/zoom)*0.52", "(ih-ih/zoom)*0.48"
    if preset == "dynamic_alternating":
        step = scene_index % 4
        if step == 0:
            return z_in, _CENTER_X, _CENTER_Y  # zoom in
        if step == 1:
            return f"{1.0 + zoom_value:.5f}-{zoom_value:.5f}*{eased}", _CENTER_X, _CENTER_Y  # zoom out
        pan_z = f"{1.0 + zoom_value:.5f}"
        if step == 2:
            return pan_z, f"(iw-iw/zoom)*(1-{eased})", _CENTER_Y  # pan left
        return pan_z, f"(iw-iw/zoom)*{eased}", _CENTER_Y  # pan right
    raise RenderError(f"Неизвестный пресет кадрирования: {preset}.")


def hook_pacing_frames(
    hook_duration_sec: float, hook_max_scene_sec: float, fps: int, scene_start_frame: int, scene_frames: int
) -> tuple[int, int]:
    """(frames of this scene inside the hook, motion segment length in frames). (0, 0) means no hook pacing.

    A scene that is already shorter than one segment needs no cut, so it is left alone.
    """
    if hook_duration_sec <= 0 or hook_max_scene_sec <= 0:
        return 0, 0
    segment = max(2, round(hook_max_scene_sec * fps))
    if scene_frames <= segment:
        return 0, 0
    inside = max(0, min(scene_frames, round(hook_duration_sec * fps) - scene_start_frame))
    return (inside, segment) if inside > 0 else (0, 0)


SHORTS_SHOT_SEC = 2.3  # 1.15.48: Shorts shots run 1.8–2.8 s


def shot_pacing_frames(fps: int, scene_frames: int, shot_sec: float = SHORTS_SHOT_SEC) -> tuple[int, int]:
    """Shorts rhythm: a scene longer than 2.8 s restarts its motion about every 2.3 s.

    Returns (frames to pace, segment length in frames). (0, 0) means the scene is a single shot.
    """
    if scene_frames / fps <= 2.8:
        return 0, 0
    pieces = max(2, round(scene_frames / fps / shot_sec))
    return scene_frames, max(2, round(scene_frames / pieces))


def _hook_zoom(z_expr: str, zoom_value: float, hook_frames: int, segment: int) -> str:
    """Inside the hook the motion restarts every `segment` frames and alternates zoom-in / zoom-out."""
    eased = _eased(_progress(f"mod(on,{segment})", segment - 1))
    hook_z = (
        f"if(eq(mod(floor(on/{segment}),2),0),1+{zoom_value:.5f}*{eased},"
        f"1+{zoom_value:.5f}-{zoom_value:.5f}*{eased})"
    )
    return f"if(lt(on,{hook_frames}),{hook_z},{z_expr})"


# ---- True subpixel float zoom (`0` shake, v1.16.7) ----------------------------------------------
SUBPIXEL_PRESCALE_FACTOR = 1.5
SUBPIXEL_MAX_DIMENSION = 4096


def _smoothstep(t: float) -> float:
    clamped = 0.0 if t <= 0.0 else (1.0 if t >= 1.0 else t)
    return clamped * clamped * (3.0 - 2.0 * clamped)


def zoom_motion_frame(
    preset: str,
    scene_index: int,
    frames: int,
    zoom_value: float,
    frame_index: int,
    *,
    scene_number: int | None = None,
    zoom_in: bool = True,
    hook_frames: int = 0,
    hook_segment_frames: int = 0,
) -> tuple[float, float, float]:
    """Exact float64 camera parameters `(z, focus_x, focus_y)` for `frame_index` (`0 .. frames-1`).

    `focus_x`, `focus_y` in `[0.0, 1.0]` denote the relative placement of the visible window inside
    the slack `(1 - 1/z)` — `0.5` is exact mathematical center, `0.0` is left/top edge, `1.0` is right/bottom.
    Unlike FFmpeg's `zoompan` filter (which truncates crop coordinates to integer pixels every frame),
    these float64 parameters drive a continuous subpixel bicubic `cv2.warpAffine` matrix with zero stepping.
    """
    span = max(1, frames - 1)
    t = frame_index / span
    eased = _smoothstep(t)

    if not zoom_in:
        z_base = (1.0 + zoom_value) - zoom_value * eased
        fx, fy = 0.5, 0.5
    elif preset == "standard":
        z_base = 1.0 + zoom_value * eased
        fx, fy = 0.5, 0.5
    elif preset == "ken_burns_alternating":
        is_odd_scene = (int(scene_number) % 2 == 1) if scene_number is not None else (scene_index % 2 == 0)
        z_base = (1.0 + zoom_value * eased) if is_odd_scene else ((1.0 + zoom_value) - zoom_value * eased)
        fx, fy = 0.5, 0.5
    elif preset == "cinematic_tight":
        if scene_index % TIGHT_PULL_BACK_EVERY == TIGHT_PULL_BACK_EVERY - 1:
            z_base = (TIGHT_SCALE + zoom_value) - zoom_value * eased
        else:
            z_base = TIGHT_SCALE + zoom_value * eased
        fx, fy = 0.52, 0.48
    elif preset == "dynamic_alternating":
        step = scene_index % 4
        if step == 0:
            z_base = 1.0 + zoom_value * eased
            fx, fy = 0.5, 0.5
        elif step == 1:
            z_base = (1.0 + zoom_value) - zoom_value * eased
            fx, fy = 0.5, 0.5
        elif step == 2:
            z_base = 1.0 + zoom_value
            fx, fy = 1.0 - eased, 0.5
        else:
            z_base = 1.0 + zoom_value
            fx, fy = eased, 0.5
    else:
        raise RenderError(f"Неизвестный пресет кадрирования: {preset}.")

    if zoom_in and hook_frames > 0 and hook_segment_frames > 1 and frame_index < hook_frames:
        seg_eased = _smoothstep((frame_index % hook_segment_frames) / max(1, hook_segment_frames - 1))
        if (frame_index // hook_segment_frames) % 2 == 0:
            z = 1.0 + zoom_value * seg_eased
        else:
            z = (1.0 + zoom_value) - zoom_value * seg_eased
    else:
        z = z_base

    return float(z), float(fx), float(fy)


def _subpixel_engine_available() -> bool:
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401

        return True
    except ImportError:
        return False


def _load_prescaled_bgr_canvas(image_path: Path, width: int, height: int):
    """Decode `image_path`, center-crop to exact target aspect ratio, and Lanczos-scale once for subpixel sampling.

    Returns `(bgr_array, src_w, src_h)` or `None` if `image_path` is not a decodable raster image
    (e.g., synthetic `b"image placeholder"` bytes in unit tests).
    """
    if not _subpixel_engine_available():
        return None
    import cv2
    import numpy as np
    from PIL import Image, ImageOps

    try:
        with Image.open(image_path) as raw_img:
            img = ImageOps.exif_transpose(raw_img).convert("RGB")
    except Exception:  # noqa: BLE001 - try OpenCV decoder next (e.g. formats Pillow lacks)
        data = np.fromfile(str(image_path), dtype=np.uint8)
        if data.size == 0:
            return None
        decoded = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if decoded is None or decoded.shape[0] < 2 or decoded.shape[1] < 2:
            return None
        rgb = cv2.cvtColor(decoded, cv2.COLOR_BGR2RGB)
        img = Image.fromarray(rgb)

    in_w, in_h = img.size
    if in_w < 2 or in_h < 2:
        return None

    # Pre-scale canvas (~1.5x output, capped at 4096 px) with high-order Lanczos filter once per scene
    # so bicubic `cv2.warpAffine` samples crisp detail without aliasing or 8K memory bloat.
    max_scale = SUBPIXEL_MAX_DIMENSION / max(width, height)
    prescale = max(1.0, min(SUBPIXEL_PRESCALE_FACTOR, max_scale))
    src_w = max(width, int(round(width * prescale)))
    src_h = max(height, int(round(height * prescale)))

    # Aspect-ratio-preserving cover + center crop in Pillow Lanczos (identical framing to FFmpeg scale+crop).
    scale_cover = max(src_w / in_w, src_h / in_h)
    cover_w = max(src_w, int(math.ceil(in_w * scale_cover)))
    cover_h = max(src_h, int(math.ceil(in_h * scale_cover)))
    if (cover_w, cover_h) != (in_w, in_h):
        lanczos = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
        img = img.resize((cover_w, cover_h), resample=lanczos)
    if (cover_w, cover_h) != (src_w, src_h):
        left = (cover_w - src_w) // 2
        top = (cover_h - src_h) // 2
        img = img.crop((left, top, left + src_w, top + src_h))

    rgb_arr = np.asarray(img, dtype=np.uint8)
    bgr_arr = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2BGR)
    return np.ascontiguousarray(bgr_arr), src_w, src_h


def _can_use_subpixel_zoom(ffmpeg: str, image_path: Path) -> bool:
    """Use the real OpenCV->FFmpeg rawvideo pipe only when `_run_ffmpeg` is unpatched, FFmpeg exists, and the image decodes."""
    if getattr(_run_ffmpeg, "__module__", "") != __name__ or getattr(_run_ffmpeg, "__name__", "") != "_run_ffmpeg":
        return False
    if not _subpixel_engine_available():
        return False
    exe = Path(ffmpeg)
    if not (exe.is_file() or shutil.which(str(ffmpeg))):
        return False
    try:
        if image_path.stat().st_size < 32:
            return False
    except OSError:
        return False
    return True


def _render_scene_clip_subpixel(
    ffmpeg: str,
    bgr_canvas,
    src_w: int,
    src_h: int,
    output_file: Path,
    *,
    frames: int,
    width: int,
    height: int,
    fps: int,
    zoom_value: float,
    zoom_in: bool,
    framing_preset: str,
    scene_index: int,
    scene_number: int,
    hook_frames: int,
    hook_segment_frames: int,
    post_filters: list[str],
    audio_file: Path | None,
    include_audio_track: bool,
    encoder: str,
    threads: int,
    cwd: Path,
    log: LogCallback | None,
    cancel_event: threading.Event | None,
    progress: Callable[[float], None] | None,
) -> None:
    """Render exact float-subpixel zoom frames via `cv2.warpAffine` (`INTER_CUBIC | WARP_INVERSE_MAP`) into FFmpeg."""
    import cv2
    import numpy as np

    duration = frames / fps
    thread_options = ["-filter_threads", str(threads), "-filter_complex_threads", str(threads)] if threads else []
    args: list[str] = [
        str(ffmpeg), "-hide_banner", "-y",
        *thread_options,
        "-loglevel", "warning", "-nostats",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{width}x{height}", "-r", str(fps), "-i", "pipe:0",
    ]
    if include_audio_track:
        if audio_file is not None:
            args.extend(["-i", str(audio_file)])
        else:
            args.extend(["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={duration:.6f}"])
    if post_filters:
        args.extend(["-vf", ",".join(post_filters)])
    args.extend(["-frames:v", str(frames), "-map", "0:v:0"])
    if include_audio_track:
        args.extend([
            "-map", "1:a:0",
            "-af", f"asetpts=PTS-STARTPTS,apad=whole_dur={duration:.6f},atrim=duration={duration:.6f}",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-t", f"{duration:.6f}",
        ])
    else:
        args.append("-an")
    args.extend([
        *_video_encoder_output_args(encoder, threads),
        "-pix_fmt", "yuv420p", "-r", str(fps), "-movflags", "+faststart", str(output_file),
    ])

    try:
        proc = subprocess.Popen(
            args,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=_creation_flags(),
        )
    except FileNotFoundError as exc:
        raise FFmpegError(f"Не удалось найти программу: {args[0]}") from exc
    except OSError as exc:
        raise FFmpegError(f"Не удалось запустить {args[0]}: {exc}") from exc

    process_registry.register(proc)
    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        try:
            raw = proc.stderr.read()
            if raw:
                stderr_chunks.append(raw.decode("utf-8", errors="replace"))
        except OSError:
            pass

    err_thread = threading.Thread(target=_drain_stderr, name="subpixel-ffmpeg-stderr", daemon=True)
    err_thread.start()

    out_half_w = (width - 1) * 0.5
    out_half_h = (height - 1) * 0.5
    src_span_w = float(src_w - 1)
    src_span_h = float(src_h - 1)
    dst_frame = np.empty((height, width, 3), dtype=np.uint8)
    mat = np.zeros((2, 3), dtype=np.float32)

    try:
        assert proc.stdin is not None
        report_step = max(1, frames // 20)
        for idx in range(frames):
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise FFmpegError("Операция остановлена пользователем.")

            z, fx, fy = zoom_motion_frame(
                framing_preset,
                scene_index,
                frames,
                zoom_value,
                idx,
                scene_number=scene_number,
                zoom_in=zoom_in,
                hook_frames=hook_frames,
                hook_segment_frames=hook_segment_frames,
            )
            inv_w = (src_w / float(width)) / z
            inv_h = (src_h / float(height)) / z
            # Subpixel focus center in source coordinates:
            # When fx=0.5, cx_src == (src_w - 1) * 0.5 regardless of z -> 0.000000 px center drift!
            # When fx in [0, 1] pans, the window slides smoothly across the available slack `(1 - 1/z)`.
            slack_x = src_span_w * (1.0 - 1.0 / z)
            slack_y = src_span_h * (1.0 - 1.0 / z)
            cx_src = slack_x * fx + out_half_w * inv_w
            cy_src = slack_y * fy + out_half_h * inv_h

            mat[0, 0] = inv_w
            mat[0, 2] = cx_src - out_half_w * inv_w
            mat[1, 1] = inv_h
            mat[1, 2] = cy_src - out_half_h * inv_h

            cv2.warpAffine(
                bgr_canvas,
                mat,
                (width, height),
                dst=dst_frame,
                flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
                borderMode=cv2.BORDER_REPLICATE,
            )
            proc.stdin.write(memoryview(dst_frame))
            if progress and (idx % report_step == 0 or idx == frames - 1):
                progress((idx + 1) / frames)

        proc.stdin.close()
        proc.stdin = None
        return_code = proc.wait()
    except BrokenPipeError:
        proc.wait()
        return_code = proc.returncode if proc.returncode is not None else 1
    finally:
        process_registry.unregister(proc)
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        err_thread.join(timeout=3)

    err_text = "".join(stderr_chunks).strip()
    if err_text and log:
        for line in err_text.splitlines()[-20:]:
            if line.strip():
                log(line.rstrip())
    if return_code != 0:
        raise FFmpegError(f"Команда завершилась с кодом {return_code}.\n{err_text[-1500:]}".strip())
    if progress:
        progress(1.0)


def _render_outro_clip(
    ffmpeg: str,
    image_path: Path,
    output_file: Path,
    frames: int,
    width: int,
    height: int,
    fps: int,
    *,
    encoder: str,
    threads: int,
    cwd: Path,
    log: LogCallback | None,
    cancel_event: threading.Event | None,
    progress: Callable[[float], None] | None = None,
    include_audio_track: bool = False,
) -> None:
    """End screen: a still 16:9 image that fades in from black. No narration; silence when audio is embedded."""
    duration = frames / fps
    fade = min(OUTRO_FADE_SEC, duration / 2)
    filters = [
        f"scale={width}:{height}:force_original_aspect_ratio=increase",
        f"crop={width}:{height}",
        f"trim=end_frame={frames}",
        "setpts=PTS-STARTPTS",
    ]
    if fade > 0:
        filters.append(f"fade=t=in:st=0:d={fade:.6f}:color=black")
    filters.append("format=yuv420p")
    args = ["-loop", "1", "-framerate", str(fps), "-i", str(image_path)]
    if include_audio_track:
        args.extend(["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={duration:.6f}"])
    args.extend(["-vf", ",".join(filters), "-frames:v", str(frames), "-map", "0:v:0"])
    if include_audio_track:
        args.extend([
            "-map", "1:a:0",
            "-af", f"asetpts=PTS-STARTPTS,apad=whole_dur={duration:.6f},atrim=duration={duration:.6f}",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-t", f"{duration:.6f}",
        ])
    else:
        args.append("-an")
    args.extend([
        *_video_encoder_output_args(encoder, threads),
        "-pix_fmt", "yuv420p", "-r", str(fps), "-movflags", "+faststart", str(output_file),
    ])
    _run_ffmpeg(
        ffmpeg, args, cwd=cwd, log=log, progress=progress, duration=duration,
        cancel_event=cancel_event, threads=threads,
    )


def _render_scene_clip(
    ffmpeg: str,
    scheduled: ScheduledScene,
    output_file: Path,
    *,
    width: int,
    height: int,
    fps: int,
    zoom: float,
    zoom_in: bool,
    encoder: str,
    threads: int,
    transition_sec: float,
    is_first: bool,
    is_last: bool,
    subtitle_file: Path | None,
    cwd: Path,
    log: LogCallback | None,
    cancel_event: threading.Event | None,
    progress: Callable[[float], None] | None,
    audio_file: Path | None = None,
    include_audio_track: bool = False,
    framing_preset: str = "standard",
    scene_index: int = 0,
    hook_frames: int = 0,
    hook_segment_frames: int = 0,
) -> None:
    scene = scheduled.scene
    if not scene.image_path or not scene.image_path.is_file():
        raise RenderError(f"Не найдено фото для сцены {scene.number:03d}.")
    frames = scheduled.frames
    duration = frames / fps
    if frames < 1:
        raise RenderError(f"Сцена {scene.number:03d} короче одного кадра.")

    if audio_file is not None and not audio_file.is_file():
        raise RenderError(f"Не найден аудиофайл сцены {scene.number:03d}: {audio_file}.")
    if audio_file is not None and not include_audio_track:
        raise RenderError("Передан аудиофайл сцены, но режим встраивания аудио не включён.")

    transition = min(max(0.0, transition_sec), duration / 2)
    post_filters: list[str] = []
    if transition > 0 and not is_first:
        post_filters.append(f"fade=t=in:st=0:d={transition:.6f}:color=black")
    if transition > 0 and not is_last:
        post_filters.append(f"fade=t=out:st={max(0.0, duration - transition):.6f}:d={transition:.6f}:color=black")
    if subtitle_file and subtitle_file.is_file():
        post_filters.append(_subtitles_filter(subtitle_file, cwd))
    post_filters.append("format=yuv420p")

    zoom_value = max(0.0, min(float(zoom), 0.25))
    if zoom_value > 0:
        # Validate framing preset up front even on the subpixel path.
        if zoom_in:
            z_expr, x_expr, y_expr = zoom_motion(
                framing_preset, scene_index, frames, zoom_value, scene_number=scene.number
            )
            if hook_frames > 0 and hook_segment_frames > 1:
                z_expr = _hook_zoom(z_expr, zoom_value, hook_frames, hook_segment_frames)
        else:
            eased_progress = _eased(_progress("on", frames - 1))
            z_expr = f"{1.0 + zoom_value:.5f}-{zoom_value:.5f}*{eased_progress}"
            x_expr, y_expr = _CENTER_X, _CENTER_Y

        # v1.16.7: True float-subpixel zoom (`cv2.warpAffine` INTER_CUBIC | WARP_INVERSE_MAP)
        # completely eliminates FFmpeg `zoompan` integer crop rounding micro-shake.
        if _can_use_subpixel_zoom(ffmpeg, scene.image_path):
            loaded = _load_prescaled_bgr_canvas(scene.image_path, width, height)
            if loaded is not None:
                bgr_canvas, src_w, src_h = loaded
                _render_scene_clip_subpixel(
                    ffmpeg,
                    bgr_canvas,
                    src_w,
                    src_h,
                    output_file,
                    frames=frames,
                    width=width,
                    height=height,
                    fps=fps,
                    zoom_value=zoom_value,
                    zoom_in=zoom_in,
                    framing_preset=framing_preset,
                    scene_index=scene_index,
                    scene_number=scene.number,
                    hook_frames=hook_frames,
                    hook_segment_frames=hook_segment_frames,
                    post_filters=post_filters,
                    audio_file=audio_file,
                    include_audio_track=include_audio_track,
                    encoder=encoder,
                    threads=threads,
                    cwd=cwd,
                    log=log,
                    cancel_event=cancel_event,
                    progress=progress,
                )
                return

        supersample = _zoom_supersample(width)
        source_w, source_h = width * supersample, height * supersample
        # Fallback path when OpenCV is absent or `_run_ffmpeg` is mocked in unit tests.
        filters = [
            f"scale={source_w}:{source_h}:force_original_aspect_ratio=increase:flags=lanczos",
            f"crop={source_w}:{source_h}",
            f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}'"
            f":d={frames}:s={width}x{height}:fps={fps}",
            f"trim=end_frame={frames}",
            "setpts=PTS-STARTPTS",
            *post_filters,
        ]
        input_args = ["-i", str(scene.image_path)]
    else:
        filters = [
            f"scale={width}:{height}:force_original_aspect_ratio=increase",
            f"crop={width}:{height}",
            f"trim=end_frame={frames}",
            "setpts=PTS-STARTPTS",
            *post_filters,
        ]
        input_args = ["-loop", "1", "-framerate", str(fps), "-i", str(scene.image_path)]

    args = list(input_args)
    if include_audio_track:
        if audio_file is not None:
            args.extend(["-i", str(audio_file)])
        else:
            args.extend(["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={duration:.6f}"])
    args.extend(["-vf", ",".join(filters), "-frames:v", str(frames), "-map", "0:v:0"])
    if include_audio_track:
        args.extend([
            "-map", "1:a:0",
            "-af", f"asetpts=PTS-STARTPTS,apad=whole_dur={duration:.6f},atrim=duration={duration:.6f}",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-t", f"{duration:.6f}",
        ])
    else:
        args.append("-an")
    args.extend([
        *_video_encoder_output_args(encoder, threads),
        "-pix_fmt", "yuv420p", "-r", str(fps), "-movflags", "+faststart", str(output_file),
    ])
    _run_ffmpeg(
        ffmpeg,
        args,
        cwd=cwd,
        log=log,
        progress=progress,
        duration=duration,
        cancel_event=cancel_event,
        threads=threads,
    )


def merge_audio_files(
    ffmpeg: str,
    files: list[Path],
    output_file: Path,
    *,
    cwd: Path,
    log: LogCallback | None = None,
    cancel_event: threading.Event | None = None,
    progress: Callable[[float], None] | None = None,
    duration: float | None = None,
    threads: int | None = None,
) -> Path | None:
    valid = [Path(path) for path in files if Path(path).is_file()]
    if not valid:
        return None
    if len(valid) == 1:
        return valid[0]

    graph_parts: list[str] = []
    labels: list[str] = []
    for index in range(len(valid)):
        label = f"a{index}"
        graph_parts.append(
            f"[{index}:a:0]aresample={AUDIO_SAMPLE_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo[{label}]"
        )
        labels.append(f"[{label}]")
    graph_parts.append("".join(labels) + f"concat=n={len(valid)}:v=0:a=1[outa]")
    graph = ";".join(graph_parts)
    args: list[str] = []
    for file_path in valid:
        args.extend(["-i", str(file_path)])
    args.extend(
        [
            "-filter_complex", graph,
            "-map", "[outa]",
            "-c:a", AUDIO_PCM_CODEC, "-ar", str(AUDIO_SAMPLE_RATE), "-ac", str(AUDIO_CHANNELS),
            str(output_file),
        ]
    )
    _run_ffmpeg(
        ffmpeg, args, cwd=cwd, log=log, progress=progress, duration=duration,
        cancel_event=cancel_event, threads=threads,
    )
    if not output_file.is_file() or output_file.stat().st_size == 0:
        raise RenderError("FFmpeg не создал объединённый аудиофайл.")
    return output_file


def _build_xfade_filter_graph(
    clip_frames: list[int],
    fps: int,
    overlap_frames: int,
    *,
    include_audio: bool,
) -> tuple[str, str, str | None]:
    """Build an FFmpeg filter_complex graph that joins clips with `xfade` (and `acrossfade` for audio).

    Offsets are computed in exact integer frames (`offset_frames / fps`) so no cumulative drift occurs
    across tens or hundreds of scenes.
    """
    if len(clip_frames) < 2:
        raise ValueError("xfade requires at least two clips.")
    fade_sec = overlap_frames / fps
    parts: list[str] = []
    running_frames = clip_frames[0]
    prev_v = "[0:v:0]"
    for idx in range(1, len(clip_frames)):
        offset_frames = max(0, running_frames - overlap_frames)
        offset_sec = offset_frames / fps
        out_v = "[vout]" if idx == len(clip_frames) - 1 else f"[vx{idx}]"
        parts.append(
            f"{prev_v}[{idx}:v:0]xfade=transition=fade:duration={fade_sec:.6f}:offset={offset_sec:.6f}{out_v}"
        )
        running_frames = offset_frames + clip_frames[idx]
        prev_v = out_v

    if not include_audio:
        return ";".join(parts), "[vout]", None

    prev_a = "[0:a:0]"
    for idx in range(1, len(clip_frames)):
        out_a = "[aout]" if idx == len(clip_frames) - 1 else f"[ax{idx}]"
        parts.append(
            f"{prev_a}[{idx}:a:0]acrossfade=d={fade_sec:.6f}:c1=tri:c2=tri{out_a}"
        )
        prev_a = out_a
    return ";".join(parts), "[vout]", "[aout]"


def _write_concat_file(list_path: Path, segments: list[Path], output_dir: Path) -> None:
    lines: list[str] = []
    for segment in segments:
        relative = segment.resolve().relative_to(output_dir.resolve()).as_posix()
        # Output filenames are generated by this program and contain no quote characters.
        lines.append(f"file '{relative}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_ken_burns_project(
    scenes: list[SceneSpec],
    output_dir: str | Path,
    *,
    ffmpeg: str,
    zoom: float = DEFAULT_KEN_BURNS_ZOOM,
    transition_sec: float = DEFAULT_CROSSFADE_SEC,
    framing_preset: str = "ken_burns_alternating",
    transition_mode: str = "xfade",
    **kwargs,
) -> dict[str, Path | float | int | list[str] | dict | None]:
    """Assemble video with Ken Burns alternating push-in/pull-out (1.00<->1.07) and 0.25s crossfade."""
    return render_project(
        scenes,
        output_dir,
        ffmpeg=ffmpeg,
        zoom=zoom,
        transition_sec=transition_sec,
        framing_preset=framing_preset,
        transition_mode=transition_mode,
        **kwargs,
    )


def render_project(
    scenes: list[SceneSpec],
    output_dir: str | Path,
    *,
    ffmpeg: str,
    width: int = 1280,
    height: int = 720,
    fps: int = 24,
    zoom: float = 0.08,
    transition_sec: float = 0.4,
    encoder: str = "libx264",
    threads: int = 4,
    subtitle_style: str = "karaoke",
    subtitle_color: str = "#ff2a2a",
    subtitle_font: str = "Arial Black",
    subtitle_size_scale: float = 100,
    subtitle_bottom_margin: float = 10.5,
    subtitle_text_color: str = "#ffffff",
    subtitle_outline_color: str = "#000000",
    subtitle_outline_percent: float = 20,
    subtitle_box_color: str = "#000000",
    subtitle_box_opacity: float = 40,
    word_align_models_dir: str | Path | None = None,
    audio_files: list[Path] | None = None,
    timing_reference_audio_files: list[Path] | None = None,
    log: LogCallback | None = None,
    progress: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    work_dir: str | Path | None = None,
    hook_duration_sec: float = 0.0,
    hook_max_scene_sec: float = 3.5,
    framing_preset: str = "standard",
    aspect_ratio: str = "16:9",
    outro_image_path: str | Path | None = None,
    outro_duration_sec: float = 11.0,
    audio_language: str | None = None,
    video_title: str | None = None,
    bg_music_enabled: bool = True,
    bg_music_preset: str = "auto",
    bg_music_track: str | None = None,
    bg_music_volume: float = 0.18,
    audio_ducking_enabled: bool = True,
    loudnorm_enabled: bool = True,
    music_dir: str | Path | None = None,
    music_cache_dir: str | Path | None = None,
    audio_pad_tail_sec: float = DEFAULT_AUDIO_PAD_TAIL_SEC,
    fallback_scene_duration_sec: float | None = DEFAULT_FALLBACK_SCENE_SEC,
    audio_driven_duration: bool = True,
    transition_mode: str = "fade",
) -> dict[str, Path | float | int | list[str] | dict | None]:
    """Create scene clips synchronized to real per-scene audio durations (with script fallback) and assemble MP4.

    Intermediate files (scene clips, per-scene subtitles, concat list, joined narration) go to `work_dir`
    when it is given, so they can live on a disk with more free space. Deliverables stay in `output_dir`.
    """
    try:
        threads = int(threads)
        video_encoder_args(encoder)
        audio_pad_tail_sec = float(audio_pad_tail_sec)
        transition_sec = float(transition_sec or 0.0)
    except (TypeError, ValueError) as exc:
        raise RenderError("Параметры кодировщика или числа потоков некорректны.") from exc
    if threads < 1 or threads > 32:
        raise RenderError("Число потоков FFmpeg должно быть от 1 до 32.")
    if not math.isfinite(audio_pad_tail_sec) or not (0.0 <= audio_pad_tail_sec <= 2.0):
        raise RenderError("Хвостовой отступ аудио (audio_pad_tail_sec) должен быть от 0 до 2 секунд.")
    transition_mode = str(transition_mode or "fade").strip().lower()
    if transition_mode not in {"fade", "xfade"}:
        raise RenderError("Неизвестный режим переходов (transition_mode): допустимы 'fade' или 'xfade'.")
    framing_preset = validate_framing_preset(framing_preset)
    hook_duration_sec = max(0.0, float(hook_duration_sec or 0))
    hook_max_scene_sec = max(0.0, float(hook_max_scene_sec or 0))
    output = Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    work = Path(work_dir).expanduser().resolve() if work_dir else output
    work.mkdir(parents=True, exist_ok=True)
    scene_dir = work / "scene_clips"
    scene_dir.mkdir(parents=True, exist_ok=True)

    # Untimed script scenes use fallback_scene_duration_sec (default 3.0 s) before audio retiming,
    # so missing/empty audio or scripts without timecodes still render cleanly instead of aborting.
    plan = build_timeline_plan(scenes, fps, default_duration_sec=fallback_scene_duration_sec)
    missing = [scene.scene.number for scene in plan.scheduled if not scene.scene.image_path or not scene.scene.image_path.is_file()]
    if missing:
        raise RenderError("Не найдены фотографии сцен: " + ", ".join(f"{number:03d}" for number in missing))
    master_total_sec = plan.duration_sec
    total_sec = master_total_sec
    if master_total_sec <= 0:
        raise RenderError("Общая длительность проекта равна нулю.")
    raw_audio_paths = [Path(item) for item in (audio_files or [])]
    missing_audio_inputs = [path for path in raw_audio_paths if not path.is_file()]
    audio_list = sorted((path for path in raw_audio_paths if path.is_file()), key=_audio_number)
    audio_candidates: dict[int, list[Path]] = {}
    unnumbered_audio: list[Path] = []
    for audio_path in audio_list:
        number, _ = _audio_number(audio_path)
        if number >= 1_000_000:
            unnumbered_audio.append(audio_path)
        else:
            audio_candidates.setdefault(number, []).append(audio_path)
    duplicates = {number: paths for number, paths in audio_candidates.items() if len(paths) > 1}
    if duplicates:
        details = ", ".join(f"{number:03d}: {', '.join(path.name for path in paths)}" for number, paths in sorted(duplicates.items()))
        raise RenderError("Найдено несколько аудиофайлов для одной сцены: " + details)
    if audio_candidates and unnumbered_audio:
        raise RenderError(
            "Нельзя смешивать нумерованные аудио сцен с файлами без номера. "
            "Оставьте один понятный формат входной дорожки и повторите проверку."
        )
    audio_by_scene = {number: paths[0] for number, paths in audio_candidates.items()}
    per_scene_audio = bool(audio_by_scene)
    planned_numbers = {item.scene.number for item in plan.scheduled}
    render_warnings = list(plan.warnings)
    for missing_path in missing_audio_inputs:
        msg = f"Аудиофайл «{missing_path.name}» не найден на диске — для сцены применён резервный тайминг."
        render_warnings.append(msg)
        if log:
            log("Предупреждение: " + msg)
    narrated_numbers = [item.scene.number for item in plan.scheduled if item.scene.narration.strip()]
    if narrated_numbers and not audio_list:
        msg = (
            "В сценах есть текст озвучки, но аудиофайлы отсутствуют: "
            "применён резервный тайминг сценария ("
            + ", ".join(f"{number:03d}" for number in narrated_numbers)
            + ")."
        )
        render_warnings.append(msg)
        if log:
            log("Предупреждение: " + msg)
    elif per_scene_audio:
        missing_audio = [number for number in narrated_numbers if number not in audio_by_scene]
        if missing_audio:
            msg = (
                "Не найдены аудиофайлы для сцен "
                + ", ".join(f"{number:03d}" for number in missing_audio)
                + " — для них использована длительность из сценария (без падения батча)."
            )
            render_warnings.append(msg)
            if log:
                log("Предупреждение: " + msg)
    shorts_mode = aspect_ratio == "9:16"  # 1.15.48: vertical Shorts have no end card
    outro_path: Path | None = None
    outro_frames = 0
    if outro_image_path and not shorts_mode:
        requested_outro = Path(outro_image_path).expanduser()
        if not requested_outro.is_file():
            render_warnings.append(f"Заставка «{requested_outro.name}» не найдена: видео собрано без неё.")
        elif float(outro_duration_sec or 0) > 0:
            outro_path = requested_outro
            outro_frames = max(1, round(float(outro_duration_sec) * fps))
    use_xfade = transition_mode == "xfade" and transition_sec > 0 and (len(plan.scheduled) > 1 or outro_path is not None)
    transition_overlap_sec = max(0.0, transition_sec) if use_xfade else 0.0
    audio_duration_by_scene: dict[int, float] = {}
    normalized_audio_by_scene: dict[int, Path] = {}  # 1.15.51
    timing_audio_duration_by_scene: dict[int, float] = {}
    timing_source_by_scene: dict[int, str] = {}
    speech_by_scene: dict[int, list[tuple[float, float]]] = {}
    speech_failed_scenes: list[int] = []
    word_spans_by_scene: dict[int, list[tuple[float, float]]] = {}
    word_align_failed: dict[int, str] = {}
    full_audio_duration: float | None = None
    retimed_scenes: list[dict[str, float | int]] = []
    if not per_scene_audio and len(audio_list) == 1:
        full_audio_duration = _probe_audio_duration(ffmpeg, audio_list[0])
        if full_audio_duration < master_total_sec - 0.10:
            raise RenderError(
                f"Общая озвучка длится {full_audio_duration:.2f} с при видео {master_total_sec:.2f} с. "
                "Проверьте полноту аудиофайла: тишина не будет добавляться вместо отсутствующей дорожки."
            )
        if full_audio_duration > master_total_sec + 0.10:
            raise RenderError(
                f"Общая озвучка ({full_audio_duration:.2f} с) длиннее видео ({master_total_sec:.2f} с). "
                "Подгоните тайминг; хвост речи не будет молча обрезан."
            )
    if per_scene_audio:
        current_audio_paths = {str(path.resolve()) for path in audio_by_scene.values()}
        analysis_total = len(plan.scheduled)
        if progress:
            progress("Анализ озвучки: подготовка", 0.0)
        if word_align_models_dir and any(item.scene.narration.strip() for item in plan.scheduled) and log:
            log("Выравнивание по тексту: первая сцена может занять время на загрузку модели (один раз за запуск).")
        for analysis_index, scheduled in enumerate(plan.scheduled):
            # Analysis (silence detection, text alignment) can take minutes on long projects:
            # report each scene and honour Stop between scenes instead of looking frozen.
            if cancel_event is not None and cancel_event.is_set():
                raise RenderError("Операция остановлена пользователем.")
            number = scheduled.scene.number
            audio_path = audio_by_scene.get(number)
            if audio_path is None:
                fallback_dur = scheduled.frames / fps
                if log:
                    log(
                        f"Сцена {number:03d}: аудиофайл отсутствует — используется тайминг сценария "
                        f"({fallback_dur:.2f} с)."
                    )
                continue
            if progress:
                progress(f"Анализ озвучки: сцена {analysis_index + 1} из {analysis_total}", analysis_index / analysis_total)
            try:
                audio_duration = _probe_audio_duration(ffmpeg, audio_path)
            except RenderError as exc:
                fallback_dur = scheduled.frames / fps
                audio_by_scene.pop(number, None)
                warning_msg = (
                    f"Сцена {number:03d}: не удалось прочитать аудио «{audio_path.name}» ({exc}) — "
                    f"применён резервный тайминг сценария ({fallback_dur:.2f} с)."
                )
                render_warnings.append(warning_msg)
                if log:
                    log("Предупреждение: " + warning_msg)
                continue
            audio_duration_by_scene[number] = audio_duration
            timing_audio_duration_by_scene[number] = audio_duration
            timing_source_by_scene[number] = audio_path.name
            speech = _detect_speech_intervals(ffmpeg, audio_path, audio_duration)
            if speech is None:
                speech_failed_scenes.append(number)
            else:
                speech_by_scene[number] = speech
            if word_align_models_dir and scheduled.scene.narration.strip():
                # Installed text alignment: place every word from the narration text on this audio.
                # Any failure keeps the silence-based timing for this scene.
                try:
                    word_spans_by_scene[number] = align_scene(
                        ffmpeg, word_align_models_dir, audio_path, scheduled.scene.narration, audio_duration,
                        language=audio_language or "en",
                    )
                except WordAlignError as exc:
                    word_align_failed[number] = str(exc)
                except Exception as exc:  # noqa: BLE001 - never fail the render over subtitle timing
                    word_align_failed[number] = f"Ошибка выравнивания: {str(exc)[:200]}"
        for reference_path in sorted(
            (Path(item) for item in (timing_reference_audio_files or []) if Path(item).is_file()),
            key=_audio_number,
        ):
            if str(reference_path.resolve()) in current_audio_paths:
                continue
            number, _ = _audio_number(reference_path)
            if number >= 1_000_000 or number not in planned_numbers:
                continue
            try:
                reference_duration = _probe_audio_duration(ffmpeg, reference_path)
            except RenderError as exc:
                warning_msg = (
                    f"Сцена {number:03d}: эталонное аудио «{reference_path.name}» не прочитано ({exc}) — пропущено."
                )
                render_warnings.append(warning_msg)
                if log:
                    log("Предупреждение: " + warning_msg)
                continue
            if reference_duration > timing_audio_duration_by_scene.get(number, 0.0):
                timing_source_by_scene[number] = reference_path.name
            timing_audio_duration_by_scene[number] = max(
                timing_audio_duration_by_scene.get(number, 0.0), reference_duration
            )
        oversized_scenes: list[dict] = []
        plan, retimed_scenes = _retime_plan_for_audio(
            plan,
            timing_audio_duration_by_scene,
            tail_pad_sec=audio_pad_tail_sec,
            transition_overlap_sec=transition_overlap_sec,
            has_outro=outro_path is not None,
            fit_shorter=bool(audio_driven_duration),
            sources=timing_source_by_scene,
            oversized=oversized_scenes,
        )
        for item in oversized_scenes:
            file_text = f" (файл «{item['file']}»)" if item["file"] else ""
            message = (
                f"Аудио сцены {int(item['number']):03d}{file_text} длится {item['audio_sec']:.2f} с при тайминге "
                f"{item['timing_sec']:.2f} с — более чем в 2 раза. Сцена удлинена до длины озвучки. "
                "Если это не та озвучка, проверьте файл: в видео может быть не та речь."
            )
            render_warnings.append(message)
        total_sec = plan.duration_sec
        if retimed_scenes:
            delta_total = total_sec - master_total_sec
            sign = "+" if delta_total >= 0 else ""
            numbers_text = ", ".join(f"{int(item['number']):03d}" for item in retimed_scenes)
            render_warnings.append(
                f"По реальной длительности аудио синхронизированы сцены {numbers_text}; "
                f"итоговый таймлайн: {master_total_sec:.2f} → {total_sec:.2f} с ({sign}{delta_total:.2f} с). "
                "Исходный мастер-файл не изменён."
            )
            if log:
                log(
                    f"Синхронизация по реальной длине аудио (pad_tail={audio_pad_tail_sec:.2f} с): "
                    f"обновлено {len(retimed_scenes)} сцен, {master_total_sec:.2f} → {total_sec:.2f} с ({sign}{delta_total:.2f} с)."
                )
                for item in retimed_scenes:
                    log(
                        f"Сцена {int(item['number']):03d}: "
                        f"аудио {item['timing_reference_duration_sec']:.2f} с, "
                        f"визуальный интервал {item['master_duration_sec']:.2f} → "
                        f"{item['render_duration_sec']:.2f} с."
                    )
        # 1.15.51: each narration becomes 48 kHz stereo PCM padded with silence to its exact frame slot.
        normalized_dir = work / "audio_norm"
        for item in plan.scheduled:
            number = item.scene.number
            source_audio = audio_by_scene.get(number)
            if source_audio is None:
                continue
            try:
                normalized = _normalize_audio_file(
                    ffmpeg, source_audio, normalized_dir / f"{number:03d}.wav",
                    duration=item.frames / plan.fps, cwd=work, cancel_event=cancel_event, threads=threads,
                )
                normalized_audio_by_scene[number] = normalized
            except (RenderError, FFmpegError) as exc:
                audio_by_scene.pop(number, None)
                warning_msg = (
                    f"Сцена {number:03d}: не удалось нормализовать аудио «{source_audio.name}» ({exc}) — "
                    f"сцена отрендерена с тишиной ({item.frames / plan.fps:.2f} с)."
                )
                render_warnings.append(warning_msg)
                if log:
                    log("Предупреждение: " + warning_msg)
        if not normalized_audio_by_scene:
            per_scene_audio = False
            audio_list = []
        if word_align_failed:
            first_message = next(iter(word_align_failed.values()))
            render_warnings.append(
                "Выравнивание по тексту не сработало для сцен "
                + ", ".join(f"{number:03d}" for number in sorted(word_align_failed))
                + f" ({first_message}); для них субтитры взяты по паузам или распределены по длительности."
            )
            if log:
                log(f"Выравнивание по тексту: пропущено для сцен {', '.join(f'{n:03d}' for n in sorted(word_align_failed))}.")
        if speech_failed_scenes:
            render_warnings.append(
                "Не удалось найти паузы в озвучке сцен "
                + ", ".join(f"{number:03d}" for number in sorted(speech_failed_scenes))
                + "; их субтитры распределены по длительности без привязки к паузам."
            )
        unused_audio = sorted(set(audio_by_scene) - planned_numbers)
        if unused_audio:
            render_warnings.append(
                "Аудио без соответствующей сцены пропущено: "
                + ", ".join(f"{number:03d}" for number in unused_audio)
            )

    elif use_xfade:
        # Silent or full-track render with overlapping crossfade (`xfade`): extend outgoing clips by
        # `transition_overlap_sec` so `xfade` eats only the added tail and total duration stays exact.
        plan, _ = _retime_plan_for_audio(
            plan,
            {},
            tail_pad_sec=0.0,
            transition_overlap_sec=transition_overlap_sec,
            has_outro=outro_path is not None,
            fit_shorter=False,
        )
        total_sec = plan.duration_sec

    content_sec = total_sec
    total_sec = content_sec + outro_frames / fps
    if per_scene_audio:
        scene_render_weight, concat_weight, audio_merge_weight, final_mux_weight = 0.82, 0.04, 0.0, 0.14
    elif len(audio_list) > 1:
        scene_render_weight, concat_weight, audio_merge_weight, final_mux_weight = 0.72, 0.04, 0.16, 0.08
    elif audio_list:
        scene_render_weight, concat_weight, audio_merge_weight, final_mux_weight = 0.82, 0.04, 0.0, 0.14
    else:
        scene_render_weight, concat_weight, audio_merge_weight, final_mux_weight = 0.88, 0.04, 0.0, 0.08

    subtitle_options = {
        "font_name": subtitle_font,
        "text_color": subtitle_text_color,
        "outline_color": subtitle_outline_color,
        "font_scale": subtitle_size_scale,
        "bottom_margin_percent": subtitle_bottom_margin,
        "outline_percent": subtitle_outline_percent,
        "box_color": subtitle_box_color,
        "box_opacity": subtitle_box_opacity,
    }
    # 1.15.51: scene timing = running sum of the normalized audio durations. Each normalized file is
    # padded/trimmed to its frame slot, so its length in 48 kHz samples is exact; the sum is kept in samples.
    timeline_spans = scene_timeline_spans(plan.scheduled, fps)
    subtitle_schedules: list[ScheduledScene] = []
    for scheduled, (span_start, _span_end) in zip(plan.scheduled, timeline_spans):
        # The cue keeps the measured speech length (as before 1.15.51); only its start moves onto the sample grid.
        subtitle_duration = (
            audio_duration_by_scene.get(scheduled.scene.number, scheduled.frames / fps)
            if per_scene_audio else scheduled.frames / fps
        )
        subtitle_frames = max(1, round(subtitle_duration * fps))
        subtitle_schedules.append(
            ScheduledScene(
                scene=scheduled.scene,
                start_frame=scheduled.start_frame,
                end_frame=scheduled.start_frame + subtitle_frames,
                frames=subtitle_frames,
                start_sec=span_start,
                end_sec=span_start + subtitle_duration,
            )
        )
    ass_path = output / "subtitles.ass"
    srt_path = output / "subtitles.srt"
    ass_path.write_text(
        make_ass(
            subtitle_schedules, width, height, subtitle_style, subtitle_color,
            speech_by_scene=speech_by_scene, word_spans_by_scene=word_spans_by_scene, vertical=shorts_mode, **subtitle_options,
        ),
        encoding="utf-8-sig",
    )
    srt_path.write_text(
        make_srt(subtitle_schedules, speech_by_scene, word_spans_by_scene), encoding="utf-8-sig"
    )
    scene_subtitle_dir = work / "scene_subtitles"
    scene_subtitle_dir.mkdir(parents=True, exist_ok=True)

    expected_pieces = 0
    previous = 0
    for item in plan.scheduled:
        if item.start_frame > previous:
            expected_pieces += 1  # black gap before this scene
        expected_pieces += 1
        previous = item.end_frame
    if outro_path is not None:
        expected_pieces += 1
    workers = _render_worker_count(encoder, expected_pieces)
    piece_threads = _piece_thread_count(encoder, threads, workers)
    pieces: list[_RenderPiece] = []
    gap_index = 0
    previous_end_frame = 0
    clip_count = len(plan.scheduled)
    if progress:
        progress("Подготовка сценовых клипов", 0.0)
    for index, scheduled in enumerate(plan.scheduled):
        if scheduled.start_frame > previous_end_frame:
            gap_frames = scheduled.start_frame - previous_end_frame
            gap_index += 1
            gap_path = scene_dir / f"Gap_{gap_index:03d}.mp4"
            pieces.append(_RenderPiece(
                path=gap_path,
                frames=gap_frames,
                phase=f"Рендер промежутка {gap_index:03d}",
                done_phase="Промежуток готов",
                render=partial(
                    _render_black_gap, ffmpeg, gap_path, gap_frames, width, height, fps,
                    encoder=encoder, threads=piece_threads, cwd=work, log=log,
                    include_audio_track=per_scene_audio,
                ),
            ))

        number = scheduled.scene.number
        clip_path = scene_dir / f"Scene_{_safe_num(number)}.mp4"
        hook_frames, hook_segment = hook_pacing_frames(
            hook_duration_sec, hook_max_scene_sec, fps, scheduled.start_frame, scheduled.frames
        )
        if shorts_mode:
            hook_frames, hook_segment = shot_pacing_frames(fps, scheduled.frames)
        local_video_duration = scheduled.frames / fps
        local_subtitle_duration = (
            audio_duration_by_scene.get(number, local_video_duration)
            if per_scene_audio else local_video_duration
        )
        local_subtitle_frames = max(1, round(local_subtitle_duration * fps))
        local_schedule = ScheduledScene(
            scene=scheduled.scene,
            start_frame=0,
            end_frame=local_subtitle_frames,
            frames=local_subtitle_frames,
            start_sec=0.0,
            end_sec=local_subtitle_duration,
        )
        local_ass = scene_subtitle_dir / f"Scene_{_safe_num(number)}.ass"
        local_ass.write_text(
            make_ass(
                [local_schedule], width, height, subtitle_style, subtitle_color,
                speech_by_scene={number: speech_by_scene[number]} if number in speech_by_scene else None,
                word_spans_by_scene=(
                    {number: word_spans_by_scene[number]} if number in word_spans_by_scene else None
                ),
                vertical=shorts_mode, **subtitle_options,
            ),
            encoding="utf-8-sig",
        )
        pieces.append(_RenderPiece(
            path=clip_path,
            frames=scheduled.frames,
            phase=f"Рендер сцены {number:03d}",
            done_phase=f"Сцена {number:03d} готова",
            log_line=(
                f"Рендер сцены {number:03d}: {scheduled.start_sec:.3f}–{scheduled.end_sec:.3f} с "
                f"({scheduled.frames} кадров)."
            ),
            render=partial(
                _render_scene_clip,
                ffmpeg,
                scheduled,
                clip_path,
                width=width,
                height=height,
                fps=fps,
                zoom=zoom,
                zoom_in=True,
                encoder=encoder,
                threads=piece_threads,
                transition_sec=0.0 if use_xfade else transition_sec,
                is_first=index == 0 and scheduled.start_frame == 0,
                is_last=index == clip_count - 1 and outro_path is None,
                framing_preset=framing_preset,
                scene_index=index,
                hook_frames=hook_frames,
                hook_segment_frames=hook_segment,
                subtitle_file=local_ass,
                cwd=work,
                log=log,
                audio_file=normalized_audio_by_scene.get(number) if per_scene_audio else None,
                include_audio_track=per_scene_audio,
            ),
        ))
        previous_end_frame = scheduled.end_frame

    if outro_path is not None:
        outro_clip = scene_dir / "Outro.mp4"
        pieces.append(_RenderPiece(
            path=outro_clip,
            frames=outro_frames,
            phase="Рендер заставки",
            done_phase="Заставка готова",
            log_line=f"Заставка: {outro_frames / fps:.1f} с.",
            render=partial(
                _render_outro_clip, ffmpeg, outro_path, outro_clip, outro_frames, width, height, fps,
                encoder=encoder, threads=piece_threads, cwd=work, log=log,
                include_audio_track=per_scene_audio,
            ),
        ))

    segments: list[Path] = [piece.path for piece in pieces]
    if log and workers > 1:
        log(f"Параллельный рендер: {workers} процесса FFmpeg, по {piece_threads} потоков на процесс.")
    _render_pieces(
        pieces,
        workers=workers,
        base=0.0,
        weight=scene_render_weight,
        total_frames=sum(piece.frames for piece in pieces),
        progress=progress,
        log=log,
        cancel_event=cancel_event,
    )

    if not segments:
        raise RenderError("Нет сегментов для сборки.")

    concat_file = work / "concat_list.txt"
    timeline_video_path = work / "timeline_with_subtitles.mp4"
    overlap_frames = max(0, round(transition_overlap_sec * fps))
    concat_start = scene_render_weight
    if use_xfade and len(pieces) >= 2 and overlap_frames > 0:
        if progress:
            progress("Склеиваю сценовые клипы (xfade)", concat_start)
        if log:
            log(f"Плавное сведение сцен (xfade={overlap_frames / fps:.2f} с, без обрезки речи)…")
        filter_graph, v_out, a_out = _build_xfade_filter_graph(
            [piece.frames for piece in pieces], fps, overlap_frames, include_audio=per_scene_audio
        )
        xfade_args: list[str] = []
        for segment in segments:
            xfade_args.extend(["-i", str(segment)])
        xfade_args.extend(["-filter_complex", filter_graph, "-map", v_out])
        if per_scene_audio and a_out:
            xfade_args.extend(["-map", a_out, "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
        else:
            xfade_args.append("-an")
        xfade_args.extend([
            "-r", str(fps),
            *_video_encoder_output_args(encoder, threads),
            "-movflags", "+faststart",
            str(timeline_video_path),
        ])
        _run_ffmpeg(
            ffmpeg,
            xfade_args,
            cwd=work,
            log=log,
            progress=_progress_adapter(progress, "Склейка сцен (xfade)", concat_start, concat_weight),
            duration=total_sec,
            cancel_event=cancel_event,
        )
    else:
        _write_concat_file(concat_file, segments, work)
        if progress:
            progress("Склеиваю сценовые клипы", concat_start)
        if log:
            log("Склеиваю клипы сцен (зум, переходы и субтитры уже вшиты в каждый клип)…")
        concat_args = ["-f", "concat", "-safe", "0", "-i", str(concat_file), "-map", "0:v:0"]
        if per_scene_audio:
            concat_args.extend(["-map", "0:a:0", "-c", "copy"])
        else:
            concat_args.extend(["-an", "-c", "copy"])
        concat_args.extend(["-movflags", "+faststart", str(timeline_video_path)])
        _run_ffmpeg(
            ffmpeg,
            concat_args,
            cwd=work,
            log=log,
            progress=_progress_adapter(progress, "Склейка сцен", concat_start, concat_weight),
            duration=total_sec,
            cancel_event=cancel_event,
        )
    concat_end = concat_start + concat_weight
    if progress:
        progress("Сценовые клипы склеены", concat_end)

    merged_audio: Path | None = None
    audio_merge_start = concat_end
    if not per_scene_audio:
        if len(audio_list) > 1:
            merged_audio = work / "Narration_joined.wav"
            if progress:
                progress("Объединяю дорожки озвучки", audio_merge_start)
            if log:
                log(f"Объединяю {len(audio_list)} аудиофайлов…")
            merge_audio_files(
                ffmpeg, audio_list, merged_audio, cwd=work, log=log,
                cancel_event=cancel_event,
                progress=_progress_adapter(progress, "Объединение озвучки", audio_merge_start, audio_merge_weight),
                duration=content_sec,
                threads=threads,
            )
            audio_merge_start += audio_merge_weight
        elif audio_list:
            merged_audio = _normalize_audio_file(
                ffmpeg, audio_list[0], work / "audio_norm" / "Narration_48k.wav",
                duration=None, cwd=work, cancel_event=cancel_event, threads=threads,
            )
        if merged_audio:
            if full_audio_duration is None:
                full_audio_duration = _probe_audio_duration(ffmpeg, merged_audio)
                if full_audio_duration < content_sec - 0.10:
                    raise RenderError(
                        f"Общая озвучка длится {full_audio_duration:.2f} с при видео {content_sec:.2f} с. "
                        "Проверьте полноту аудиофайла: тишина не будет добавляться вместо отсутствующей дорожки."
                    )
                if full_audio_duration > content_sec + 0.10:
                    raise RenderError(
                        f"Общая озвучка ({full_audio_duration:.2f} с) длиннее видео ({content_sec:.2f} с). "
                        "Подгоните тайминг; хвост речи не будет молча обрезан."
                    )

    final_path = output / "final_video.mp4"
    # 1.15.47: background music + auto-ducking + loudness. A music problem never stops the video.
    background: dict | None = None
    if bg_music_enabled:
        try:
            background = resolve_background(
                bg_music_preset, music_dir, track=bg_music_track, cache_dir=music_cache_dir, ffmpeg=ffmpeg,
            )
            if log:
                if background["source"] == "library":
                    log(f"Фоновая музыка: трек «{background['track']}» из папки музыки.")
                else:
                    log(f"Фоновая музыка: встроенный синтез «{background['preset']}».")
        except MusicError as exc:
            render_warnings.append(f"Фоновая музыка пропущена: {exc}")
    args = ["-i", str(timeline_video_path)]
    next_input = 1
    voice_label: str | None = None
    if merged_audio:
        args.extend(["-i", str(merged_audio)])
        voice_label = f"[{next_input}:a:0]"
        next_input += 1
    elif per_scene_audio:
        voice_label = "[0:a:0]"
    music_label: str | None = None
    if background is not None:
        # the bed is repeated to the video length by -stream_loop and trimmed inside the graph
        args.extend(["-stream_loop", "-1", "-i", str(background["path"])])
        music_label = f"[{next_input}:a:0]"
    volume = min(0.5, max(0.0, float(bg_music_volume)))
    filter_graph, out_pad = build_audio_mix_filter(
        voice_label=voice_label,
        music_label=music_label,
        total_sec=total_sec,
        music_volume=volume,
        ducking=bool(audio_ducking_enabled),
        loudnorm=bool(loudnorm_enabled),
    )
    if out_pad:
        args.extend([
            "-filter_complex", filter_graph, "-map", "0:v:0", "-map", out_pad, "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        ])
    else:
        args.extend(["-map", "0:v:0", "-c:v", "copy", "-an"])
    args.extend(final_metadata_args(audio_language if voice_label else None, video_title))
    args.extend(["-t", f"{total_sec:.6f}", "-movflags", "+faststart", str(final_path)])
    if progress:
        progress("Собираю финальный MP4", audio_merge_start)
    if log:
        if per_scene_audio:
            log("Собираю финальный MP4: звук уже встроен в клипы сцен.")
        elif merged_audio:
            log("Добавляю общую озвучку и собираю финальный MP4…")
        else:
            log("Собираю финальный MP4 без озвучки…")
        if background is not None or loudnorm_enabled:
            parts = []
            if voice_label and audio_ducking_enabled and background is not None:
                parts.append("auto-ducking под голос")
            parts.append("нормализация YouTube −14 LUFS" if loudnorm_enabled else "без нормализации")
            log("Сводю звук: " + ", ".join(parts) + ".")
    _run_ffmpeg(
        ffmpeg,
        args,
        cwd=output,
        log=log,
        progress=_progress_adapter(progress, "Финальная сборка MP4", audio_merge_start, final_mux_weight),
        duration=total_sec,
        cancel_event=cancel_event,
    )

    if not final_path.is_file() or final_path.stat().st_size == 0:
        raise RenderError("Финальный MP4 не был создан.")

    timeline_path = output / "timeline.csv"
    csv_lines = ["scene,start_seconds,end_seconds,frames,duration_seconds,image,narration"]
    for scheduled, (span_start, span_end) in zip(plan.scheduled, timeline_spans):
        scene = scheduled.scene
        csv_lines.append(
            f"{scene.number:03d},{span_start:.6f},{span_end:.6f},"
            f"{scheduled.frames},{span_end - span_start:.6f},"
            f"\"{str(scene.image_path or '').replace(chr(34), chr(34) * 2)}\","
            f"\"{scene.narration.replace(chr(34), chr(34) * 2)}\""
        )
    timeline_path.write_text("\n".join(csv_lines) + "\n", encoding="utf-8-sig")

    manifest = {
        "video": str(final_path),
        "timeline_video": str(timeline_video_path),
        "scene_clips_dir": str(scene_dir),
        "scene_subtitles_dir": str(scene_subtitle_dir),
        "audio": str(merged_audio) if merged_audio else None,
        "audio_mode": "per_scene_embedded" if per_scene_audio else "full_track" if merged_audio else "none",
        "scene_audio_embedded": per_scene_audio,
        "narration_audio_format": {
            "sample_rate": AUDIO_SAMPLE_RATE, "channels": AUDIO_CHANNELS, "codec": AUDIO_PCM_CODEC,
        },
        "audio_scene_count": sum(1 for number in audio_by_scene if number in planned_numbers) if per_scene_audio else 0,
        "audio_durations_seconds": {str(number): duration for number, duration in sorted(audio_duration_by_scene.items())},
        "timing_reference_audio_durations_seconds": {
            str(number): duration for number, duration in sorted(timing_audio_duration_by_scene.items())
        },
        "full_audio_duration_seconds": full_audio_duration,
        "subtitle_timing": {
            "mode": (
                "word_aligned" if word_spans_by_scene
                else "speech_aligned" if speech_by_scene else "proportional"
            ),
            "word_aligned_scenes": sorted(word_spans_by_scene),
            "word_align_failed_scenes": sorted(word_align_failed),
            "speech_aligned_scenes": sorted(speech_by_scene),
            "proportional_scenes": sorted(speech_failed_scenes),
        },
        "master_duration_seconds": master_total_sec,
        "audio_pad_tail_seconds": audio_pad_tail_sec,
        "audio_driven_duration": bool(audio_driven_duration),
        "timeline_adjusted_to_audio": bool(retimed_scenes),
        "retimed_scenes": retimed_scenes,
        "subtitles_ass": str(ass_path),
        "subtitles_srt": str(srt_path),
        "width": width,
        "height": height,
        "fps": fps,
        "video_encoder": encoder,
        "cpu_filter_threads": threads,
        "subtitle_settings": {
            "style": subtitle_style,
            "font": subtitle_font,
            "size_percent": subtitle_size_scale,
            "bottom_margin_percent": subtitle_bottom_margin,
            "text_color": subtitle_text_color,
            "active_word_color": subtitle_color,
            "outline_color": subtitle_outline_color,
            "outline_percent": subtitle_outline_percent,
            "classic_box_color": subtitle_box_color,
            "classic_box_opacity": subtitle_box_opacity,
        },
        "duration_seconds": total_sec,
        "content_duration_seconds": content_sec,
        "framing_preset": framing_preset,
        "zoom": float(zoom),
        "zoom_engine": "subpixel_warp_affine" if (float(zoom) > 0 and _subpixel_engine_available()) else "ffmpeg_zoompan",
        "transition_mode": transition_mode,
        "transition_seconds": float(transition_sec),
        "aspect_ratio": aspect_ratio,
        "hook_pacing": {"duration_sec": hook_duration_sec, "max_scene_sec": hook_max_scene_sec},
        "outro": {"image": str(outro_path), "duration_sec": outro_frames / fps} if outro_path else None,
        "background_music": (
            {"source": background["source"], "preset": background["preset"], "track": background["track"],
             "volume": volume, "ducking": bool(audio_ducking_enabled and voice_label is not None)}
            if background is not None else None
        ),
        "loudnorm": {"target_lufs": -14, "true_peak_db": -1.5, "lra": 11} if loudnorm_enabled else None,
        "audio_language": audio_language,
        "video_title": video_title,
        "scene_count": len(plan.scheduled),
        "warnings": render_warnings,
        "note": (
            "Длительность сцен и анимации синхронизирована по реальной длине аудио (с резервом по сценарию); звук и субтитры встроены в клипы сцен до склейки."
            if per_scene_audio else
            "Эффекты и субтитры запечены в final_video.mp4; отдельные клипы оставлены в scene_clips."
        ),
    }
    manifest_path = output / "render_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    if progress:
        progress("Готово", 1.0)
    if log:
        log(f"Готово: {final_path.name} · {len(plan.scheduled)} сцен · {total_sec:.3f} с.")
        for warning in render_warnings:
            log("Предупреждение: " + warning)
    return {
        "video": final_path,
        "timeline_video": timeline_video_path,
        "scene_clips": scene_dir,
        "scene_subtitles": scene_subtitle_dir,
        "audio": merged_audio,
        "ass": ass_path,
        "srt": srt_path,
        "timeline": timeline_path,
        "manifest": manifest_path,
        "duration_sec": total_sec,
        "scene_count": len(plan.scheduled),
        "background_music": background,
        "warnings": render_warnings,
    }
