import pytest

from flowbatch import ffmpeg


def test_gpu_encoder_validation_is_explicit_and_smoke_tests_device(monkeypatch):
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        if "encoder=h264_nvenc" in command:
            return "Encoder h264_nvenc [NVIDIA NVENC H.264 encoder]"
        return ""

    monkeypatch.setattr(ffmpeg, "run_command", fake_run)
    ffmpeg.validate_video_encoder("ffmpeg-test", "h264_nvenc")
    assert len(calls) == 2
    assert calls[0][-1] == "encoder=h264_nvenc"
    assert calls[1][calls[1].index("-c:v") + 1] == "h264_nvenc"
    assert "-f" in calls[1] and calls[1][-2:] == ["null", "-"]


def test_unavailable_gpu_encoder_fails_without_cpu_fallback(monkeypatch):
    def fail_run(command, **_kwargs):
        if "encoder=h264_qsv" in command:
            raise ffmpeg.FFmpegError("Unknown encoder")
        raise AssertionError("No fallback encoder should be tried")

    monkeypatch.setattr(ffmpeg, "run_command", fail_run)
    with pytest.raises(ffmpeg.FFmpegError, match="не переключится на другое устройство автоматически"):
        ffmpeg.validate_video_encoder("ffmpeg-test", "h264_qsv")


def test_encoder_choice_whitelist_and_quality_arguments():
    assert ffmpeg.video_encoder_args("libx264") == ["-preset", "veryfast", "-crf", "18"]
    with pytest.raises(ffmpeg.FFmpegError, match="неизвестный"):
        ffmpeg.video_encoder_args("custom-encoder")
    with pytest.raises(ffmpeg.FFmpegError, match="Выберите CPU"):
        ffmpeg.validate_video_encoder("ffmpeg-test", "auto")


# ---- 1.15.47: real FFmpeg checks for the background-music mix ----

import array
import math
import re
import subprocess
import wave
from pathlib import Path

from flowbatch import music
from flowbatch.ffmpeg import build_audio_mix_filter
from flowbatch.models import SceneSpec
from flowbatch.renderer import render_project

ffmpeg_required = pytest.mark.skipif(ffmpeg.find_ffmpeg() is None, reason="FFmpeg не найден")


def _tone(path: Path, freq: float, seconds: float, amp: float, start: float = 0.0, end: float | None = None) -> Path:
    rate = 44100
    end = seconds if end is None else end
    frames = round(seconds * rate)
    samples = array.array("h", [0]) * (2 * frames)
    for i in range(frames):
        t = i / rate
        if start <= t < end:
            value = int(amp * 32767 * math.sin(2 * math.pi * freq * t))
            samples[2 * i] = value
            samples[2 * i + 1] = value
    with wave.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(samples.tobytes())
    return path


def _level_at(path: Path, freq: float, start: float, end: float) -> float:
    """Amplitude of one frequency inside a time window (a single DFT bin, left channel)."""
    with wave.open(str(path), "rb") as src:
        rate = src.getframerate()
        data = array.array("h")
        data.frombytes(src.readframes(src.getnframes()))
    window = data[0::2][int(start * rate):int(end * rate)]
    n = len(window)
    real = sum(x * math.cos(2 * math.pi * freq * i / rate) for i, x in enumerate(window))
    imag = sum(x * math.sin(2 * math.pi * freq * i / rate) for i, x in enumerate(window))
    return 2.0 * math.hypot(real, imag) / n


@ffmpeg_required
def test_speech_pulls_the_music_down_and_the_pause_brings_it_back(tmp_path):
    ffmpeg_bin = ffmpeg.find_ffmpeg()
    # The music fades in over 2 s and out over the last 3 s, so the measured windows sit in the steady middle.
    voice = _tone(tmp_path / "voice.wav", 1000, 12.0, 0.3, start=3.0, end=4.0)  # speech 3-4 s, then silence
    bed = _tone(tmp_path / "bed.wav", 440, 12.0, 0.5)                          # steady music tone
    results = {}
    for ducking in (True, False):
        graph, out = build_audio_mix_filter(
            voice_label="[0:a:0]", music_label="[1:a:0]", total_sec=12.0, music_volume=0.5,
            ducking=ducking, loudnorm=False,
        )
        target = tmp_path / f"mix_{ducking}.wav"
        subprocess.run([
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", str(voice), "-i", str(bed),
            "-filter_complex", graph, "-map", out, "-t", "12", "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(target),
        ], check=True)
        results[ducking] = (_level_at(target, 440, 3.4, 3.9), _level_at(target, 440, 6.0, 6.8))
    speech_on, pause_on = results[True]
    speech_off, pause_off = results[False]
    assert speech_on < 0.6 * pause_on          # under speech the music drops by several dB
    assert abs(speech_off / pause_off - 1) < 0.1  # without ducking it stays flat
    assert pause_on > 0.9 * pause_off          # in the pause it is back at its level


@ffmpeg_required
def test_full_render_lands_at_minus_14_lufs_with_music_and_ducking(tmp_path, monkeypatch):
    ffmpeg_bin = ffmpeg.find_ffmpeg()
    monkeypatch.setattr(music, "SYNTH_LOOP_SEC", 4)
    image = tmp_path / "a.png"
    subprocess.run([ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=red:s=320x180", "-frames:v", "1", str(image)], check=True)
    voice = _tone(tmp_path / "001.wav", 220, 2.5, 0.1)
    scenes = [SceneSpec(number=1, prompt="a", start_sec=0, end_sec=3, narration="Текст.", image_path=image)]
    result = render_project(
        scenes, tmp_path / "out", ffmpeg=ffmpeg_bin, width=320, height=180, fps=24, encoder="libx264", threads=2,
        zoom=0.08, transition_sec=0.4, subtitle_style="classic", work_dir=tmp_path / "work",
        audio_files=[voice], audio_language="ru", music_cache_dir=tmp_path / "cache",
        bg_music_preset="epic_drone", audio_ducking_enabled=True, loudnorm_enabled=True,
    )
    text = subprocess.run([ffmpeg_bin, "-hide_banner", "-i", str(result["video"]), "-af", "ebur128=peak=true",
                           "-f", "null", "-"], capture_output=True, text=True).stderr
    integrated = float(re.findall(r"I:\s+(-?[\d.]+) LUFS", text)[-1])
    assert -15.0 <= integrated <= -13.0, integrated
    assert result["background_music"]["source"] == "synth"
