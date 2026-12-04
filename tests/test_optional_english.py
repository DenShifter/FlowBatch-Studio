"""English is optional: a Russian-only video or voice-over needs no English audio or English video.

FFmpeg, the renderer and the translator are replaced by fakes; the choice of files and output names is real.
"""
import threading
from pathlib import Path

import pytest

from flowbatch import web_server
from flowbatch.languages import normalize_languages
from flowbatch.web_server import WebState

MASTER = (
    "Сцена 001 — 00:00–00:02 (2 сек.)\nNarration excerpt: Hello there.\nIMAGE PROMPT — ENGLISH:\nVisual-only."
).encode("utf-8")


def test_normalize_keeps_english_by_default_and_can_drop_it():
    assert normalize_languages(["ru"]) == ["en", "ru"]
    assert normalize_languages(["ru"], include_source=False) == ["ru"]
    assert normalize_languages([], include_source=False) == []
    assert normalize_languages(["en", "uk"], include_source=False) == ["en", "uk"]
    with pytest.raises(ValueError):
        normalize_languages(["xx"], include_source=False)


def test_render_and_voice_accept_russian_only(tmp_path):
    state = WebState(tmp_path / "workspace")
    assert state._render_languages({"languages": ["ru"]}) == ["ru"]
    assert state._voice_languages_from_options({"languages": ["ru"]}) == ["ru"]
    # Old clients that send no list keep the English default.
    assert state._render_languages({}) == ["en"]
    assert state._voice_languages_from_options({}) == ["en"]


def test_render_with_no_language_is_refused(tmp_path):
    state = WebState(tmp_path / "workspace")
    with pytest.raises(ValueError, match="Отметьте хотя бы один язык"):
        state._render_languages({"languages": []})
    with pytest.raises(ValueError, match="Отметьте хотя бы один язык"):
        state._voice_languages_from_options({"languages": []})


def _russian_only_state(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    state.save_upload("asset", "images/001.png", b"image")
    # Only the Russian voice-over exists: no English audio at all.
    state.save_upload("asset", "audio_ai_studio/ru/001.wav", b"russian audio")
    return state


def test_russian_video_is_built_without_english_video_or_english_audio(tmp_path, monkeypatch):
    state = _russian_only_state(tmp_path)
    rendered = []

    def fake_render_project(scenes, output, **kwargs):
        rendered.append({"output": Path(output), "audio": kwargs.get("audio_files"), "scenes": scenes})
        output = Path(output)
        output.mkdir(parents=True, exist_ok=True)
        # The real renderer writes final_video.mp4 into the output folder for English; other languages get a scene name.
        video = output / ("final_video.mp4" if output.name == "output" else "scene_render.mp4")
        video.write_bytes(b"video")
        manifest = output / "render_manifest.json"
        manifest.write_text('{"video": "x"}', encoding="utf-8")
        return {"video": str(video), "manifest": str(manifest)}

    monkeypatch.setattr(web_server, "render_project", fake_render_project)
    monkeypatch.setattr(web_server, "check_ffmpeg", lambda *args, **kwargs: ("ffmpeg", "test"))
    monkeypatch.setattr(web_server, "validate_video_encoder", lambda *args, **kwargs: None)
    monkeypatch.setattr(web_server, "is_language_installed", lambda code: True)
    monkeypatch.setattr(state, "_ensure_translated_narrations", lambda scenes, code: {1: "Привет, мир."})

    started = {}

    def run_now(name, task):
        started["name"] = name
        task(lambda *args: None, lambda *args: None, threading.Event())

    monkeypatch.setattr(state.jobs, "start", run_now)

    state._start_task("render", {"languages": ["ru"], "fps": 30, "threads": 2, "encoder": "libx264"})

    assert len(rendered) == 1, "only the Russian video is rendered"
    assert rendered[0]["output"].name == "russian_render"
    assert rendered[0]["audio"] and rendered[0]["audio"][0].name == "001.wav"
    assert "ru" in str(rendered[0]["audio"][0])
    assert rendered[0]["scenes"][0].narration == "Привет, мир."
    assert (state.output_dir / "final_video_ru.mp4").is_file()
    assert not (state.output_dir / "final_video.mp4").exists()
    assert started["name"] == "FFmpeg · сборка видео: RU"


def test_russian_video_is_refused_clearly_when_its_voice_is_missing(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    state.save_upload("asset", "images/001.png", b"image")
    monkeypatch.setattr(web_server, "check_ffmpeg", lambda *args, **kwargs: ("ffmpeg", "test"))
    monkeypatch.setattr(web_server, "validate_video_encoder", lambda *args, **kwargs: None)
    monkeypatch.setattr(state, "_ensure_translated_narrations", lambda scenes, code: {1: "Привет."})
    monkeypatch.setattr(state.jobs, "start", lambda name, task: pytest.fail("render must not start"))
    with pytest.raises(ValueError, match="Русский"):
        state._start_task("render", {"languages": ["ru"], "fps": 30, "threads": 2, "encoder": "libx264"})


def test_english_only_render_keeps_the_original_path(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    state.save_upload("asset", "images/001.png", b"image")
    state.save_upload("asset", "audio_ai_studio/001.wav", b"english audio")
    rendered = []

    def fake_render_project(scenes, output, **kwargs):
        rendered.append(kwargs.get("audio_files"))
        output = Path(output)
        output.mkdir(parents=True, exist_ok=True)
        video = output / "final_video.mp4"
        video.write_bytes(b"video")
        manifest = output / "render_manifest.json"
        manifest.write_text("{}", encoding="utf-8")
        return {"video": str(video), "manifest": str(manifest)}

    monkeypatch.setattr(web_server, "render_project", fake_render_project)
    monkeypatch.setattr(web_server, "check_ffmpeg", lambda *args, **kwargs: ("ffmpeg", "test"))
    monkeypatch.setattr(web_server, "validate_video_encoder", lambda *args, **kwargs: None)
    monkeypatch.setattr(state.jobs, "start", lambda name, task: task(lambda *a: None, lambda *a: None, threading.Event()))

    state._start_task("render", {"languages": ["en"], "fps": 30, "threads": 2, "encoder": "libx264"})
    assert rendered and rendered[0] and rendered[0][0].name == "001.wav"
    assert (state.output_dir / "final_video.mp4").is_file()


def test_voice_plan_for_russian_only_has_no_english_tracks(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    state.save_upload("asset", "images/001.png", b"image")
    monkeypatch.setattr(web_server, "is_language_installed", lambda code: True)
    monkeypatch.setattr(state, "_ensure_translated_narrations", lambda scenes, code: {1: "Привет, мир."})
    plan = state.plan_voice_queue({"languages": ["ru"], "voice_name": "Kore", "model": "gemini-3.8-flash-tts"})
    counts = plan.get("per_language_requests") or {}
    assert counts.get("en", 0) == 0
    assert counts.get("ru", 0) >= 1
