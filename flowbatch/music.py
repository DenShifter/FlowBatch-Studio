"""Background music for the video (1.15.47).

Two sources, both offline and free of copyright:
- a procedural ambient synth (pure Python, no numpy): three presets for documentary storytelling;
- the user's own tracks (.mp3 / .wav / .ogg) from the music folder in the data directory.

A library track is turned into a seamless loop here (3 s crossfade on the seam); FFmpeg then repeats
that loop to the length of the video and applies the fades, ducking and loudness in the final mix.
"""
from __future__ import annotations

import array
import hashlib
import math
import random
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

SAMPLE_RATE = 44100
SYNTH_VERSION = 1          # bump when the synth changes, so cached loops are regenerated
SYNTH_LOOP_SEC = 30        # the synth loop FFmpeg repeats to the video length
PREVIEW_SEC = 10
CROSSFADE_SEC = 3.0        # soft join of a library track's loop seam
LIBRARY_SUFFIXES = (".mp3", ".wav", ".ogg")
SYNTH_PRESETS = ("epic_drone", "mystery_tension", "calm_chronicle")
BG_MUSIC_PRESETS = ("auto", "epic_drone", "mystery_tension", "calm_chronicle", "library_only")
DEFAULT_CACHE_DIR = Path(tempfile.gettempdir()) / "flowbatch_music_cache"


class MusicError(RuntimeError):
    pass


# Each voice: (frequency Hz, amplitude, LFO Hz, LFO depth 0..1, phase). Frequencies and LFO rates are
# snapped to whole cycles per loop, so the synth loop closes without a click.
_PRESETS = {
    "epic_drone": {  # deep cinematic pad with a slow pulse: battles, big events
        "voices": [(55.0, 0.55, 0.125, 0.35, 0.0), (82.5, 0.30, 0.0625, 0.25, 1.3), (110.0, 0.18, 0.1, 0.30, 2.1)],
        "harmonics": 4, "lowpass_hz": 900.0, "haas_ms": 13.0, "taps": ((0.37, 0.30), (0.61, 0.18), (0.93, 0.10)),
    },
    "mystery_tension": {  # minor, with a dissonant minor second: plots and intrigue
        "voices": [(73.42, 0.50, 0.07, 0.30, 0.0), (87.31, 0.30, 0.11, 0.25, 0.7), (110.0, 0.22, 0.05, 0.35, 2.4),
                   (77.78, 0.12, 0.20, 0.50, 1.1)],
        "harmonics": 3, "lowpass_hz": 800.0, "haas_ms": 9.0, "taps": ((0.29, 0.26), (0.53, 0.16), (0.83, 0.09)),
    },
    "calm_chronicle": {  # soft major pad for narration and everyday scenes
        "voices": [(65.41, 0.45, 0.04, 0.20, 0.0), (130.81, 0.25, 0.05, 0.25, 0.9), (164.81, 0.20, 0.06, 0.20, 1.7),
                   (196.0, 0.16, 0.05, 0.22, 2.6)],
        "harmonics": 3, "lowpass_hz": 1200.0, "haas_ms": 17.0, "taps": ((0.45, 0.34), (0.79, 0.22), (1.21, 0.14)),
    },
}


def _write_wav(path: Path, interleaved: array.array, sample_rate: int = SAMPLE_RATE) -> Path:
    """16-bit PCM stereo WAV from interleaved int16 samples."""
    samples = interleaved
    if sys.byteorder == "big":
        samples = array.array("h", interleaved)
        samples.byteswap()
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        out.writeframes(samples.tobytes())
    return path


def _rotate(values: list[float], shift: int) -> list[float]:
    """Circular delay by `shift` samples: a seamless loop stays seamless."""
    shift %= len(values)
    return values[-shift:] + values[:-shift] if shift else list(values)


def synthesize_frames(preset: str, seconds: float, sample_rate: int = SAMPLE_RATE) -> array.array:
    """Interleaved stereo int16 samples of exactly round(seconds * sample_rate) frames.

    The result is a closed loop: all oscillators, LFOs, filter and reverb are circular.
    """
    if preset not in _PRESETS:
        raise MusicError(f"Неизвестный пресет музыки: {preset}.")
    spec = _PRESETS[preset]
    frames = max(1, round(seconds * sample_rate))
    two_pi_over_n = 2.0 * math.pi / frames
    mono = [0.0] * frames
    for freq, amp, lfo_hz, depth, phase in spec["voices"]:
        cycles = max(1, round(freq * seconds))
        lfo_cycles = max(1, round(lfo_hz * seconds))
        lfo = [1.0 - depth + depth * (0.5 + 0.5 * math.sin(two_pi_over_n * lfo_cycles * i + phase))
               for i in range(frames)]
        for harmonic in range(1, spec["harmonics"] + 1):
            cyc = cycles * harmonic
            if cyc / seconds > 1500.0:
                break
            weight = amp / harmonic ** 1.5  # falling partials = warm, no harsh highs
            mono = [m + weight * math.sin(two_pi_over_n * cyc * i) * g for i, (m, g) in enumerate(zip(mono, lfo))]

    # one-pole low-pass, run twice on the circular loop: the first pass only settles the state
    alpha = 1.0 - math.exp(-2.0 * math.pi * spec["lowpass_hz"] / sample_rate)
    state = 0.0
    for _ in range(2):
        filtered = []
        for x in mono:
            state += alpha * (x - state)
            filtered.append(state)
        state = filtered[-1]
    mono = filtered

    # circular reverb taps (wrap around the loop)
    wet = [0.0] * frames
    for delay_sec, gain in spec["taps"]:
        shift = round(delay_sec * sample_rate)
        if shift:
            wet = [w + gain * d for w, d in zip(wet, _rotate(mono, shift))]
    reverbed = [m + w for m, w in zip(mono, wet)]

    peak = max(max(reverbed), -min(reverbed)) or 1.0
    scale = 0.70 * 32767.0 / peak
    left = [int(round(v * scale)) for v in reverbed]
    right = [int(round(v * scale)) for v in _rotate(reverbed, round(spec["haas_ms"] * sample_rate / 1000.0))]
    out = [0] * (2 * frames)
    out[0::2] = left
    out[1::2] = right
    return array.array("h", out)


def synthesize_ambient_wav(preset: str, seconds: float, path: str | Path) -> Path:
    frames = synthesize_frames(preset, seconds)
    return _write_wav(Path(path), frames)


def list_library_tracks(folder: str | Path | None) -> list[Path]:
    if not folder:
        return []
    root = Path(folder)
    if not root.is_dir():
        return []
    return sorted(
        (p for p in root.iterdir() if p.is_file() and p.suffix.lower() in LIBRARY_SUFFIXES),
        key=lambda p: p.name.casefold(),
    )


def library_track(folder: str | Path | None, name: str) -> Path:
    """A track by its file name only: no paths, so a request can never leave the music folder."""
    text = str(name or "").strip()
    if not text or "/" in text or "\\" in text or text in {".", ".."}:
        raise MusicError("Некорректное имя трека.")
    for track in list_library_tracks(folder):
        if track.name == text:
            return track
    raise MusicError(f"Трек «{text}» не найден в папке музыки.")


def _is_plain_wav(path: Path) -> bool:
    try:
        with wave.open(str(path), "rb") as src:
            return src.getframerate() == SAMPLE_RATE and src.getnchannels() == 2 and src.getsampwidth() == 2
    except (wave.Error, OSError):
        return False


def _decode_to_frames(ffmpeg: str | None, source: Path, work: Path, seconds: float | None = None) -> array.array:
    """Any supported file -> interleaved int16 stereo at 44.1 kHz (plain 44.1 kHz stereo WAV is read directly)."""
    if source.suffix.lower() == ".wav" and _is_plain_wav(source) and seconds is None:
        with wave.open(str(source), "rb") as src:
            data = array.array("h")
            data.frombytes(src.readframes(src.getnframes()))
            if sys.byteorder == "big":
                data.byteswap()
            return data
    if not ffmpeg:
        raise MusicError("Для mp3/ogg нужен FFmpeg: без него музыка из папки не декодируется.")
    work.mkdir(parents=True, exist_ok=True)
    decoded = work / f"decode_{hashlib.sha1(str(source).encode('utf-8')).hexdigest()[:12]}.wav"
    command = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(source), "-vn", "-map", "0:a:0"]
    if seconds is not None:
        command += ["-t", f"{seconds:.3f}"]
    command += ["-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(decoded)]
    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise MusicError(f"Не удалось прочитать «{source.name}»: {detail[-300:]}") from exc
    with wave.open(str(decoded), "rb") as src:
        data = array.array("h")
        data.frombytes(src.readframes(src.getnframes()))
    if sys.byteorder == "big":
        data.byteswap()
    try:
        decoded.unlink()
    except OSError:
        pass
    return data


def make_seamless_loop(frames: array.array, crossfade_sec: float = CROSSFADE_SEC) -> array.array:
    """Loop body whose last part is blended into its first part (equal-power crossfade).

    body = track[O:F-O] + crossfade(tail=track[F-O:F], head=track[0:O]); repeating it has no click.
    """
    total = len(frames) // 2
    overlap = min(int(crossfade_sec * SAMPLE_RATE), total // 4)
    if overlap < 1:
        return array.array("h", frames)
    head = frames[0:2 * overlap]
    tail = frames[2 * (total - overlap):2 * total]
    body = array.array("h", frames[2 * overlap:2 * (total - overlap)])
    blend = array.array("h", [0] * (2 * overlap))
    for i in range(overlap):
        t = (i + 0.5) / overlap
        fade_in, fade_out = math.sin(0.5 * math.pi * t), math.cos(0.5 * math.pi * t)
        for ch in (0, 1):
            k = 2 * i + ch
            blend[k] = int(round(tail[k] * fade_out + head[k] * fade_in))
    body.extend(blend)
    return body


def library_loop(track: Path, cache_dir: Path, ffmpeg: str | None) -> Path:
    """Seamless loop WAV of a library track, cached by file name, size and time."""
    stat = track.stat()
    key = hashlib.sha1(f"{track.name}|{stat.st_size}|{stat.st_mtime_ns}|{CROSSFADE_SEC}".encode("utf-8")).hexdigest()
    target = cache_dir / f"library_{key[:16]}.wav"
    if target.is_file() and target.stat().st_size > 44:
        return target
    frames = _decode_to_frames(ffmpeg, track, cache_dir / "decode")
    if len(frames) < 2 * SAMPLE_RATE:
        raise MusicError(f"Трек «{track.name}» слишком короткий (меньше 1 секунды).")
    return _write_wav(target, make_seamless_loop(frames))


def synth_loop(preset: str, cache_dir: Path) -> Path:
    target = cache_dir / f"ambient_{preset}_v{SYNTH_VERSION}_{SYNTH_LOOP_SEC}s.wav"
    if not target.is_file():
        synthesize_ambient_wav(preset, SYNTH_LOOP_SEC, target)
    return target


def resolve_background(
    preset: str,
    music_dir: str | Path | None,
    *,
    track: str | None = None,
    cache_dir: str | Path | None = None,
    ffmpeg: str | None = None,
    rng: random.Random | None = None,
) -> dict:
    """Choose the background source for one render.

    - synth presets: always the synth (the library is ignored);
    - library_only: a track from the folder (the named one, or random); an empty folder is an error;
    - auto: a track from the folder when there is one, otherwise the epic_drone synth.
    Returns {"source", "preset", "track", "path"}; `path` is a loop-ready WAV.
    """
    if preset not in BG_MUSIC_PRESETS:
        raise MusicError(f"Неизвестный стиль музыки: {preset}.")
    cache = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
    rng = rng or random.Random()
    tracks = list_library_tracks(music_dir)

    if preset in SYNTH_PRESETS:
        return {"source": "synth", "preset": preset, "track": None, "path": synth_loop(preset, cache)}

    if preset == "library_only" and not tracks:
        raise MusicError("В папке музыки нет треков. Добавьте mp3, wav или ogg либо выберите другой стиль.")
    if preset == "auto" and not tracks:
        return {"source": "synth", "preset": "epic_drone", "track": None, "path": synth_loop("epic_drone", cache)}

    chosen = library_track(music_dir, track) if track else rng.choice(tracks)
    return {"source": "library", "preset": None, "track": chosen.name, "path": library_loop(chosen, cache, ffmpeg)}


def preview_wav(preset: str, cache_dir: str | Path | None, *, track: Path | None = None, ffmpeg: str | None = None) -> Path:
    """A 10-second sample: a synth preset, or the first 10 s of a library track."""
    cache = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
    if track is not None:
        target = cache / f"preview_track_{hashlib.sha1(track.name.encode('utf-8')).hexdigest()[:12]}.wav"
        if not target.is_file():
            frames = _decode_to_frames(ffmpeg, track, cache / "decode", seconds=PREVIEW_SEC)
            _write_wav(target, frames)
        return target
    target = cache / f"preview_{preset}_v{SYNTH_VERSION}_{PREVIEW_SEC}s.wav"
    if not target.is_file():
        synthesize_ambient_wav(preset, PREVIEW_SEC, target)
    return target
