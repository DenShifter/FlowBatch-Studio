"""Telegram wiring on the real WebState: token, pairing, confirmation rule, /run, /stop, master file, notices."""
import json
import shutil
from pathlib import Path

import pytest

from flowbatch.telegram_bot import TelegramError, format_status
from flowbatch.web_server import PipelineConfigError, WebState

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "master_prompt_example.txt"
TOKEN = "123456:AAHfakeTokenForTestsOnly_abcdef"
VOICE = {"voice_name": "Kore", "direction": "", "model": "gemini-2.5-pro-preview-tts", "translate_to_russian": False}
RENDER = {"width": 1280, "height": 720, "fps": 24, "encoder": "libx264", "threads": 2, "zoom": 0.08, "transition_sec": 0.4}


class StubApi:
    def __init__(self, username="FlowTestBot", fail=None):
        self.username = username
        self.fail = fail
        self.sent = []

    def get_me(self):
        if self.fail:
            raise self.fail
        return {"id": 1, "username": self.username}

    def delete_webhook(self):
        pass

    def get_updates(self, offset, timeout=25):
        import time
        time.sleep(0.05)
        return []

    def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))


@pytest.fixture()
def state(tmp_path):
    instance = WebState(tmp_path / "workspace")
    instance.telegram_api_factory = lambda token: StubApi()
    yield instance
    if instance.telegram is not None:
        instance.telegram.stop()


def _with_master(state):
    state.master_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(EXAMPLE, state.master_path)
    return state


def _read_settings(state):
    return json.loads(state.settings_path.read_text(encoding="utf-8")) if state.settings_path.exists() else {}


def test_token_is_checked_saved_and_never_returned(state):
    status = state.telegram_set_token(TOKEN)
    assert status["configured"] is True and status["username"] == "FlowTestBot"
    assert status["paired"] is False and len(status["pair_code"]) == 6
    assert TOKEN not in json.dumps(status)
    assert status["token_hint"] == "123456…cdef"
    assert _read_settings(state)["telegram"]["token"] == TOKEN
    assert state.telegram is not None and state.telegram.is_running()


def test_wrong_format_and_refused_token_are_rejected_before_saving(state):
    with pytest.raises(ValueError, match="Токен выглядит неверно"):
        state.telegram_set_token("not a token")
    state.telegram_api_factory = lambda token: StubApi(fail=TelegramError("Telegram не принял токен. Скопируйте его из @BotFather целиком."))
    with pytest.raises(ValueError, match="не принял токен"):
        state.telegram_set_token(TOKEN)
    assert "telegram" not in _read_settings(state)


def test_pairing_is_kept_when_the_same_token_is_saved_again(state):
    state.telegram_set_token(TOKEN)
    state._telegram_paired(4242)
    assert state.telegram_status()["paired"] is True
    state.telegram_set_token(TOKEN)
    assert state.telegram_status()["paired"] is True
    state.telegram_set_token("654321:AAHanotherFakeTokenForTests_xyz")
    assert state.telegram_status()["paired"] is False  # a different bot is a different chat


def test_unpair_and_new_code_and_removing_the_token(state):
    state.telegram_set_token(TOKEN)
    state._telegram_paired(4242)
    old_code = state.telegram_status()["pair_code"]
    assert old_code == ""  # paired: the code is not shown any more
    unpaired = state.telegram_unpair()
    assert unpaired["paired"] is False and unpaired["pair_code"]
    code = state.telegram_new_code()["pair_code"]
    assert len(code) == 6 and code.isdigit()
    assert state.telegram.pair_code == code  # the running bot accepts the new code at once
    removed = state.telegram_set_token("")
    assert removed["configured"] is False and state.telegram is None
    assert "token" not in _read_settings(state).get("telegram", {})


def test_start_without_confirmed_voice_plan_is_refused_and_nothing_starts(state, monkeypatch):
    _with_master(state)
    started = []
    monkeypatch.setattr(state.pipeline, "start", lambda options=None: started.append(options) or {})
    with pytest.raises(PipelineConfigError) as info:
        state.pipeline_start_request({"voice": VOICE, "render": RENDER})
    assert info.value.code == "voice_unconfirmed"
    assert started == []


def test_confirmed_voice_plan_is_remembered_for_the_same_settings_only(state, monkeypatch):
    _with_master(state)
    started = []
    monkeypatch.setattr(state.pipeline, "start", lambda options=None: started.append(options) or {"status": "running"})
    state.pipeline_start_request({"voice": VOICE, "render": RENDER, "voice_confirmed": True})
    assert len(started) == 1
    assert _read_settings(state)["auto_settings"]["voice"] == VOICE

    state.pipeline_start_request({"voice": VOICE, "render": RENDER})  # same settings: no question again
    assert len(started) == 2

    changed = dict(VOICE, voice_name="Puck")
    with pytest.raises(PipelineConfigError) as info:
        state.pipeline_start_request({"voice": changed, "render": RENDER})
    assert info.value.code == "voice_unconfirmed"
    assert len(started) == 2


def test_run_needs_saved_settings_and_a_free_pipeline(state, monkeypatch):
    _with_master(state)
    with pytest.raises(ValueError, match="настройки ещё не сохранены"):
        state.telegram_start_saved()
    started = []
    monkeypatch.setattr(state.pipeline, "start", lambda options=None: started.append(options) or {"status": "running"})
    state.pipeline_start_request({"voice": VOICE, "render": RENDER, "voice_confirmed": True})
    state.pipeline.status = "running"
    with pytest.raises(RuntimeError, match="уже работает"):
        state.telegram_start_saved()
    state.pipeline.status = "idle"
    text = state.telegram_start_saved()
    assert text.startswith("🚀 Запускаю")
    assert started[-1] == {"voice": VOICE, "render": RENDER}


def test_stop_stops_pipeline_and_both_queues(state, monkeypatch):
    calls = []
    monkeypatch.setattr(state.pipeline, "stop", lambda: calls.append("pipeline"))
    monkeypatch.setattr(state, "stop_flow_queue", lambda: calls.append("flow") or {})
    monkeypatch.setattr(state, "stop_voice_queue", lambda: calls.append("voice") or {})
    monkeypatch.setattr(state.jobs, "stop", lambda: calls.append("render"))
    assert "не был запущен" in state.telegram_stop()
    assert calls == ["pipeline", "flow", "voice", "render"]  # everything is stopped even when idle
    calls.clear()
    state.pipeline.status = "running"
    assert state.telegram_stop().startswith("⛔ Останавливаю")
    assert calls == ["pipeline", "flow", "voice", "render"]


def test_master_file_from_chat_replaces_the_current_one_only_when_valid(state):
    _with_master(state)
    before = state.master_path.read_bytes()
    with pytest.raises(ValueError, match="не найдено ни одной сцены"):
        state.telegram_upload_master("empty.txt", b"  \n\t \n")
    assert state.master_path.read_bytes() == before

    text = state.telegram_upload_master("new.txt", EXAMPLE.read_bytes())
    assert text.startswith("📎 Мастер-промпт принят ✅") and "Сцен: 2" in text and "без фото: 2" in text
    assert state.master_path.read_bytes() == EXAMPLE.read_bytes()


def test_master_file_is_refused_while_the_pipeline_runs(state):
    _with_master(state)
    state.pipeline.status = "running"
    with pytest.raises(ValueError, match="/stop"):
        state.telegram_upload_master("new.txt", EXAMPLE.read_bytes())


def test_flow_error_is_sent_once_and_the_start_notice_marks_old_errors_as_seen(state):
    state.flow_errors.append({"number": 3, "message": "старая ошибка"})
    assert state.pipeline_notice("images", "start") == "🖼 Фото: отправляю в Flow 0 сцен."
    assert state.pipeline_new_errors("images") == []  # errors from before the step are not repeated

    state.flow_errors.append({"number": 7, "message": "Flow отклонил запрос"})
    assert state.pipeline_new_errors("images") == ["⚠️ Фото, сцена 007: Flow отклонил запрос"]
    assert state.pipeline_new_errors("images") == []
    done = state.pipeline_notice("images", "done")
    assert done == "🖼 Фото: готово 0 из 2\n⚠️ Ошибок 2: сцены 003, 007"


def test_voice_group_error_names_the_scene_range(state):
    state.voice_errors.append({"number": 21, "start_number": 21, "end_number": 30, "language": "en",
                               "batch_id": "b1", "message": "квота AI Studio"})
    assert state.pipeline_new_errors("voice") == ["⚠️ Озвучка EN, сцены 021–030: квота AI Studio"]


def test_render_notice_contains_the_video_path(state):
    state.output_dir.mkdir(parents=True, exist_ok=True)
    (state.output_dir / "final_video.mp4").write_bytes(b"video")
    notice = state.pipeline_notice("render", "done")
    assert str(state.output_dir / "final_video.mp4") in notice


def test_report_and_status_are_plain_facts(state):
    report = state.telegram_report()
    assert {"project", "pipeline", "flow", "voice", "render", "output", "elapsed", "saved"} <= set(report)
    text = format_status(report)
    assert text.startswith("💤 Не запущено") and "🖼 Фото" in text and "🎙 Озвучка" in text
    assert "фотка" not in text.lower()


def test_state_snapshot_carries_telegram_status_without_the_token(state):
    state.telegram_set_token(TOKEN)
    snapshot = state.state_snapshot()
    assert snapshot["telegram"]["configured"] is True
    assert TOKEN not in json.dumps(snapshot, ensure_ascii=False)


def test_run_preview_states_what_will_happen_and_refuses_unconfirmed_voice(state, monkeypatch):
    _with_master(state)
    with pytest.raises(ValueError, match="настройки ещё не сохранены"):
        state.telegram_run_preview()

    monkeypatch.setattr(state.pipeline, "start", lambda options=None: {"status": "running"})
    state.pipeline_start_request({"voice": VOICE, "render": RENDER, "voice_confirmed": True})
    state.pipeline.status = "idle"
    preview = state.telegram_run_preview()
    assert preview.startswith("🚀 Запустить автоматический режим?")
    assert "🖼 Фото: 2 сцен без картинки" in preview
    assert "🎙 Озвучка:" in preview and "Kore" in preview
    assert "🎬 Монтаж: 1280×720 · 24 fps" in preview

    with pytest.raises(ValueError, match="не подтверждён"):
        _changed_voice_preview(state)


def _changed_voice_preview(state):
    settings = _read_settings(state)
    settings["auto_settings"]["voice_signature"] = "другой план"
    state._write_app_settings(settings)
    return state.telegram_run_preview()
