"""A stopped Flow queue must not lock the project; a live queue still must."""
from __future__ import annotations

import pytest

from flowbatch.web_server import WebState
from test_web_server import _seed_two_scene_generated_media


def test_stopped_queue_with_stale_scene_does_not_block_delete_or_project_create(tmp_path):
    state = WebState(tmp_path / "workspace")
    _seed_two_scene_generated_media(state)
    with state.flow_lock:
        state.flow_status = "stopped"
        state.flow_current = {"number": 2, "prompt": "stale"}
        state.flow_pending = []

    # Per-scene deletion works even though the stale scene is still in memory.
    result = state.delete_generated_media("images", 1)
    assert result["deleted"] >= 1
    assert not (state.assets_dir / "images_flow" / "001.png").exists()

    # Creating a project is no longer blocked by the stopped queue.
    created = state.create_project("Легион тест")
    assert created["name"] == "Легион тест"
    assert state.flow_current is None or state.flow_status == "idle"


def test_per_scene_delete_does_not_reset_a_running_queue_for_other_scenes(tmp_path):
    state = WebState(tmp_path / "workspace")
    _seed_two_scene_generated_media(state)
    with state.flow_lock:
        state.flow_status = "running"
        state.flow_current = {"number": 2, "prompt": "active"}
        state.flow_pending = [{"number": 3, "prompt": "later"}]
    state.delete_generated_media("images", 1)
    assert state.flow_status == "running"
    assert state.flow_current == {"number": 2, "prompt": "active"}
    assert [item["number"] for item in state.flow_pending] == [3]


def test_scene_in_flight_still_blocks_its_own_deletion(tmp_path):
    state = WebState(tmp_path / "workspace")
    _seed_two_scene_generated_media(state)
    with state.flow_lock:
        state.flow_status = "running"
        state.flow_current = {"number": 2, "prompt": "active"}
    with pytest.raises(RuntimeError, match="очередь Flow"):
        state.delete_generated_media("images", 2)
    assert (state.assets_dir / "images_flow" / "002.webp").is_file()


def test_project_switch_resets_timers(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.flow_timer.observe("running", 5, 10, run_key="old", now=0.0)
    state.flow_timer.observe("running", 6, 10, run_key="old", now=10.0)
    assert state.flow_timer.snapshot(now=20.0)["elapsed_ms"] > 0
    state.create_project("Новый таймер")
    snapshot = state.flow_timer.snapshot(now=30.0)
    assert snapshot["done"] == 0
    assert snapshot["elapsed_ms"] == 0


def _seed_voice_scenes(state, numbers):
    folder = state.assets_dir / "audio_ai_studio"
    folder.mkdir(parents=True, exist_ok=True)
    for number in numbers:
        (folder / f"{number:03d}.wav").write_bytes(b"RIFF" + bytes(40))


def test_running_voice_queue_locks_only_the_scene_it_is_working_on(tmp_path):
    state = WebState(tmp_path / "workspace")
    _seed_voice_scenes(state, [1, 2, 3, 4])
    with state.voice_lock:
        state.voice_status = "running"
        state.voice_current = {"number": 3, "start_number": 3, "end_number": 4, "scene_numbers": [3, 4],
                               "batch_id": "en-003-004", "language": "en"}
        state.voice_pending = []
    # Scenes that are already finished can be removed while the queue keeps working.
    result = state.delete_generated_media("audio", 1)
    assert result["deleted"] >= 1
    assert not (state.assets_dir / "audio_ai_studio" / "001.wav").exists()
    assert state.voice_status == "running"
    # The scene AI Studio is writing right now is still protected.
    with pytest.raises(RuntimeError, match="в работе в AI Studio"):
        state.delete_generated_media("audio", 3)
    assert (state.assets_dir / "audio_ai_studio" / "003.wav").is_file()
    # Deleting everything still needs the queue to be stopped.
    with pytest.raises(RuntimeError, match="Остановите очередь AI Studio"):
        state.delete_generated_media("audio")


def test_stopped_voice_queue_does_not_lock_any_scene(tmp_path):
    state = WebState(tmp_path / "workspace")
    _seed_voice_scenes(state, [1, 2])
    with state.voice_lock:
        state.voice_status = "stopped"
        state.voice_current = {"number": 2, "scene_numbers": [2], "batch_id": "en-002", "language": "en"}
    state.delete_generated_media("audio", 2)
    assert not (state.assets_dir / "audio_ai_studio" / "002.wav").exists()
