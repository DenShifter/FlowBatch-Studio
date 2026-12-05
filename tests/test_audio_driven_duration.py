"""Tests for Audio-Driven Duration:
- Probing real audio duration via ffprobe, wave fallback, and soundfile fallback.
- Binding scene visual duration, zoompan d=frames, and static loop trim to real_duration = audio_duration + pad_tail
  for short, medium, and long phrases.
- Transition handling: hard cut / fade concat (no cumulative drift) and overlapping xfade + acrossfade
  (protecting narration tail by adding fade_duration to outgoing clips).
- Backward compatibility & graceful fallback on missing, empty (0-byte), or corrupt audio and untimed scripts (3.0 s).
"""
import csv
import json
import math
from pathlib import Path
import struct
import wave

import pytest

from flowbatch import renderer
from flowbatch.ffmpeg import FFmpegError
from flowbatch.models import SceneSpec
from flowbatch.renderer import (
    DEFAULT_AUDIO_PAD_TAIL_SEC,
    DEFAULT_FALLBACK_SCENE_SEC,
    _probe_audio_duration,
    render_project,
)


def _write_pcm_wav(path: Path, duration_sec: float, sample_rate: int = 24000) -> Path:
    n_frames = max(1, round(duration_sec * sample_rate))
    with wave.open(str(path), "wb") as wav_out:
        wav_out.setnchannels(1)
        wav_out.setsampwidth(2)
        wav_out.setframerate(sample_rate)
        wav_out.writeframes(struct.pack("<h", 500) * n_frames)
    return path


def test_probe_audio_duration_falls_back_to_python_wave_when_ffprobe_unavailable(tmp_path, monkeypatch):
    wav_file = _write_pcm_wav(tmp_path / "001.wav", 1.375, sample_rate=24000)
    monkeypatch.setattr(renderer, "_find_ffprobe", lambda _ff: None)
    # Even if ffmpeg header probe is also unavailable, pure-Python wave fallback measures exact duration.
    monkeypatch.setattr(renderer, "run_command", lambda *_a, **_kw: (_ for _ in ()).throw(FFmpegError("no ffmpeg")))

    measured = _probe_audio_duration("missing-ffmpeg", wav_file)
    assert measured == pytest.approx(1.375, abs=1e-4)


def test_audio_driven_short_medium_long_phrases_bind_zoompan_and_zero_drift(tmp_path, monkeypatch):
    """Short (1.2s < 3.0s), medium (2.9s ~ 3.0s), and long (5.4s > 3.0s) phrases all bind clip & zoompan frames."""
    image = tmp_path / "scene.png"
    image.write_bytes(b"png")
    w1 = _write_pcm_wav(tmp_path / "001.wav", 1.20)
    w2 = _write_pcm_wav(tmp_path / "002.wav", 2.90)
    w3 = _write_pcm_wav(tmp_path / "003.wav", 5.40)

    # Rigid 3.0 s script intervals (00:00-00:03, 00:03-00:06, 00:06-00:09)
    scenes = [
        SceneSpec(number=1, prompt="short", start_sec=0, end_sec=3, narration="Short line.", image_path=image),
        SceneSpec(number=2, prompt="medium", start_sec=3, end_sec=6, narration="Medium spoken phrase.", image_path=image),
        SceneSpec(number=3, prompt="long", start_sec=6, end_sec=9, narration="Long detailed narration phrase.", image_path=image),
    ]
    monkeypatch.setattr(renderer, "_find_ffprobe", lambda _ff: None)
    monkeypatch.setattr(renderer, "_detect_speech_intervals", lambda *_a: None)

    ffmpeg_commands: list[list[str]] = []

    def fake_run(_ffmpeg, args, **_kwargs):
        ffmpeg_commands.append(list(args))
        Path(args[-1]).write_bytes(b"media")

    monkeypatch.setattr(renderer, "_run_ffmpeg", fake_run)

    fps = 30
    pad_tail = 0.08
    result = render_project(
        scenes,
        tmp_path / "out",
        ffmpeg="ffmpeg-mock",
        fps=fps,
        zoom=0.08,
        transition_sec=0.0,
        audio_pad_tail_sec=pad_tail,
        audio_files=[w1, w2, w3],
        bg_music_enabled=False,
    )

    expected_frames = [
        math.ceil((1.20 + pad_tail) * fps - 1e-9),  # 39 frames = 1.300 s (shrunk from 90 frames / 3.0 s!)
        math.ceil((2.90 + pad_tail) * fps - 1e-9),  # 90 frames = 3.000 s
        math.ceil((5.40 + pad_tail) * fps - 1e-9),  # 165 frames = 5.500 s (extended from 90 frames / 3.0 s!)
    ]
    scene_clip_cmds = sorted(
        (cmd for cmd in ffmpeg_commands if any("Scene_" in str(part) for part in cmd)),
        key=lambda cmd: Path(cmd[-1]).name,
    )
    assert len(scene_clip_cmds) == 3

    for cmd, frames in zip(scene_clip_cmds, expected_frames):
        vf = cmd[cmd.index("-vf") + 1]
        assert f":d={frames}:" in vf
        assert f"trim=end_frame={frames}" in vf
        assert cmd[cmd.index("-frames:v") + 1] == str(frames)

    with open(result["timeline"], encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 3
    running = 0.0
    for row, frames in zip(rows, expected_frames):
        dur = frames / fps
        assert float(row["start_seconds"]) == pytest.approx(running, abs=1e-6)
        running += dur
        assert float(row["end_seconds"]) == pytest.approx(running, abs=1e-6)
    assert result["duration_sec"] == pytest.approx(sum(expected_frames) / fps, abs=1e-6)


def test_xfade_transition_protects_narration_tail_and_avoids_cumulative_drift(tmp_path, monkeypatch):
    """When transition_mode='xfade', outgoing scenes add fade_duration so overlap never clips narration."""
    image = tmp_path / "scene.png"
    image.write_bytes(b"png")
    w1 = _write_pcm_wav(tmp_path / "001.wav", 1.50)
    w2 = _write_pcm_wav(tmp_path / "002.wav", 2.00)
    scenes = [
        SceneSpec(number=1, prompt="one", start_sec=0, end_sec=3, narration="First.", image_path=image),
        SceneSpec(number=2, prompt="two", start_sec=3, end_sec=6, narration="Second.", image_path=image),
    ]
    monkeypatch.setattr(renderer, "_find_ffprobe", lambda _ff: None)
    monkeypatch.setattr(renderer, "_detect_speech_intervals", lambda *_a: None)

    ffmpeg_commands: list[list[str]] = []

    def fake_run(_ffmpeg, args, **_kwargs):
        ffmpeg_commands.append(list(args))
        Path(args[-1]).write_bytes(b"media")

    monkeypatch.setattr(renderer, "_run_ffmpeg", fake_run)

    result = render_project(
        scenes,
        tmp_path / "out_xfade",
        ffmpeg="ffmpeg-mock",
        fps=30,
        transition_sec=0.4,
        transition_mode="xfade",
        audio_pad_tail_sec=0.10,
        audio_files=[w1, w2],
        bg_music_enabled=False,
    )

    # Scene 1: 1.50 + 0.10 pad = 1.60 s (48 frames) + 0.40 s overlap (12 frames) = 60 frames rendered clip,
    # while Scene 2 starts at frame 48 (1.60 s) so xfade overlaps [1.60, 2.00] AFTER speech ends at 1.50 s!
    # Scene 2 (last scene): 2.00 + 0.10 pad = 2.10 s (63 frames), no outgoing overlap -> total = (48 + 63)/30 = 3.70 s.
    assert result["duration_sec"] == pytest.approx(3.70, abs=1e-6)
    xfade_cmd = next(cmd for cmd in ffmpeg_commands if "-filter_complex" in cmd and "xfade=" in cmd[cmd.index("-filter_complex") + 1])
    graph = xfade_cmd[xfade_cmd.index("-filter_complex") + 1]
    assert "xfade=transition=fade:duration=0.400000:offset=1.600000" in graph
    assert "acrossfade=d=0.400000" in graph


def test_corrupt_empty_or_missing_audio_and_untimed_script_fallback_without_crashing(tmp_path, monkeypatch):
    """Empty (0-byte), corrupt, or missing audio files fall back to script timing or 3.0s default with clear logs."""
    image = tmp_path / "scene.png"
    image.write_bytes(b"png")
    valid_wav = _write_pcm_wav(tmp_path / "001.wav", 1.40)
    empty_wav = tmp_path / "002.wav"
    empty_wav.write_bytes(b"")  # 0-byte empty file
    corrupt_wav = tmp_path / "003.wav"
    corrupt_wav.write_bytes(b"NOT_A_VALID_AUDIO_HEADER")
    # Scene 4 has no audio file AND no script timecode -> must fall back to DEFAULT_FALLBACK_SCENE_SEC (3.0 s)

    scenes = [
        SceneSpec(number=1, prompt="ok", start_sec=0, end_sec=3, narration="Valid.", image_path=image),
        SceneSpec(number=2, prompt="empty", start_sec=3, end_sec=5.5, narration="Empty file.", image_path=image),
        SceneSpec(number=3, prompt="corrupt", duration_sec=4.0, narration="Corrupt file.", image_path=image),
        SceneSpec(number=4, prompt="untimed", narration="Missing audio and untimed.", image_path=image),
    ]
    monkeypatch.setattr(renderer, "_find_ffprobe", lambda _ff: None)
    monkeypatch.setattr(renderer, "_detect_speech_intervals", lambda *_a: None)
    monkeypatch.setattr(renderer, "run_command", lambda *_a, **_kw: (_ for _ in ()).throw(FFmpegError("Invalid data")))

    def fake_run(_ffmpeg, args, **_kwargs):
        if "-i" in args and str(corrupt_wav) in args:
            raise FFmpegError("Invalid data found when processing input")
        Path(args[-1]).write_bytes(b"media")

    monkeypatch.setattr(renderer, "_run_ffmpeg", fake_run)
    logs: list[str] = []

    result = render_project(
        scenes,
        tmp_path / "out_fallback",
        ffmpeg="ffmpeg-mock",
        fps=30,
        audio_pad_tail_sec=DEFAULT_AUDIO_PAD_TAIL_SEC,
        audio_files=[valid_wav, empty_wav, corrupt_wav],
        bg_music_enabled=False,
        log=logs.append,
    )

    # Scene 1: 1.40 + 0.10 = 1.50 s
    # Scene 2 (empty wav): script fallback 2.50 s
    # Scene 3 (corrupt wav): script duration_sec fallback 4.00 s
    # Scene 4 (missing wav + untimed): DEFAULT_FALLBACK_SCENE_SEC = 3.00 s
    assert DEFAULT_FALLBACK_SCENE_SEC == 3.0
    assert result["duration_sec"] == pytest.approx(1.50 + 2.50 + 4.00 + 3.00, abs=1e-6)
    manifest = json.loads(result["manifest"].read_text(encoding="utf-8"))
    assert manifest["audio_driven_duration"] is True
    assert manifest["audio_pad_tail_seconds"] == pytest.approx(DEFAULT_AUDIO_PAD_TAIL_SEC)
    joined_warnings = "\n".join(result["warnings"])
    assert "002.wav" in joined_warnings
    assert "003.wav" in joined_warnings
    assert "004" in joined_warnings
    assert any("002" in line for line in logs)
    assert any("004" in line for line in logs)
