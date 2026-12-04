"""Voice-over languages: English always, other languages after an explicit download; video count follows the choice."""

import json
import threading
from pathlib import Path

import pytest

from flowbatch import languages, translations, web_server
from flowbatch.assets import _audio_language
from flowbatch.web_server import WebState

MASTER = (
    "Сцена 001 — 00:00–00:02 (2 сек.)\nNarration excerpt: Hello there.\nIMAGE PROMPT — ENGLISH:\nVisual-only."
).encode("utf-8")


def _state_with_scene(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    state.save_upload("asset", "images/001.png", b"image")
    state.save_upload("asset", "audio_ai_studio/001.wav", b"english audio")
    return state


def test_language_list_and_normalisation():
    assert languages.DEFAULT_VOICE_LANGUAGES == ["en", "ru"]
    assert "uk" in languages.VOICE_LANGUAGES and languages.VOICE_LANGUAGES["uk"]["argos"] == "uk"
    assert languages.normalize_languages(["uk"]) == ["en", "uk"]
    assert languages.normalize_languages(["uk", "ru", "uk"]) == ["en", "ru", "uk"]
    assert languages.normalize_languages([]) == ["en"]
    with pytest.raises(ValueError):
        languages.normalize_languages(["xx"])


def test_ukrainian_audio_is_recognised_by_folder_and_file_name():
    assert _audio_language(Path("audio_ai_studio/uk/001.wav")) == "uk"
    assert _audio_language(Path("001_uk.wav")) == "uk"
    assert _audio_language(Path("001_ukrainian.mp3")) == "uk"
    assert _audio_language(Path("001_укр.mp3")) == "uk"
    assert _audio_language(Path("001.wav")) is None


def test_project_name_does_not_tag_every_file_as_a_language(tmp_path):
    # A project called "Id" (Indonesian code) must not turn all of its untagged audio into Indonesian.
    assert _audio_language(Path("projects/Id/assets/audio_ai_studio/001.wav")) is None


def test_package_presence_is_checked_on_disk_and_nothing_is_downloaded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # keep the real ~/.local Argos folder out of the test
    monkeypatch.setenv("ARGOS_PACKAGES_DIR", str(tmp_path))
    assert translations.is_language_installed("en") is True
    assert translations.is_language_installed("uk") is False

    package = tmp_path / "translate-en_uk-1_4"
    (package / "model").mkdir(parents=True)
    (package / "metadata.json").write_text("{}", encoding="utf-8")
    (package / "sentencepiece.model").write_bytes(b"sp")
    (package / "model" / "model.bin").write_bytes(b"weights")
    assert translations.is_language_installed("uk") is True
    assert translations.is_language_installed("ru") is False


def test_catalog_shows_every_language_but_only_installed_ones_are_ready(tmp_path, monkeypatch):
    state = _state_with_scene(tmp_path)
    monkeypatch.setattr(web_server, "is_language_installed", lambda code: code == "ru")
    rows = {row["code"]: row for row in state.voice_language_catalog()["languages"]}
    assert rows["en"]["state"] == "builtin"
    assert rows["ru"]["installed"] is True and rows["ru"]["state"] == "installed"
    assert rows["uk"]["installed"] is False and rows["uk"]["state"] == "available"
    assert "size" in rows["uk"]  # sizes are not claimed: they were not verified


def test_voice_queue_refuses_language_without_downloaded_package(tmp_path, monkeypatch):
    state = _state_with_scene(tmp_path)
    monkeypatch.setattr(web_server, "is_language_installed", lambda _code: False)
    with pytest.raises(ValueError, match="Скачать"):
        state.plan_voice_queue({"languages": ["en", "uk"], "voice_name": "Kore", "model": "gemini-3.8-flash-tts"})


def test_voice_queue_plans_one_request_per_selected_language(tmp_path, monkeypatch):
    state = _state_with_scene(tmp_path)
    monkeypatch.setattr(web_server, "is_language_installed", lambda _code: True)
    monkeypatch.setattr(
        web_server,
        "translate_english",
        lambda values, language: [f"{language.upper()}: {value}" for value in values],
    )
    plan = state.plan_voice_queue({"languages": ["en", "uk"], "voice_name": "Kore", "model": "gemini-3.8-flash-tts"})
    # The English file for scene 1 already exists, so only the Ukrainian track is requested.
    assert plan["per_language_requests"] == {"en": 0, "uk": 1}
    assert [batch["language"] for batch in plan["batches"]] == ["uk"]
    internal = state._prepare_voice_queue({"languages": ["en", "uk"], "voice_name": "Kore", "model": "gemini-3.8-flash-tts"})
    assert internal["batches"][0]["narration"] == "UK: Hello there."
    # Ukrainian text is kept in its own cache file, not in the Russian one.
    assert state.translation_cache_path("uk").name == "narration_uk.json"
    assert state.translation_cache_path("ru").name == "narration_ru.json"


def test_render_builds_one_video_per_selected_language(tmp_path, monkeypatch):
    state = _state_with_scene(tmp_path)
    state.save_upload("asset", "audio_ai_studio/uk/001.wav", b"ukrainian audio")
    monkeypatch.setattr(web_server, "is_language_installed", lambda _code: True)
    state._ensure_translated_narrations = lambda _scenes, _language="ru": {1: "Привіт."}
    monkeypatch.setattr(web_server, "check_ffmpeg", lambda _path: ("ffmpeg-test", "test ffmpeg"))
    monkeypatch.setattr(web_server, "validate_video_encoder", lambda _ffmpeg, _encoder: None)
    calls = []

    def fake_render_project(scenes, output_dir, **options):
        output_dir.mkdir(parents=True, exist_ok=True)
        video = output_dir / "final_video.mp4"
        video.write_bytes(b"video")
        manifest = output_dir / "render_manifest.json"
        manifest.write_text(json.dumps({"video": str(video)}), encoding="utf-8")
        calls.append({"scenes": scenes, "audio": options["audio_files"], "output": output_dir})
        return {"video": video, "manifest": manifest}

    monkeypatch.setattr(web_server, "render_project", fake_render_project)
    captured = {}
    state.jobs.start = lambda name, function: captured.update({"name": name, "function": function})
    state.start_task("render", {"languages": ["en", "uk"], "encoder": "libx264", "threads": 2})
    captured["function"](lambda _text: None, lambda _phase, _value: None, threading.Event())

    assert len(calls) == 2
    assert calls[1]["scenes"][0].narration == "Привіт."
    assert calls[1]["audio"][0].name == "001.wav" and calls[1]["audio"][0].parent.name == "uk"
    assert (state.output_dir / "final_video.mp4").is_file()
    assert (state.output_dir / "final_video_uk.mp4").is_file()
    assert (state.output_dir / "render_manifest_uk.json").is_file()
    assert "EN + UK" in captured["name"]


def test_render_english_only_builds_single_video(tmp_path):
    state = _state_with_scene(tmp_path)
    assert state._render_languages({"languages": ["en"]}) == ["en"]
    assert state._render_languages({}) == ["en"]
    # English is optional now: a language chosen alone gives a video without the English one.
    assert state._render_languages({"languages": ["uk"]}) == ["uk"]
    assert state._render_languages({"languages": ["en", "uk"]}) == ["en", "uk"]
    assert state._render_languages({"russian_version": True}) == ["en", "ru"]


def _write_argos_package(folder, from_code, to_code):
    (folder / "model").mkdir(parents=True)
    (folder / "metadata.json").write_text(
        json.dumps({"from_code": from_code, "to_code": to_code, "package_version": "1.4"}), encoding="utf-8"
    )
    (folder / "sentencepiece.model").write_bytes(b"sp")
    (folder / "model" / "model.bin").write_bytes(b"weights")


def test_real_argos_layout_is_recognised_after_install(tmp_path, monkeypatch):
    # Argos 1.9+ installs English → Ukrainian as "en_uk" (not "translate-en_uk-1_4").
    # The app must see it, otherwise the button stays "available" after a successful download.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ARGOS_PACKAGES_DIR", str(tmp_path))
    _write_argos_package(tmp_path / "en_uk", "en", "uk")
    assert translations.is_language_installed("uk") is True
    assert translations.is_language_installed("ru") is False


def test_reverse_direction_package_is_not_counted_as_english_translation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ARGOS_PACKAGES_DIR", str(tmp_path))
    _write_argos_package(tmp_path / "uk_en", "uk", "en")
    assert translations.is_language_installed("uk") is False


def test_install_request_fails_immediately_when_translator_is_missing(tmp_path, monkeypatch):
    state = _state_with_scene(tmp_path)
    monkeypatch.setattr(web_server, "is_language_installed", lambda _code: False)
    monkeypatch.setattr(web_server, "offline_translator_available", lambda: False)
    started = []
    monkeypatch.setattr(web_server.threading, "Thread", lambda *a, **k: started.append(1))
    with pytest.raises(ValueError, match="FlowBatchStudio.exe"):
        state.start_language_install("uk")
    assert started == []  # nothing is started, so the UI never shows a fake "downloading" state
