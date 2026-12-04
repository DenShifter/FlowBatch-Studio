"""1.16.0: «Озвучить здесь» translates and voices only the held group; the Voice tab can return skipped scenes to the queue."""
import json
from pathlib import Path

import pytest

from flowbatch import web_server
from flowbatch.web_server import WebState

MASTER = (
    "SCENE 001 | 00:00–00:02 | 2 sec\nPROMPT: First scene.\nNarration: One.\n"
    "SCENE 002 | 00:02–00:04 | 2 sec\nPROMPT: Second scene.\nNarration: Two.\n"
    "SCENE 003 | 00:04–00:06 | 2 sec\nPROMPT: Third scene.\nNarration: Three.\n"
    "SCENE 004 | 00:06–00:08 | 2 sec\nPROMPT: Fourth scene.\nNarration: Four.\n"
).encode()


class _Store:
    def reference_path(self, key):
        return Path("ref.wav")


def _state(tmp_path, numbers=(1, 2)):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    # scene 1 already has its Russian audio; the held group is 1–2
    ru = state.assets_dir / "audio_ai_studio" / "ru"
    ru.mkdir(parents=True, exist_ok=True)
    (ru / "001.wav").write_bytes(b"RIFF" + b"\0" * 40)
    with state.voice_lock:
        state.voice_status = "error_hold"
        state.voice_current = {
            "batch_id": "b1", "number": numbers[0], "start_number": numbers[0], "end_number": numbers[-1],
            "scene_numbers": list(numbers), "language": "ru", "voice_name": "Puck", "scene_count": len(numbers),
            "range_label": "001-002", "language_label": "RU",
        }
        state._persist_voice_hold()
    return state


# ---- translation scope ----------------------------------------------------------------------

def test_track_translates_only_the_scoped_scenes_that_lack_audio(tmp_path, monkeypatch):
    state = _state(tmp_path)
    seen = {}

    def fake_translate(scenes, language):
        seen["scenes"] = [scene.number for scene in scenes]
        return {scene.number: f"RU {scene.number}" for scene in scenes}

    monkeypatch.setattr(state, "_ensure_translated_narrations", lambda scenes, code: fake_translate(scenes, code))
    monkeypatch.setattr(state, "_local_voice_problem", lambda code, key: "")
    monkeypatch.setattr(state, "chatterbox_store", lambda: _Store())
    build, _load = state._local_voice_track("ru", "voice", None, only_numbers={1, 2})
    items, _note = build()
    assert seen["scenes"] == [2]  # scene 1 has audio already, scenes 3–4 belong to other groups
    assert [entry[0] for entry in items] == [2]
    assert items[0][1] == "RU 2"


def test_track_without_a_scope_still_covers_the_whole_language(tmp_path, monkeypatch):
    state = _state(tmp_path)
    seen = {}
    monkeypatch.setattr(state, "_ensure_translated_narrations",
                        lambda scenes, code: (seen.setdefault("scenes", [s.number for s in scenes]), {s.number: "x" for s in scenes})[1])
    monkeypatch.setattr(state, "_local_voice_problem", lambda code, key: "")
    monkeypatch.setattr(state, "chatterbox_store", lambda: _Store())
    build, _load = state._local_voice_track("ru", "voice", None)
    build()
    assert seen["scenes"] == [2, 3, 4]


def test_fallback_passes_the_group_scope_to_the_track(tmp_path, monkeypatch):
    state = _state(tmp_path)
    captured = {}

    def fake_track(code, key, session=None, only_numbers=None):
        captured["only"] = set(only_numbers) if only_numbers is not None else None
        return (lambda: ([], ""), lambda _k: None)

    class _Session:
        cancel_event = None

        def __init__(self, *args, **kwargs):
            pass

        def unload(self):
            pass

    monkeypatch.setattr(web_server.chatterbox_engine, "ChatterboxSession", _Session)
    monkeypatch.setattr(state, "_local_default_voice", lambda code: "voice")
    monkeypatch.setattr(state, "_local_voice_track", fake_track)
    monkeypatch.setattr(state.local_voice, "start_tracks", lambda tracks, close=None: None)
    monkeypatch.setattr(state, "_finish_local_fallback", lambda *args: None)
    state.fallback_held_voice_group_locally()
    assert captured["only"] == {1, 2}


# ---- clearing skipped scenes ----------------------------------------------------------------

def test_snapshot_reports_the_skipped_scenes(tmp_path):
    state = _state(tmp_path)
    (state.project_dir / "voice_skipped.json").write_text(json.dumps({"ru": [2, 2, 3], "en": []}), encoding="utf-8")
    assert state.voice_queue_snapshot()["skipped_scenes"] == {"ru": [2, 3]}


def test_snapshot_has_no_skipped_scenes_without_a_file(tmp_path):
    state = _state(tmp_path)
    assert state.voice_queue_snapshot()["skipped_scenes"] == {}


def test_clear_removes_the_skip_file_and_scenes_are_planned_again(tmp_path):
    state = _state(tmp_path)
    path = state.project_dir / "voice_skipped.json"
    path.write_text(json.dumps({"ru": [2]}), encoding="utf-8")
    snapshot = state.clear_voice_skipped()
    assert not path.exists()
    assert snapshot["skipped_scenes"] == {}
    assert state._voice_skipped_numbers("ru") == set()


def test_clear_keeps_a_held_group_held(tmp_path):
    state = _state(tmp_path)
    (state.project_dir / "voice_skipped.json").write_text(json.dumps({"ru": [4]}), encoding="utf-8")
    state.clear_voice_skipped()
    assert state.voice_status == "error_hold"
    assert state.voice_current["batch_id"] == "b1"


def test_clear_is_refused_while_a_local_run_owns_the_group(tmp_path, monkeypatch):
    state = _state(tmp_path)
    (state.project_dir / "voice_skipped.json").write_text(json.dumps({"ru": [2]}), encoding="utf-8")
    state._local_fallback_batch = "b1"
    monkeypatch.setattr(state.local_voice, "running", lambda: True)
    with pytest.raises(ValueError):
        state.clear_voice_skipped()
    assert (state.project_dir / "voice_skipped.json").exists()


def test_route_for_clear_exists_and_is_posted():
    source = (Path(__file__).resolve().parents[1] / "flowbatch" / "web_server.py").read_text(encoding="utf-8")
    assert '"/api/voice/skipped/clear"' in source and "clear_voice_skipped()" in source
