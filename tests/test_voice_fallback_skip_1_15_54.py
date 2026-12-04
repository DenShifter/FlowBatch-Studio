"""1.15.54: the two other buttons of a held AI Studio group.

«Озвучить здесь» (fallback_local): Chatterbox on this PC voices only that group's scenes; AI Studio gets no request;
the group leaves the hold when the local run finishes, and stays held when it does not.
«Без голоса группы» (skip_render): the group's scenes go to the render without narration; the queue goes on.
"""
import json
import time
from pathlib import Path

import pytest

from flowbatch import telegram_bot, web_server
from flowbatch.telegram_bot import TelegramBot
from flowbatch.web_server import WebState

ROOT = Path(__file__).resolve().parents[1]
CHAT = 555
MASTER = (
    "SCENE 001 | 00:00–00:02 | 2 sec\nPROMPT: First scene.\nNarration: One.\n"
    "SCENE 002 | 00:02–00:04 | 2 sec\nPROMPT: Second scene.\nNarration: Two.\n"
    "SCENE 003 | 00:04–00:06 | 2 sec\nPROMPT: Third scene.\nNarration: Three.\n"
).encode()


def _state(tmp_path, *, language="en", numbers=(1, 2), pending=()):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    group = {
        "batch_id": "b1", "number": numbers[0], "start_number": numbers[0], "end_number": numbers[-1],
        "scene_numbers": list(numbers), "language": language, "voice_name": "Puck",
        "scene_count": len(numbers), "range_label": "001-002", "language_label": language.upper(),
    }
    with state.voice_lock:
        state.voice_status = "error_hold"
        state.voice_current = group
        state.voice_pending = [dict(row) for row in pending]
        state.voice_batches = [{"batch_id": "b1", "status": "error_hold"}] + [
            {"batch_id": row["batch_id"], "status": "pending"} for row in pending
        ]
        state.voice_errors = [{"number": numbers[0], "language": language, "message": "quota",
                               "batch_id": "b1", "scene_numbers": list(numbers), "hold_state": "quota_hold"}]
        state._persist_voice_hold()
    return state


def _pending(batch_id, number):
    return {"batch_id": batch_id, "number": number, "start_number": number, "end_number": number,
            "scene_numbers": [number], "language": "en", "voice_name": "Puck", "scene_count": 1,
            "range_label": f"{number:03d}", "language_label": "EN"}


# ---- skip_render -----------------------------------------------------------------------------

def test_skip_writes_the_scenes_to_the_project_and_clears_the_hold(tmp_path):
    state = _state(tmp_path, pending=[_pending("b2", 3)])
    state.skip_held_voice_group()
    assert state._voice_skipped_numbers("en") == {1, 2}
    assert json.loads((state.project_dir / "voice_skipped.json").read_text(encoding="utf-8")) == {"en": [1, 2]}
    assert state.voice_current is None
    assert state.voice_errors == []
    assert state.voice_status == "running"  # the next group goes on
    assert [row["batch_id"] for row in state.voice_pending] == ["b2"]
    assert any(row["batch_id"] == "b1" and row["status"] == "skipped" for row in state.voice_batches)


def test_skip_of_the_last_group_finishes_the_queue(tmp_path):
    state = _state(tmp_path)
    state.skip_held_voice_group()
    assert state.voice_status == "done"  # nothing errored any more


def test_skip_is_refused_without_a_held_group(tmp_path):
    state = _state(tmp_path)
    state.voice_status = "running"
    with pytest.raises(ValueError):
        state.skip_held_voice_group()
    assert not (state.project_dir / "voice_skipped.json").exists()


def test_skip_keeps_other_languages_in_the_file(tmp_path):
    state = _state(tmp_path)
    (state.project_dir / "voice_skipped.json").write_text(json.dumps({"ru": [7]}), encoding="utf-8")
    state.skip_held_voice_group()
    assert json.loads((state.project_dir / "voice_skipped.json").read_text(encoding="utf-8")) == {"ru": [7], "en": [1, 2]}


def test_skipped_scenes_render_without_narration_and_others_stay(tmp_path):
    state = _state(tmp_path)
    state.skip_held_voice_group()
    from flowbatch.models import SceneSpec
    scenes = [SceneSpec(number=n, prompt="p", narration=f"text {n}") for n in (1, 2, 3)]
    out = WebState._silence_voice_scenes(scenes, state._voice_skipped_numbers("en"))
    assert [scene.narration for scene in out] == ["", "", "text 3"]
    assert scenes[0].narration == "text 1"  # the original list is not changed


def test_silencing_nothing_returns_the_same_scenes():
    from flowbatch.models import SceneSpec
    scenes = [SceneSpec(number=1, prompt="p", narration="x")]
    assert [scene.narration for scene in WebState._silence_voice_scenes(scenes, set())] == ["x"]


# ---- fallback_local -------------------------------------------------------------------------

class _FakeSession:
    def __init__(self, *args, **kwargs):
        self.cancel_event = None
        self.unloaded = False

    def unload(self):
        self.unloaded = True


def _patch_local(monkeypatch, state, started, *, build_items=None):
    monkeypatch.setattr(web_server.chatterbox_engine, "ChatterboxSession", _FakeSession)
    monkeypatch.setattr(state, "_local_default_voice", lambda code: "voice-en")

    def track(code, key, session=None, only_numbers=None):
        # like the real track (1.16.0): the scope is applied before anything is voiced
        items = build_items() if build_items else [(1, "One.", Path("a")), (2, "Two.", Path("b")), (3, "Three.", Path("c"))]
        if only_numbers is not None:
            items = [entry for entry in items if int(entry[0]) in only_numbers]
        return (lambda: (items, "")), (lambda _k: None)

    monkeypatch.setattr(state, "_local_voice_track", track)

    def fake_start_tracks(tracks, close=None):
        started.append((tracks, close))

    monkeypatch.setattr(state.local_voice, "start_tracks", fake_start_tracks)
    monkeypatch.setattr(state, "_finish_local_fallback", lambda *args: None)  # the test calls it directly


def test_fallback_voices_only_the_group_scenes_and_does_not_touch_ai_studio(tmp_path, monkeypatch):
    state = _state(tmp_path, numbers=(1, 2))
    started = []
    _patch_local(monkeypatch, state, started)
    state.fallback_held_voice_group_locally()
    assert len(started) == 1
    (code, key, build_group, _load), = started[0][0]
    assert (code, key) == ("en", "voice-en")
    items, _note = build_group()
    assert [entry[0] for entry in items] == [1, 2]  # scene 3 belongs to another group
    assert state.voice_status == "error_hold"       # AI Studio's hold stays until the local run is done
    assert state.voice_current["batch_id"] == "b1"
    assert state._local_fallback_running() or state._local_fallback_batch == "b1"


def test_fallback_group_leaves_the_hold_when_the_local_run_is_done(tmp_path, monkeypatch):
    state = _state(tmp_path, numbers=(1, 2), pending=[_pending("b2", 3)])
    started = []
    _patch_local(monkeypatch, state, started)
    state.fallback_held_voice_group_locally()
    monkeypatch.setattr(state.local_voice, "running", lambda: False)
    monkeypatch.setattr(state.local_voice, "snapshot", lambda: {"state": "done", "message": "Готово."})
    WebState._finish_local_fallback(state, "b1", [1, 2], "en")  # the real method; _patch_local stubs the instance one
    assert state.voice_current is None
    assert state.voice_errors == []
    assert state.voice_status == "running"
    assert state._voice_task_key(1, "en") in state.voice_completed
    assert state._voice_task_key(2, "en") in state.voice_completed


def test_fallback_that_fails_keeps_the_group_held(tmp_path, monkeypatch):
    state = _state(tmp_path, numbers=(1, 2))
    started = []
    _patch_local(monkeypatch, state, started)
    state.fallback_held_voice_group_locally()
    monkeypatch.setattr(state.local_voice, "snapshot", lambda: {"state": "error", "error": "CUDA out of memory"})
    WebState._finish_local_fallback(state, "b1", [1, 2], "en")
    assert state.voice_current["batch_id"] == "b1"
    assert state.voice_status == "error_hold"
    assert state.voice_errors


def test_fallback_is_refused_for_a_language_chatterbox_cannot_speak(tmp_path):
    state = _state(tmp_path, language="uk")
    with pytest.raises(ValueError, match="не озвучивается на этом компьютере"):
        state.fallback_held_voice_group_locally()
    assert state.voice_current["batch_id"] == "b1"  # nothing was changed


def test_fallback_refuses_while_a_local_run_is_already_going(tmp_path, monkeypatch):
    state = _state(tmp_path)
    monkeypatch.setattr(state.local_voice, "running", lambda: True)
    with pytest.raises(ValueError):
        state.fallback_held_voice_group_locally()


def test_continue_and_retry_refuse_while_the_local_run_owns_the_group(tmp_path):
    state = _state(tmp_path)
    state._local_fallback_batch = "b1"
    state.local_voice.running = lambda: True  # instance attribute shadows the method for this test
    with pytest.raises(ValueError, match="на этом ПК"):
        state.retry_held_voice_scene()


def test_a_finished_fallback_clears_the_guard_flag(tmp_path, monkeypatch):
    state = _state(tmp_path)
    state._local_fallback_batch = "b1"
    monkeypatch.setattr(state.local_voice, "running", lambda: False)
    monkeypatch.setattr(state.local_voice, "snapshot", lambda: {"state": "error", "error": "x"})
    state._finish_local_fallback("b1", [1, 2], "en")
    assert state._local_fallback_batch == ""


# ---- Telegram routing ----------------------------------------------------------------------

class _Api:
    def __init__(self):
        self.answers, self.removed, self.captions = [], [], []

    def answer_callback_query(self, callback_id, text=""):
        self.answers.append((callback_id, text))

    def remove_keyboard(self, chat_id, message_id):
        self.removed.append((chat_id, message_id))

    def edit_message_caption(self, chat_id, message_id, caption):
        self.captions.append((message_id, caption))

    def send_message(self, chat_id, text, reply_markup=None):
        return {"message_id": 1}


class _Controller:
    def __init__(self):
        self.calls = []

    def current_voice_hold_id(self):
        return "H1"

    def telegram_voice_continue(self, hold_id):
        self.calls.append(("continue", hold_id))
        return "c"

    def telegram_voice_retry(self, hold_id):
        self.calls.append(("retry", hold_id))
        return "r"

    def telegram_voice_fallback_local(self, hold_id):
        self.calls.append(("fallback_local", hold_id))
        return "f"

    def telegram_voice_skip(self, hold_id):
        self.calls.append(("skip_render", hold_id))
        return "s"

    def telegram_voice_stop(self, hold_id):
        self.calls.append(("stop", hold_id))
        return "x"


def _callback(data, message_id=7):
    return {"id": "cb1", "data": data,
            "message": {"message_id": message_id, "chat": {"id": CHAT}, "date": int(time.time())}}


@pytest.mark.parametrize("verb", ["continue", "fallback_local", "skip_render", "stop"])
def test_each_hold_button_reaches_its_own_controller_method(verb):
    controller = _Controller()
    api = _Api()
    bot = TelegramBot(controller, api, chat_id=CHAT, pair_code="1")
    bot.dispatch_callback(_callback(f"voice_hold:{verb}:H1"))
    assert controller.calls == [(verb, "H1")]
    assert api.removed == [(CHAT, 7)]


def test_a_stale_fallback_button_is_answered_as_stale_and_does_nothing():
    controller = _Controller()
    api = _Api()
    bot = TelegramBot(controller, api, chat_id=CHAT, pair_code="1")
    bot.dispatch_callback(_callback("voice_hold:fallback_local:OLD"))
    assert api.answers[-1] == ("cb1", "Кнопка устарела")
    assert controller.calls == []


def test_labels_name_the_four_buttons_in_the_message_after_a_press():
    assert telegram_bot.HOLD_LABELS["fallback_local"] == "🖥 Озвучить здесь"
    assert telegram_bot.HOLD_LABELS["skip_render"] == "⏭ Без голоса группы"


def test_telegram_fallback_wrapper_answers_with_the_reason_when_refused(tmp_path):
    state = _state(tmp_path, language="uk")
    text = state.telegram_voice_fallback_local(state.current_voice_hold_id())
    assert "не озвучивается на этом компьютере" in text


def test_telegram_skip_wrapper_returns_a_confirmation(tmp_path):
    state = _state(tmp_path)
    text = state.telegram_voice_skip(state.current_voice_hold_id())
    assert text.startswith("⏭")
    assert state._voice_skipped_numbers("en") == {1, 2}


# ---- the render action: skipped scenes go in without narration ----------------------------

def _render_state(tmp_path, monkeypatch):
    from flowbatch import web_server

    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", MASTER)
    for number in (1, 2, 3):
        state.save_upload("asset", f"images/{number:03d}.png", b"image")
    # voice-over exists for scenes 1 and 3 only; scene 2 is the one that was skipped
    for number in (1, 3):
        state.save_upload("asset", f"{number:03d}.wav", b"RIFF" + b"\0" * 40)
    captured = {}
    monkeypatch.setattr(web_server, "check_ffmpeg", lambda _path: ("ffmpeg-test", "test ffmpeg"))
    monkeypatch.setattr(web_server, "validate_video_encoder", lambda _ffmpeg, _encoder: None)

    def fake_render_project(scenes, output_dir, **options):
        captured["scenes"] = list(scenes)
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        (Path(output_dir) / "final_video.mp4").write_bytes(b"video")
        return {"video": Path(output_dir) / "final_video.mp4"}

    monkeypatch.setattr(web_server, "render_project", fake_render_project)
    state.jobs.start = lambda name, function: captured.update({"job_function": function})
    return state, captured


def _run_render(state, captured):
    state.start_task("render", {"ffmpeg": "ffmpeg-test"})
    captured["job_function"](lambda _text: None, lambda _phase, _value: None, __import__("threading").Event())
    return {scene.number: scene.narration for scene in captured["scenes"]}


def test_render_without_a_skip_keeps_every_narration(tmp_path, monkeypatch):
    state, captured = _render_state(tmp_path, monkeypatch)
    narrations = _run_render(state, captured)
    assert narrations == {1: "One.", 2: "Two.", 3: "Three."}


def test_render_leaves_out_the_narration_of_a_skipped_scene_without_audio(tmp_path, monkeypatch):
    state, captured = _render_state(tmp_path, monkeypatch)
    (state.project_dir / "voice_skipped.json").write_text(json.dumps({"en": [2]}), encoding="utf-8")
    narrations = _run_render(state, captured)
    assert narrations == {1: "One.", 2: "", 3: "Three."}


def test_a_skip_never_drops_audio_that_exists(tmp_path, monkeypatch):
    state, captured = _render_state(tmp_path, monkeypatch)
    (state.project_dir / "voice_skipped.json").write_text(json.dumps({"en": [1, 2]}), encoding="utf-8")
    narrations = _run_render(state, captured)
    assert narrations[1] == "One."  # scene 1 has its audio: the skip does not touch it
    assert narrations[2] == ""
