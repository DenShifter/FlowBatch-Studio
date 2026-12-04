"""The render must show progress while it analyses voice-over, and one failed alignment must not stop it."""
from pathlib import Path

import pytest

from flowbatch import renderer
from flowbatch.models import SceneSpec
from flowbatch.word_align import WordAlignError


class _Stop(Exception):
    """Raised by the progress callback to end the test right after the analysis phase."""


def _scenes(tmp_path: Path):
    scenes, audio = [], []
    for number in (1, 2, 3):
        image = tmp_path / f"img{number}.png"
        image.write_bytes(b"png")
        clip = tmp_path / f"{number:03d}_voice.wav"
        clip.write_bytes(b"wav")
        scenes.append(SceneSpec(number=number, prompt="p", duration_sec=2.0,
                                narration=f"Текст сцены {number}.", image_path=image))
        audio.append(clip)
    return scenes, audio


def _fake_normalize(_ffmpeg, _source, target, **_kwargs):
    """Stand-in for the FFmpeg normalization step: writes a placeholder at the target path."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"pcm")
    return target


def test_analysis_reports_each_scene_and_survives_one_alignment_error(tmp_path, monkeypatch):
    scenes, audio = _scenes(tmp_path)
    monkeypatch.setattr(renderer, "_probe_audio_duration", lambda ffmpeg, path: 2.0)
    monkeypatch.setattr(renderer, "_normalize_audio_file", _fake_normalize)
    monkeypatch.setattr(renderer, "_detect_speech_intervals", lambda ffmpeg, path, duration: [(0.0, 1.0)])

    def fake_align(ffmpeg, models_dir, audio_path, text, duration=None):
        if "2" in text:
            raise WordAlignError("модель не загрузилась для сцены 2")
        return [(0.0, 0.5)]

    monkeypatch.setattr(renderer, "align_scene", fake_align)
    phases: list[tuple[str, float]] = []

    def progress(phase, fraction):
        phases.append((phase, fraction))
        if phase.startswith("Подготовка сценовых клипов"):
            raise _Stop()

    with pytest.raises(_Stop):
        renderer.render_project(
            scenes, tmp_path / "out", ffmpeg="ffmpeg", audio_files=audio,
            progress=progress, word_align_models_dir=tmp_path / "models", work_dir=tmp_path / "work",
        )

    analysis = [item for item in phases if item[0].startswith("Анализ озвучки: сцена")]
    assert [phase for phase, _ in analysis] == [
        "Анализ озвучки: сцена 1 из 3", "Анализ озвучки: сцена 2 из 3", "Анализ озвучки: сцена 3 из 3",
    ]
    fractions = [fraction for _, fraction in analysis]
    assert fractions == sorted(fractions) and fractions[-1] > 0  # the bar moves during analysis
    assert phases[0][0] == "Анализ озвучки: подготовка"


def test_stop_during_analysis_is_honoured_before_the_next_scene(tmp_path, monkeypatch):
    import threading

    scenes, audio = _scenes(tmp_path)
    cancel = threading.Event()
    seen: list[str] = []
    monkeypatch.setattr(renderer, "_probe_audio_duration", lambda ffmpeg, path: 2.0)

    def detect(ffmpeg, path, duration):
        seen.append(path.name)
        cancel.set()  # the user presses Stop while scene 1 is being analysed
        return [(0.0, 1.0)]

    monkeypatch.setattr(renderer, "_detect_speech_intervals", detect)
    with pytest.raises(renderer.RenderError, match="остановлена"):
        renderer.render_project(
            scenes, tmp_path / "out", ffmpeg="ffmpeg", audio_files=audio,
            progress=lambda phase, fraction: None, cancel_event=cancel, work_dir=tmp_path / "work",
        )
    assert seen == [audio[0].name]
