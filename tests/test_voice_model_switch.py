"""When the chosen TTS model hits its quota, the queue moves the same group to the next unused model
and the AI Studio tab opens that model by itself."""
from pathlib import Path

import pytest

from flowbatch.web_server import WebState

ROOT = Path(__file__).resolve().parents[1]
ORDER = [
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-pro-preview-tts",
    "gemini-2.5-flash-preview-tts",
]


def _running_queue(tmp_path, model=ORDER[0]):
    state = WebState(tmp_path / "workspace")
    state.voice_model = model
    state.voice_models_used = [model]
    state.voice_status = "running"
    state.voice_current = {
        "batch_id": "b1", "number": 1, "start_number": 1, "end_number": 1, "scene_numbers": [1],
        "language": "en", "model": model, "voice_name": "Puck", "scene_count": 1,
        "range_label": "001", "language_label": "EN",
    }
    state.voice_pending = [
        {"batch_id": "b2", "number": 2, "start_number": 2, "end_number": 2, "scene_numbers": [2],
         "language": "en", "model": model, "voice_name": "Puck", "scene_count": 1,
         "range_label": "002", "language_label": "EN"},
    ]
    state.voice_batches = [{"batch_id": "b1", "status": "running"}, {"batch_id": "b2", "status": "pending"}]
    return state


def test_next_model_is_the_next_unused_one_in_list_order(tmp_path):
    state = _running_queue(tmp_path)
    assert state._next_voice_model(ORDER[0]) == ORDER[1]
    state.voice_models_used = [ORDER[0], ORDER[1]]
    assert state._next_voice_model(ORDER[1]) == ORDER[2]


def test_next_model_wraps_around_to_an_unused_earlier_model(tmp_path):
    state = _running_queue(tmp_path, ORDER[4])
    state.voice_models_used = [ORDER[4], ORDER[0], ORDER[1]]
    assert state._next_voice_model(ORDER[4]) == ORDER[2]


def test_quota_moves_the_same_group_to_the_next_model_and_keeps_the_queue_running(tmp_path):
    state = _running_queue(tmp_path)
    result = state._report_voice_batch_result("b1", "quota", language="en", message="Quota limit reached")

    assert result.get("model_switched") is True
    assert state.voice_model == ORDER[1]
    assert state.voice_status == "running"
    assert state.voice_current is None
    # the same group goes first, with the new model; the rest of the queue follows on the same model
    assert state.voice_pending[0]["batch_id"] == "b1"
    assert state.voice_pending[0]["model"] == ORDER[1]
    assert all(item["model"] == ORDER[1] for item in state.voice_pending)
    assert state.voice_models_used == [ORDER[0], ORDER[1]]
    assert state.voice_errors == []  # a quota switch is not an error
    batch = next(row for row in state.voice_batches if row["batch_id"] == "b1")
    assert batch["status"] == "pending"


def test_quota_with_no_model_left_holds_the_group_as_an_error(tmp_path):
    state = _running_queue(tmp_path)
    state.voice_models_used = list(ORDER)
    state.voice_model = ORDER[-1]
    state._report_voice_batch_result("b1", "quota", language="en", message="Quota limit reached")

    assert state.voice_status == "error_hold"
    assert state.voice_current is not None or state.voice_errors  # held, not dropped
    assert state.voice_errors and "удержана" in state.voice_errors[0]["message"]


def test_quota_after_user_stop_does_not_switch_or_restart(tmp_path):
    state = _running_queue(tmp_path)
    state.voice_status = "stopped"
    state._report_voice_batch_result("b1", "quota", language="en", message="Quota limit reached")
    assert state.voice_model == ORDER[0]
    assert state.voice_status != "running"


def test_extension_reports_quota_and_opens_the_queued_model():
    voice = (ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    worker = (ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    assert "function openQueuedModel(" in voice
    assert "location.href = `https://aistudio.google.com/generate-speech?model=" in voice
    assert 'outcome = stopped ? "stopped" : (error.quota ? "quota" : "error")' in voice
    assert "throw refusalError(apiError, model);" in voice
    assert "sameAiStudioModelPage(tab.url, url)" in worker
