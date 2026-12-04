"""Checks the real WebState controller (not a fake) so key names between layers cannot drift apart."""
import shutil
from pathlib import Path

import pytest

from flowbatch.web_server import WebState

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "master_prompt_example.txt"
VOICE = {"voice_name": "Kore", "direction": "", "model": "gemini-2.5-pro-preview-tts", "translate_to_russian": False}
RENDER = {"width": 1280, "height": 720, "fps": 24, "encoder": "libx264", "threads": 2, "zoom": 0.08, "transition_sec": 0.4}


def _state_with_master(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.master_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(EXAMPLE, state.master_path)
    return state


def test_pipeline_plan_reads_the_real_voice_plan_and_reports_needs(tmp_path):
    state = _state_with_master(tmp_path)
    plan = state.pipeline_plan({"voice": VOICE, "render": RENDER})
    assert plan["needs_voice"] is True  # the example master has narration for its scenes
    assert plan["needs_images"] is True  # there are no photos yet
    assert plan["project_slug"] == state.current_slug


def test_pipeline_plan_rejects_missing_voice_before_anything_starts(tmp_path):
    state = _state_with_master(tmp_path)
    with pytest.raises(ValueError, match="голос"):
        state.pipeline_plan({"voice": {"direction": ""}, "render": RENDER})


def test_pipeline_surface_urls_point_to_the_right_tabs(tmp_path):
    state = WebState(tmp_path / "workspace")
    assert state.pipeline_surface_url("flow", {}) == "https://flow.google.com/"
    assert state.pipeline_surface_url("aistudio", {"voice": {"model": "gemini 2.5"}}) == \
        "https://aistudio.google.com/generate-speech?model=gemini%202.5"
    assert state.pipeline_surface_url("program", {}) == ""


def _every_scene_has_english_audio(state):
    from flowbatch.prompt_parser import load_master_prompt
    _, scenes = load_master_prompt(state.master_path)
    folder = state.assets_dir / "audio_ai_studio"
    folder.mkdir(parents=True, exist_ok=True)
    for scene in scenes:
        if scene.narration.strip():
            (folder / f"{scene.number:03d}.wav").write_bytes(b"RIFF" + bytes(40))
    return scenes


def test_pipeline_plan_does_not_fail_after_voice_is_complete(tmp_path):
    # Regression: the automatic mode re-plans after the voice step. Once every track exists the plan
    # must report "nothing to do", not raise "уже есть аудио; нечего добавлять" (that was shown as an error).
    state = _state_with_master(tmp_path)
    _every_scene_has_english_audio(state)
    plan = state.pipeline_plan({"voice": VOICE, "render": RENDER})
    assert plan["needs_voice"] is False
    assert plan["voice_tracks"] == 0


def test_pipeline_start_voice_reports_nothing_to_queue_without_raising(tmp_path):
    state = _state_with_master(tmp_path)
    _every_scene_has_english_audio(state)
    assert state.pipeline_start_voice(VOICE) is False
    assert state.voice_status not in {"queued", "running"}


def test_pipeline_start_voice_queues_when_a_track_is_missing(tmp_path):
    state = _state_with_master(tmp_path)
    assert state.pipeline_plan({"voice": VOICE, "render": RENDER})["needs_voice"] is True
    assert state.pipeline_start_voice(VOICE) is True
    assert state.voice_status in {"queued", "running"}


def test_manual_voice_start_still_explains_when_nothing_is_missing(tmp_path):
    state = _state_with_master(tmp_path)
    _every_scene_has_english_audio(state)
    import pytest as _pytest
    with _pytest.raises(ValueError, match="нечего добавлять"):
        state.start_voice_queue(dict(VOICE))
