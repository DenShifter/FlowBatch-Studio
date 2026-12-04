"""Local voice-over with several languages (1.15.44): one job, one model, a voice per language.

The model is replaced by a fake; the real Chatterbox run is not started here.
"""
import time
from pathlib import Path

import pytest

from flowbatch import chatterbox_engine
from flowbatch.local_tts import LocalVoiceError, LocalVoiceJob
from flowbatch.web_server import WebState

MASTER = (
    "Сцена 001 — 00:00–00:02 (2 сек.)\nNarration excerpt: Hello there.\nIMAGE PROMPT — ENGLISH:\nVisual-only."
).encode("utf-8")


class FakeVoice:
    def __init__(self, log, language):
        self.log, self.language = log, language

    def synthesize(self, text, target):
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_bytes(b"audio")
        self.log.append((self.language, text))


def _wait(job, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if job.snapshot()["state"] in {"done", "error", "stopped"}:
            return job.snapshot()
        time.sleep(0.02)
    raise AssertionError(job.snapshot())


def test_languages_run_in_order_with_one_session_close(tmp_path):
    log, closed = [], []
    job = LocalVoiceJob()

    def track(language):
        target = tmp_path / language / "001.wav"
        return (
            language,
            f"{language}-voice",
            lambda: ([(1, f"text {language}", target)], ""),
            lambda key, language=language: FakeVoice(log, language),
        )

    job.start_tracks([track("en"), track("ru")], close=lambda: closed.append(True))
    final = _wait(job)
    assert final["state"] == "done"
    assert [item[0] for item in log] == ["en", "ru"]  # in the order the user chose
    assert (tmp_path / "ru" / "001.wav").is_file()
    assert closed == [True]  # the shared model is released once, after the last language


def test_failed_language_stops_the_run_and_still_releases_the_model(tmp_path):
    closed = []
    job = LocalVoiceJob()

    def bad_load(_key):
        raise LocalVoiceError("Не хватило видеопамяти.")

    job.start_tracks(
        [("en", "en-voice", lambda: ([(1, "x", tmp_path / "en.wav")], ""), lambda key: FakeVoice([], "en")),
         ("ru", "ru-voice", lambda: ([(1, "y", tmp_path / "ru.wav")], ""), bad_load)],
        close=lambda: closed.append(True),
    )
    final = _wait(job)
    assert final["state"] == "error"
    assert "видеопамяти" in final["error"]
    assert closed == [True]


def test_empty_selection_is_refused(tmp_path):
    with pytest.raises(LocalVoiceError):
        LocalVoiceJob().start_tracks([])


def test_manual_start_refuses_empty_and_unsupported_languages(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    with pytest.raises(ValueError, match="Отметьте хотя бы один язык"):
        state.start_local_voice({"languages": []})
    monkeypatch.setattr(chatterbox_engine, "installed", lambda workspace: True)
    with pytest.raises(ValueError, match="не озвучивается на этом компьютере"):
        state.start_local_voice({"languages": ["uk"]})  # Ukrainian is refused before anything starts
    assert state.local_voice.snapshot()["state"] == "idle"


def test_manual_start_needs_a_voice_for_each_language(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    monkeypatch.setattr(chatterbox_engine, "installed", lambda workspace: True)
    with pytest.raises(ValueError, match="нет голоса"):
        state.start_local_voice({"languages": ["en"], "voices": {}})
