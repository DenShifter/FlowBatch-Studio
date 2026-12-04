"""Automatic mode with Chatterbox on this computer (1.15.43).

No model is loaded here: the install check is replaced, so these tests cover the plan, the refusals
and the routing. The AI Studio path is covered by test_auto_pipeline_wiring.py.
"""
import pytest

from flowbatch import chatterbox_engine
from flowbatch.web_server import WebState, _voice_is_local

MASTER = (
    "Сцена 001 — 00:00–00:02 (2 сек.)\nNarration excerpt: Hello there.\nIMAGE PROMPT — ENGLISH:\nVisual-only."
).encode("utf-8")
RENDER = {"fps": 30, "encoder": "libx264"}


def _state(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    return state


def test_voice_engine_is_local_only_when_asked():
    assert _voice_is_local({"engine": "local"}) is True
    assert _voice_is_local({"engine": "ai"}) is False
    assert _voice_is_local({"voice_name": "Kore"}) is False  # old settings have no engine: AI Studio, as before


def test_local_plan_needs_no_gemini_voice_but_needs_chatterbox(tmp_path):
    state = _state(tmp_path)
    with pytest.raises(ValueError, match="Сначала установите Chatterbox"):
        state.pipeline_plan({"voice": {"engine": "local", "languages": ["en"]}, "render": RENDER})


def test_local_plan_skips_a_language_chatterbox_cannot_speak_and_warns(tmp_path, monkeypatch):
    """1.15.54: an unsupported language is logged and skipped; it does not stop the automatic run."""
    state = _state(tmp_path)
    monkeypatch.setattr(chatterbox_engine, "installed", lambda workspace: True)
    plan = state._local_auto_plan({"languages": ["uk"]})
    assert plan["tracks"] == 0 and plan["languages"] == []
    assert any("не озвучивается на этом компьютере" in warning for warning in plan["warnings"])


def test_local_plan_refuses_a_language_without_a_voice_profile(tmp_path, monkeypatch):
    state = _state(tmp_path)
    monkeypatch.setattr(chatterbox_engine, "installed", lambda workspace: True)
    with pytest.raises(ValueError, match="нет голоса"):
        state.pipeline_plan({"voice": {"engine": "local", "languages": ["en"]}, "render": RENDER})


def test_ai_plan_still_asks_for_a_gemini_voice(tmp_path):
    state = _state(tmp_path)
    with pytest.raises(ValueError, match="Gemini TTS"):
        state.pipeline_plan({"voice": {"languages": ["en"]}, "render": RENDER})


def test_no_local_run_when_nothing_is_missing(tmp_path, monkeypatch):
    state = _state(tmp_path)
    monkeypatch.setattr(chatterbox_engine, "installed", lambda workspace: True)
    state.save_upload("asset", "audio_ai_studio/001.wav", b"existing english audio")
    plan = state._local_auto_plan({"languages": ["en"]})
    assert plan["tracks"] == 0
    assert state._start_local_auto({"engine": "local", "languages": ["en"]}) is False
    assert state._local_auto is None
