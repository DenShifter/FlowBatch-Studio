"""Local (Piper) voice-over: voice choice, skipping finished scenes, stop and error handling.

Piper itself is not needed for these tests: synthesis and model loading are replaced with fakes.
"""
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import sys

from flowbatch import local_tts
from flowbatch.local_tts import LocalVoiceError, LocalVoiceJob, PiperWorker


class FakeVoice:
    """Stands in for a loaded Piper voice: writes a placeholder file per scene."""

    def __init__(self, on_scene=None):
        self.on_scene = on_scene
        self.closed = False

    def synthesize(self, text, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"RIFF")
        if self.on_scene:
            self.on_scene(target)
        return 1.0

    def close(self):
        self.closed = True


CATALOG = {
    "en_US-lessac-high": {
        "name": "lessac", "quality": "high", "num_speakers": 1,
        "language": {"family": "en", "code": "en_US"},
        "files": {
            "en/en_US/lessac/high/en_US-lessac-high.onnx": {"size_bytes": 12},
            "en/en_US/lessac/high/en_US-lessac-high.onnx.json": {"size_bytes": 5},
        },
    },
    "en_US-ryan-medium": {
        "name": "ryan", "quality": "medium", "num_speakers": 1,
        "language": {"family": "en", "code": "en_US"},
        "files": {"en/en_US/ryan/medium/en_US-ryan-medium.onnx": {"size_bytes": 3},
                  "en/en_US/ryan/medium/en_US-ryan-medium.onnx.json": {"size_bytes": 3}},
    },
    "en_US-libritts-high": {
        "name": "libritts", "quality": "high", "num_speakers": 904,
        "language": {"family": "en", "code": "en_US"},
        "files": {},
    },
    "ru_RU-irina-medium": {
        "name": "irina", "quality": "medium", "num_speakers": 1,
        "language": {"family": "ru", "code": "ru_RU"},
        "files": {},
    },
}


def test_voice_choices_keep_single_speaker_voices_of_the_language_best_first():
    rows = local_tts.voice_choices(CATALOG, "en")
    assert [row["key"] for row in rows] == ["en_US-lessac-high", "en_US-ryan-medium"]
    assert rows[0]["label"] == "Lessac · high"


def test_default_voice_prefers_the_curated_one_and_falls_back_to_the_best():
    assert local_tts.default_voice_key(CATALOG, "en") == "en_US-lessac-high"
    assert local_tts.default_voice_key(CATALOG, "ru") == "ru_RU-irina-medium"
    assert local_tts.default_voice_key(CATALOG, "de") is None


def test_model_is_not_downloaded_again_when_files_are_already_complete(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    (models / "en_US-lessac-high.onnx").write_bytes(b"x" * 12)
    (models / "en_US-lessac-high.onnx.json").write_bytes(b"y" * 5)

    def no_network(*args, **kwargs):
        raise AssertionError("must not download a complete model")

    monkeypatch.setattr(local_tts, "_download", no_network)
    model, config = local_tts.ensure_voice_model(CATALOG, "en_US-lessac-high", models)
    assert model.name == "en_US-lessac-high.onnx" and config.name == "en_US-lessac-high.onnx.json"


def test_scene_items_skip_finished_empty_and_zero_length_scenes(tmp_path):
    scenes = [
        SimpleNamespace(number=1, narration="Done already.", resolved_duration=4.0),
        SimpleNamespace(number=2, narration="Needs audio.", resolved_duration=4.0),
        SimpleNamespace(number=3, narration="   ", resolved_duration=4.0),
        SimpleNamespace(number=4, narration="Zero length.", resolved_duration=0),
    ]
    items = local_tts.scene_items(scenes, {1}, tmp_path / "audio", lambda scene: scene.narration)
    assert [(number, text) for number, text, _ in items] == [(2, "Needs audio.")]
    assert items[0][2] == tmp_path / "audio" / "002.wav"


def _wait(job: LocalVoiceJob, states: set[str], timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        snap = job.snapshot()
        if snap["state"] in states:
            return snap
        time.sleep(0.02)
    raise AssertionError(f"state never reached {states}: {job.snapshot()}")


def test_job_writes_only_the_missing_scenes_and_reports_done(tmp_path):
    written = []
    voice = FakeVoice(on_scene=lambda target: written.append(target.name))
    job = LocalVoiceJob()
    items = [(2, "Second.", tmp_path / "002.wav"), (3, "Third.", tmp_path / "003.wav")]
    job.start(language="en", voice_key="v", build_items=lambda: (items, ""), load=lambda key: voice)
    snap = _wait(job, {"done", "error"})
    assert snap["state"] == "done", snap
    assert snap["done"] == 2 and snap["total"] == 2
    assert written == ["002.wav", "003.wav"]
    assert voice.closed  # the child process is always closed at the end


def test_job_with_nothing_to_do_finishes_without_loading_a_voice(tmp_path):
    loaded = []
    job = LocalVoiceJob()
    job.start(language="en", voice_key="v", build_items=lambda: ([], "Все сцены уже озвучены."), load=lambda key: loaded.append(key))
    snap = _wait(job, {"done"})
    assert snap["message"] == "Все сцены уже озвучены."
    assert loaded == []


def test_stop_finishes_the_current_scene_and_keeps_the_rest(tmp_path):
    job = LocalVoiceJob()
    seen = []
    voice = FakeVoice(on_scene=lambda target: (seen.append(target.name), job.stop()))
    items = [(n, f"Scene {n}.", tmp_path / f"{n:03d}.wav") for n in (1, 2, 3)]
    job.start(language="en", voice_key="v", build_items=lambda: (items, ""), load=lambda key: voice)
    snap = _wait(job, {"stopped", "done", "error"})
    assert snap["state"] == "stopped", snap
    assert seen == ["001.wav"]
    assert voice.closed


def test_missing_voice_package_reports_a_russian_error_and_keeps_the_server_alive(tmp_path):
    def broken_load(key):
        raise LocalVoiceError("Пакет piper-tts не установлен. Нажмите «Установить локальный голос».")

    job = LocalVoiceJob()
    job.start(language="en", voice_key="v", build_items=lambda: ([(1, "Hi.", tmp_path / "001.wav")], ""), load=broken_load)
    snap = _wait(job, {"error"})
    assert "piper-tts" in snap["error"]
    assert not job.running()


def test_second_start_while_running_is_refused(tmp_path):
    release = threading.Event()

    def slow_items():
        release.wait(2)
        return [], "nothing"

    job = LocalVoiceJob()
    job.start(language="en", voice_key="v", build_items=slow_items, load=lambda key: object())
    with pytest.raises(LocalVoiceError):
        job.start(language="en", voice_key="v", build_items=slow_items, load=lambda key: object())
    release.set()
    _wait(job, {"done"})


def test_requirements_file_keeps_piper_out_of_the_main_install():
    root = Path(__file__).resolve().parents[1]
    assert "piper-tts" not in (root / "requirements.txt").read_text(encoding="utf-8")
    assert "piper-tts" in (root / "requirements-local-tts.txt").read_text(encoding="utf-8")


def test_a_crashing_voice_process_does_not_take_the_server_down(tmp_path):
    # Simulates the espeak-ng failure from the Windows report: the child prints the error and exits.
    script = "import sys; sys.stderr.write(\"Error processing file 'espeak-ng-data\\\\phontab': No such file or directory\\n\"); sys.exit(3)"
    with pytest.raises(LocalVoiceError) as caught:
        PiperWorker(tmp_path / "m.onnx", tmp_path / "m.onnx.json", command=[sys.executable, "-c", script])
    assert "phontab" in str(caught.value)
    assert "AI Studio" in str(caught.value)


def test_worker_reports_a_bad_model_as_an_error_and_keeps_serving(tmp_path):
    # The real worker process: a missing model is an ordinary error reply, not a crash.
    with pytest.raises(LocalVoiceError):
        PiperWorker(tmp_path / "missing.onnx", tmp_path / "missing.onnx.json")
