"""1.15.50: voice_hold identity, Telegram hold buttons, Chatterbox cancel/unload, HTTP errors, atomic writes."""

import json
import threading
import time

import pytest

from flowbatch import chatterbox_engine, telegram_bot, web_server
from flowbatch.chatterbox_engine import ChatterboxError, ChatterboxSession, ChatterboxVoice
from flowbatch.subtitles import _escape_ass_text
from flowbatch.web_server import ConflictError, WebState, api_error_payload, atomic_write_json

CHAT = 555


def _master(text: str) -> bytes:
    return (
        f"Сцена 01 — 00:00–00:03 (3 сек.)\nNarration excerpt: {text}\n"
        "IMAGE PROMPT — ENGLISH:\nA visual-only prompt.\n"
    ).encode("utf-8")


def _held_item(text: str, batch_id: str = "en-001-001-000-x") -> dict:
    return {
        "batch_id": batch_id, "number": 1, "start_number": 1, "end_number": 1,
        "scene_numbers": [1], "language": "en", "voice_name": "Charon",
        "narration": text, "source_narration": text, "speech_text": text,
        "scenes": [{"number": 1, "narration": text, "source_narration": text, "speech_text": text}],
    }


def _hold(state: WebState, item: dict) -> None:
    with state.voice_lock:
        state.voice_status = "error_hold"
        state.voice_current = dict(item)
        state.voice_pending = []
        state.voice_errors = [{"number": 1, "language": "en", "message": "Аудио не разделилось",
                               "batch_id": item["batch_id"], "scene_numbers": [1]}]
        state._persist_voice_hold()


# ---- atomic I/O and error payloads ------------------------------------------------------------

def test_atomic_write_json_replaces_the_file_and_leaves_no_temporary_files(tmp_path):
    target = tmp_path / "settings.json"
    atomic_write_json(target, {"a": 1})
    atomic_write_json(target, {"a": 2, "name": "проект"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 2, "name": "проект"}
    assert [item.name for item in tmp_path.iterdir()] == ["settings.json"]


def test_api_error_payload_uses_real_status_codes():
    assert api_error_payload(ConflictError("занято")) == (409, {"ok": False, "error": "занято", "code": "conflict"})
    assert api_error_payload(ValueError("плохо"))[0] == 400
    assert api_error_payload(KeyError("x"))[0] == 400
    assert api_error_payload(RuntimeError("очередь"))[0] == 400
    status, payload = api_error_payload(ZeroDivisionError("boom"))
    assert status == 500 and payload["ok"] is False and payload["error"] == "boom"


def test_conflict_is_still_a_runtime_error_for_older_callers():
    assert isinstance(ConflictError("x"), RuntimeError)


def test_json_body_must_be_an_object():
    class Handler(web_server.FlowBatchHandler):
        def __init__(self):  # bypass the socket setup; only _read_json is exercised
            pass

    handler = Handler()
    handler.headers = {"Content-Length": "2"}
    import io

    handler.rfile = io.BytesIO(b"[]")
    with pytest.raises(ValueError, match="JSON-объект"):
        handler._read_json()


# ---- 409 while a job runs -----------------------------------------------------------------------

def test_project_switch_is_refused_with_409_while_a_job_runs(tmp_path):
    state = WebState(tmp_path / "workspace")
    with state.jobs.lock:
        state.jobs.current["running"] = True
    with pytest.raises(ConflictError) as refused:
        state.open_project("any-slug")
    assert refused.value.status == 409


def test_job_start_is_idempotent_for_the_same_task_and_refuses_a_different_one(tmp_path):
    jobs = web_server.JobManager()
    release = threading.Event()

    def task(log, progress, cancel):
        release.wait(5)
        return {}

    jobs.start("render", task)
    jobs.start("render", task)  # same task again: no error, nothing changes
    with pytest.raises(RuntimeError):
        jobs.start("voice", task)
    assert jobs.is_running()
    release.set()
    deadline = time.time() + 5
    while jobs.is_running() and time.time() < deadline:
        time.sleep(0.02)
    assert not jobs.is_running()


# ---- content-addressed voice_hold ----------------------------------------------------------------

def test_hold_content_hash_changes_with_text_and_scene_list_only():
    rows = [{"number": 1, "source_narration": "A."}, {"number": 2, "source_narration": "B."}]
    base = web_server.voice_hold_content_hash(rows, "Charon", "en")
    assert base == web_server.voice_hold_content_hash(rows, "Charon", "en")
    assert base != web_server.voice_hold_content_hash([rows[0]], "Charon", "en")
    edited = [rows[0], {"number": 2, "source_narration": "B edited."}]
    assert base != web_server.voice_hold_content_hash(edited, "Charon", "en")
    # a translation is not part of the identity: only the source text is
    translated = [{**rows[0], "narration": "Переведено."}, rows[1]]
    assert base == web_server.voice_hold_content_hash(translated, "Charon", "en")


def test_saved_hold_survives_a_restart_when_the_project_is_unchanged(tmp_path):
    workspace = tmp_path / "workspace"
    state = WebState(workspace)
    state.save_upload("master", "master.txt", _master("A line that stays."))
    _hold(state, _held_item("A line that stays."))
    hold_id = state.current_voice_hold_id()
    assert len(hold_id) == 32

    restored = WebState(workspace)
    assert restored.voice_current is not None
    assert restored.current_voice_hold_id() == hold_id


def test_hold_is_dropped_when_the_scene_text_changes_after_a_restart(tmp_path):
    workspace = tmp_path / "workspace"
    state = WebState(workspace)
    state.save_upload("master", "master.txt", _master("Original line."))
    _hold(state, _held_item("Original line."))

    state.save_upload("master", "master.txt", _master("Edited line."))  # the user rewrote the scene
    restored = WebState(workspace)
    assert restored.voice_current is None
    assert not restored.voice_hold_path.exists()
    assert any("сброшена" in row["message"] for row in restored.jobs.logs)


def _two_scene_master(second_present: bool) -> bytes:
    text = (
        "Сцена 01 — 00:00–00:03 (3 сек.)\nNarration excerpt: First line.\nIMAGE PROMPT — ENGLISH:\nV.\n"
    )
    if second_present:
        text += "Сцена 02 — 00:03–00:06 (3 сек.)\nNarration excerpt: Second line.\nIMAGE PROMPT — ENGLISH:\nV.\n"
    return text.encode("utf-8")


def test_hold_is_dropped_when_a_held_scene_disappears_from_the_project(tmp_path):
    workspace = tmp_path / "workspace"
    state = WebState(workspace)
    state.save_upload("master", "master.txt", _two_scene_master(True))
    item = _held_item("First line.")
    item["scene_numbers"] = [1, 2]
    item["scenes"] = [
        {"number": 1, "narration": "First line.", "source_narration": "First line.", "speech_text": "First line."},
        {"number": 2, "narration": "Second line.", "source_narration": "Second line.", "speech_text": "Second line."},
    ]
    _hold(state, item)
    assert WebState(workspace).voice_current is not None  # unchanged project keeps the hold

    state.save_upload("master", "master.txt", _two_scene_master(False))  # scene 2 was removed
    restored = WebState(workspace)
    assert restored.voice_current is None
    assert any("удалена" in row["message"] for row in restored.jobs.logs)


# ---- Telegram hold buttons ----------------------------------------------------------------------

class _FakeApi:
    def __init__(self):
        self.answers = []
        self.removed = []

    def answer_callback_query(self, callback_id, text=""):
        self.answers.append((callback_id, text))

    def remove_keyboard(self, chat_id, message_id):
        self.removed.append((chat_id, message_id))

    def send_message(self, chat_id, text, reply_markup=None):
        return {"message_id": 1}


def _bot(controller, api):
    bot = telegram_bot.TelegramBot(controller, api, chat_id=CHAT, pair_code="123456", on_pair=lambda chat: None)
    return bot


def _callback(data, message_id=7):
    return {"id": "cb1", "data": data,
            "message": {"message_id": message_id, "chat": {"id": CHAT}, "date": int(time.time())}}


def test_old_hold_button_is_answered_stale_and_its_keyboard_removed(tmp_path):
    state = WebState(tmp_path / "workspace")
    _hold(state, _held_item("Line."))
    api = _FakeApi()
    bot = _bot(state, api)
    bot.dispatch_callback(_callback("voice_hold:continue:" + "0" * 32))
    assert api.answers[-1] == ("cb1", "Кнопка устарела")
    assert api.removed == [(CHAT, 7)]


def test_pre_hold_id_button_is_treated_as_stale(tmp_path):
    state = WebState(tmp_path / "workspace")
    _hold(state, _held_item("Line."))
    api = _FakeApi()
    bot = _bot(state, api)
    bot.dispatch_callback(_callback("voice_continue:"))
    assert api.answers[-1] == ("cb1", "Кнопка устарела")
    assert state.voice_status == "error_hold"  # nothing was resumed


def test_current_hold_button_resumes_the_held_group(tmp_path):
    state = WebState(tmp_path / "workspace")
    _hold(state, _held_item("Line."))
    api = _FakeApi()
    bot = _bot(state, api)
    bot.dispatch_callback(_callback(f"voice_hold:continue:{state.current_voice_hold_id()}"))
    assert api.answers[-1] == ("cb1", "")
    # 1.15.54: after a press the buttons go away (the caption is changed for pictures only)
    assert api.removed == [(CHAT, 7)]
    assert state.voice_status == "queued"


def test_a_second_hold_of_the_same_group_gets_a_new_id(tmp_path):
    state = WebState(tmp_path / "workspace")
    _hold(state, _held_item("Line."))
    first = state.current_voice_hold_id()
    with state.voice_lock:
        state.voice_status = "running"
        state._persist_voice_hold()
    _hold(state, _held_item("Line."))
    assert state.current_voice_hold_id() != first


def test_controller_refuses_a_stale_hold_id_even_when_called_directly(tmp_path):
    state = WebState(tmp_path / "workspace")
    _hold(state, _held_item("Line."))
    assert state.telegram_voice_retry("0" * 32) == web_server.STALE_VOICE_BUTTON_TEXT
    assert state.voice_status == "error_hold"


# ---- Chatterbox: cancel before each scene, release on finish -------------------------------------

class _FakeWorker:
    def __init__(self):
        self.synth_calls = []
        self.closed = False

    def synth(self, text, language, reference, target):
        self.synth_calls.append(text)
        return 1.0

    def close(self):
        self.closed = True


def test_cancelled_run_does_not_send_the_next_scene_to_the_model(tmp_path):
    worker = _FakeWorker()
    cancel = threading.Event()
    voice = ChatterboxVoice(worker, "en", tmp_path / "ref.wav", owned=False, cancel_event=cancel)
    assert voice.synthesize("First.", tmp_path / "1.wav") == 1.0
    cancel.set()
    with pytest.raises(ChatterboxError):
        voice.synthesize("Second.", tmp_path / "2.wav")
    assert worker.synth_calls == ["First."]


def test_session_passes_its_cancel_flag_to_every_voice(tmp_path):
    session = ChatterboxSession(tmp_path)
    session.worker = _FakeWorker()
    session.cancel_event = threading.Event()
    voice = session.voice("en", tmp_path / "ref.wav")
    assert voice.cancel_event is session.cancel_event


def test_unload_stops_the_worker_and_drops_the_references(tmp_path):
    session = ChatterboxSession(tmp_path)
    worker = _FakeWorker()
    session.worker = worker
    session._stress_ready = True
    session.unload()
    assert worker.closed is True
    assert session.worker is None and session._stress_ready is False
    session.unload()  # calling it twice is harmless


# ---- subtitles: braces in scene text are escaped, karaoke tags are untouched ----------------------

def test_braces_in_scene_text_are_escaped_for_ass():
    assert _escape_ass_text("{x}") == "\\{x\\}"
    assert _escape_ass_text("a\\b") == "a\\\\b"


# ---- translation cache and settings writes are atomic (format unchanged) --------------------------

def test_voice_hold_file_is_written_atomically(tmp_path):
    state = WebState(tmp_path / "workspace")
    _hold(state, _held_item("Line."))
    leftovers = [item.name for item in state.voice_hold_path.parent.iterdir() if item.name.endswith(".tmp")]
    assert leftovers == []
    assert json.loads(state.voice_hold_path.read_text(encoding="utf-8"))["current"]["hold_id"]
