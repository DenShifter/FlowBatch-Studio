"""A held AI Studio group: «Продолжить» takes the finished audio without a new request, the bot gets the hold once,
and a screenshot from the extension is saved and forwarded to the paired chat."""
import base64
from pathlib import Path

import pytest

from flowbatch import telegram_bot
from flowbatch.web_server import WebState

ROOT = Path(__file__).resolve().parents[1]
JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg-body"


def _held_group(state, batch_id="en-001-002-001-x"):
    batch = {"batch_id": batch_id, "number": 1, "start_number": 1, "end_number": 2,
             "scene_numbers": [1, 2], "language": "en", "narration": "A.", "scenes": []}
    with state.voice_lock:
        state.voice_status = "error_hold"
        state.voice_current = dict(batch)
        state.voice_batches = [{**state._voice_batch_public(batch, "error_hold")}]
        state.voice_pending = []
        state.voice_errors = [{"number": 1, "language": "en", "message": "Аудио не разделилось", "batch_id": batch_id,
                               "scene_numbers": [1, 2]}]
        state._persist_voice_hold()
    return batch


class RecordingBot:
    def __init__(self):
        self.held = []
        self.photos = []

    def notify_with_buttons(self, text, rows):
        self.held.append((text, rows))

    def send_photo(self, data, filename, caption="", reply_markup=None):
        self.photos.append((data, filename, caption, reply_markup))
        return True


def test_continue_requeues_the_held_group_without_regeneration_flag_reset(tmp_path):
    state = WebState(tmp_path / "workspace")
    _held_group(state)
    state.continue_held_voice_scene()
    assert state.voice_pending[0]["batch_id"] == "en-001-002-001-x"
    assert state.voice_pending[0]["continue_only"] is True
    assert state.voice_status == "queued"


def test_retry_still_regenerates(tmp_path):
    state = WebState(tmp_path / "workspace")
    _held_group(state)
    state.retry_held_voice_scene()
    assert state.voice_pending[0]["continue_only"] is False


def test_hold_is_sent_to_the_bot_once_with_continue_and_retry_buttons(tmp_path):
    state = WebState(tmp_path / "workspace")
    bot = RecordingBot()
    state.telegram = bot
    _held_group(state)
    state._persist_voice_hold()  # repeated saves of the same hold must not spam the chat
    state._persist_voice_hold()
    assert len(bot.held) == 1
    text, rows = bot.held[0]
    assert "Озвучка удержана" in text and "Аудио не разделилось" in text
    hold_id = state.current_voice_hold_id()
    assert len(hold_id) == 32
    assert [button[1] for button in rows[0]] == [f"voice_hold:continue:{hold_id}", f"voice_hold:retry:{hold_id}"]


def test_bot_buttons_drive_continue_and_retry(tmp_path):
    state = WebState(tmp_path / "workspace")
    _held_group(state)
    assert "▶️" in state.telegram_voice_continue()
    assert state.voice_pending[0]["continue_only"] is True
    # With nothing held, the bot answers with the reason instead of crashing.
    assert "Нет удерживаемой группы" in state.telegram_voice_retry()


def test_extension_screenshot_is_saved_and_sent_to_telegram(tmp_path):
    state = WebState(tmp_path / "workspace")
    bot = RecordingBot()
    state.telegram = bot
    image = "data:image/jpeg;base64," + base64.b64encode(JPEG).decode("ascii")
    result = state.receive_extension_screenshot({"image": image})
    assert result["sent_to_telegram"] is True
    assert Path(result["saved"]).read_bytes() == JPEG
    assert bot.photos[0][0] == JPEG and bot.photos[0][1].endswith(".jpg")


def test_screenshot_rejects_unknown_formats(tmp_path):
    state = WebState(tmp_path / "workspace")
    with pytest.raises(ValueError, match="неизвестном формате"):
        state.receive_extension_screenshot({"image": "data:text/plain;base64,AAAA"})


def test_telegram_photo_upload_builds_a_multipart_body(monkeypatch):
    sent = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(request, timeout=0):
        sent["body"] = request.data
        sent["type"] = request.get_header("Content-type")
        return FakeResponse()

    monkeypatch.setattr(telegram_bot.urllib.request, "urlopen", fake_urlopen)
    api = telegram_bot.TelegramApi("123:TOKEN")
    api.send_photo(42, JPEG, "shot.jpg", "подпись")
    assert sent["type"].startswith("multipart/form-data; boundary=flowbatch")
    assert b'name="chat_id"' in sent["body"] and b"\r\n42\r\n" in sent["body"]
    assert b'name="photo"; filename="shot.jpg"' in sent["body"]
    assert JPEG in sent["body"]


def test_extension_and_program_expose_the_continue_path():
    worker = (ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    voice = (ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    ui = (ROOT / "webui" / "index.html").read_text(encoding="utf-8")
    server = (ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")
    assert '"/api/voice/continue"' in worker and '"/api/extension/screenshot"' in worker
    assert "captureVisibleTab" in worker
    assert "item.continue_only ? captureHeldAudio(item) : generateBatch(item)" in voice  # 1.15.54: inside attempt()
    assert "Новый запрос" in voice and "generateBatch(item)" in voice
    assert "continueVoiceCurrent" in ui and "/api/voice/continue" in ui
    assert '"/api/voice/continue"' in server and '"/api/extension/screenshot"' in server
