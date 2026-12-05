"""1.15.54: AI Studio requeue and quota_hold, one Telegram poller per process, 409 pause,
the quota alert's picture (extension first, then this PC's screen), and the button press that marks the message."""
import base64
import io
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from flowbatch import telegram_bot, web_server
from flowbatch.telegram_bot import TelegramBot, TelegramError
from flowbatch.web_server import WebState

ROOT = Path(__file__).resolve().parents[1]
CHAT = 555
ALL_MODELS = [model_id for model_id, _, _ in web_server.VOICE_MODELS]


def _group(batch_id="b1", number=1, **extra):
    row = {
        "batch_id": batch_id, "number": number, "start_number": number, "end_number": number,
        "scene_numbers": [number], "language": "en", "model": ALL_MODELS[0], "voice_name": "Puck",
        "scene_count": 1, "range_label": f"{number:03d}", "language_label": "EN",
    }
    row.update(extra)
    return row


def _running(tmp_path, pending=()):
    state = WebState(tmp_path / "workspace")
    state.voice_model = ALL_MODELS[0]
    state.voice_models_used = [ALL_MODELS[0]]
    state.voice_status = "running"
    state.voice_current = _group("b1", 1)
    state.voice_pending = [_group(batch_id, number) for batch_id, number in pending]
    state.voice_batches = [{"batch_id": "b1", "status": "running"}] + [
        {"batch_id": batch_id, "status": "pending"} for batch_id, _ in pending
    ]
    return state


# ---- AI Studio: requeue -------------------------------------------------------------------------

def test_requeue_moves_the_group_to_the_end_and_counts_the_pass(tmp_path):
    state = _running(tmp_path, pending=[("b2", 2)])
    result = state.requeue_voice_batch("b1", "en", "save failed")
    assert result["requeued"] is True and result["requeue_count"] == 1
    assert state.voice_current is None
    assert [row["batch_id"] for row in state.voice_pending] == ["b2", "b1"]
    assert state.voice_pending[-1]["requeue_count"] == 1
    assert state.voice_status == "running"


def test_requeue_of_a_group_that_is_not_current_is_ignored(tmp_path):
    state = _running(tmp_path, pending=[("b2", 2)])
    result = state.requeue_voice_batch("b2", "en", "late")
    assert result["ignored"] is True and result["requeued"] is False
    assert state.voice_current["batch_id"] == "b1"


def test_requeue_without_a_batch_id_is_refused(tmp_path):
    state = _running(tmp_path)
    with pytest.raises(ValueError):
        state.requeue_voice_batch("", "en", "")


def test_three_passes_then_the_group_is_held_as_an_error_not_a_quota(tmp_path):
    state = _running(tmp_path, pending=[("b2", 2)])
    for expected in (1, 2, 3):
        assert state.requeue_voice_batch("b1", "en", "x")["requeue_count"] == expected
        # the group comes back to the front when the extension takes it again
        with state.voice_lock:
            state.voice_current = state.voice_pending.pop(state.voice_pending.index(
                next(row for row in state.voice_pending if row["batch_id"] == "b1")))
            state.voice_batches = [{"batch_id": "b1", "status": "running"}, {"batch_id": "b2", "status": "pending"}]
    result = state.requeue_voice_batch("b1", "en", "still failing")
    assert result["requeued"] is False
    assert state.voice_status == "error_hold"
    assert state.voice_errors[-1]["hold_state"] == "error_hold"
    assert state.voice_current["batch_id"] == "b1"


# ---- AI Studio: quota_hold ----------------------------------------------------------------------

def test_quota_with_no_model_left_is_a_quota_hold_with_one_alert(tmp_path, monkeypatch):
    alerts = []
    monkeypatch.setattr(WebState, "_start_quota_alert", lambda self, batch, ranges, language: alerts.append((batch, language)))
    state = _running(tmp_path)
    state.voice_models_used = list(ALL_MODELS)  # every model has been tried
    state._report_voice_batch_result("b1", "quota", language="en", message="Quota limit reached")
    assert state.voice_status == "error_hold"
    assert state.voice_errors[-1]["hold_state"] == "quota_hold"
    assert alerts == [("b1", "en")]


def test_quota_hold_does_not_send_the_plain_text_hold_message(tmp_path, monkeypatch):
    monkeypatch.setattr(WebState, "_start_quota_alert", lambda self, batch, ranges, language: None)
    sent = []

    class Bot:
        def notify_with_buttons(self, text, rows):
            sent.append(text)

    state = _running(tmp_path)
    state.telegram = Bot()
    state.voice_models_used = list(ALL_MODELS)
    state._report_voice_batch_result("b1", "quota", language="en", message="Quota limit reached")
    assert sent == []


def test_an_ordinary_error_hold_is_still_an_error_hold(tmp_path):
    state = _running(tmp_path)
    state._report_voice_batch_result("b1", "error", language="en", message="split failed")
    assert state.voice_errors[-1]["hold_state"] == "error_hold"


# ---- Telegram: one poller, 409 pause -------------------------------------------------------------

class _Api:
    def __init__(self):
        self.answers = []
        self.removed = []
        self.captions = []
        self.sent_photos = []

    def delete_webhook(self):
        return None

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
        self.stops = []

    def current_voice_hold_id(self):
        return "H1"

    def telegram_voice_continue(self, hold_id):
        return "continued"

    def telegram_voice_stop(self, hold_id):
        self.stops.append(hold_id)
        return "stopped"


def test_telegram_error_carries_the_http_code():
    assert TelegramError("busy", 409).code == 409
    assert TelegramError("plain").code == 0


def test_a_409_pauses_quietly_and_logs_no_error(monkeypatch):
    monkeypatch.setattr(telegram_bot, "POLL_CONFLICT_PAUSE_SECONDS", 0.01)
    api = _Api()
    calls = {"n": 0}
    bot = TelegramBot(_Controller(), api, chat_id=CHAT, pair_code="1")

    def get_updates(offset, timeout=25):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TelegramError("Conflict: terminated by other getUpdates request", 409)
        bot.stop_event.set()
        return []

    api.get_updates = get_updates
    bot._poll_loop()
    assert calls["n"] == 2
    assert bot.last_error == ""


def test_a_new_poller_stops_the_old_one_and_only_one_stays_alive(monkeypatch):
    monkeypatch.setattr(telegram_bot, "POLLER_JOIN_SECONDS", 5.0)

    def make():
        api = _Api()

        def get_updates(offset, timeout=25):
            bot.stop_event.wait(0.01)
            return []

        api.get_updates = get_updates
        bot = TelegramBot(_Controller(), api, chat_id=CHAT, pair_code="1")
        return bot

    first = make()
    first.start()
    second = make()
    second.start()
    assert first.stop_event.is_set()
    assert first.thread is not None and not first.thread.is_alive()
    assert telegram_bot._ACTIVE_POLLER is second
    assert second.thread.is_alive()
    second.stop()
    assert not second.thread.is_alive()
    assert telegram_bot._ACTIVE_POLLER is None


def test_a_stop_does_not_wait_forever(monkeypatch):
    monkeypatch.setattr(telegram_bot, "POLLER_JOIN_SECONDS", 0.2)
    bot = TelegramBot(_Controller(), _Api(), chat_id=CHAT, pair_code="1")
    release = threading.Event()
    bot.thread = threading.Thread(target=release.wait, daemon=True)
    bot.thread.start()
    started = time.monotonic()
    bot.stop()
    assert time.monotonic() - started < 2.0
    release.set()


# ---- Telegram: buttons ----------------------------------------------------------------------------

def _callback(data, message_id=7, photo=False):
    message = {"message_id": message_id, "chat": {"id": CHAT}, "date": int(time.time())}
    if photo:
        message["photo"] = [{"file_id": "x"}]
    return {"id": "cb1", "data": data, "message": message}


def test_stop_button_stops_the_group_and_marks_the_message():
    api = _Api()
    controller = _Controller()
    bot = TelegramBot(controller, api, chat_id=CHAT, pair_code="1")
    bot.dispatch_callback(_callback("voice_hold:stop:H1"))
    assert controller.stops == ["H1"]
    assert api.removed == [(CHAT, 7)]


def test_a_picture_message_gets_the_chosen_label_as_its_caption():
    api = _Api()
    bot = TelegramBot(_Controller(), api, chat_id=CHAT, pair_code="1")
    bot.dispatch_callback(_callback("voice_hold:continue:H1", message_id=9, photo=True))
    assert api.captions == [(9, "Выбрано: ▶️ Продолжить")]
    assert api.removed == [(CHAT, 9)]


def test_a_stale_stop_button_is_answered_as_stale():
    api = _Api()
    controller = _Controller()
    bot = TelegramBot(controller, api, chat_id=CHAT, pair_code="1")
    bot.dispatch_callback(_callback("voice_hold:stop:OLD"))
    assert api.answers[-1] == ("cb1", "Кнопка устарела")
    assert controller.stops == []


def test_the_quota_alert_keyboard_has_the_four_hold_buttons():
    """Spec part 3: continue, fallback_local, skip_render, stop - each carries the hold_id."""
    source = (ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")
    body = source[source.index("def _send_quota_alert"):source.index("def _extension_picture")]
    for verb in ("continue", "fallback_local", "skip_render", "stop"):
        assert f'"voice_hold:{verb}:{{hold_id}}"' in body
    assert "retry" not in body


# ---- Telegram: the picture ------------------------------------------------------------------------

def _png_bytes(width, height, color="red"):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, "PNG")
    return buffer.getvalue()


def test_local_picture_is_a_jpeg_no_wider_than_1920(tmp_path, monkeypatch):
    monkeypatch.setattr(web_server, "grab_local_screen", lambda: Image.new("RGB", (2560, 1440), "blue"))
    state = WebState(tmp_path / "workspace")
    jpeg = state.capture_screen_for_telegram()
    assert jpeg[:2] == b"\xff\xd8"
    picture = Image.open(io.BytesIO(jpeg))
    assert picture.format == "JPEG"
    assert picture.width == 1920 and picture.height == 1080


def test_no_picture_at_all_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(web_server, "grab_local_screen", lambda: None)
    state = WebState(tmp_path / "workspace")
    assert state.capture_screen_for_telegram() is None


def test_extension_picture_is_used_when_it_arrives_in_time(tmp_path, monkeypatch):
    monkeypatch.setattr(web_server, "grab_local_screen", lambda: None)
    state = WebState(tmp_path / "workspace")
    state.extension_seen_at = time.monotonic()
    got = {}
    worker = threading.Thread(target=lambda: got.update(jpeg=state.capture_screen_for_telegram()))
    worker.start()
    for _ in range(200):
        with state.screenshot_lock:
            request_ids = list(state._shot_waiters)
        if request_ids:
            break
        time.sleep(0.01)
    assert request_ids
    data_url = "data:image/png;base64," + base64.b64encode(_png_bytes(640, 360)).decode()
    reply = state.receive_extension_screenshot({"image": data_url, "request_id": request_ids[0]})
    worker.join(5)
    assert reply["for_alert"] is True and reply["sent_to_telegram"] is False
    assert got["jpeg"][:2] == b"\xff\xd8"


def test_a_late_extension_picture_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(web_server, "TELEGRAM_SHOT_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(web_server, "grab_local_screen", lambda: None)
    state = WebState(tmp_path / "workspace")
    state.extension_seen_at = time.monotonic()
    assert state.capture_screen_for_telegram() is None  # the extension did not answer in time
    request_id = state.screenshot_request_id
    data_url = "data:image/png;base64," + base64.b64encode(_png_bytes(64, 64)).decode()
    reply = state.receive_extension_screenshot({"image": data_url, "request_id": request_id})
    assert reply["late"] is True and reply["sent_to_telegram"] is False


# ---- contracts: routes and the extension ----------------------------------------------------------

def test_routes_and_extension_contract_for_requeue_and_retry():
    server = (ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")
    worker = (ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    content = (ROOT / "chrome_extension" / "content.js").read_text(encoding="utf-8")
    voice = (ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    assert '"/api/voice/requeue"' in server and '"/api/flow/requeue"' in server
    assert '"/api/voice/requeue"' in worker and '"FLOW_REQUEUE"' in worker and '"VOICE_REQUEUE"' in worker
    assert "FLOW_RETRY_SECONDS = 60" in content and 'retrying_in_${FLOW_RETRY_SECONDS}s' in content
    assert "VOICE_RETRY_MS = 60000" in voice and '"VOICE_REQUEUE"' in voice
    assert "isQuotaText" in voice and "resource_exhausted" in voice


def test_quota_alert_sends_one_picture_with_the_current_hold_buttons(tmp_path, monkeypatch):
    """End to end: the quota hold -> one photo with a JPEG picture -> buttons carry the current hold_id."""
    monkeypatch.setattr(WebState, "_start_quota_alert", lambda self, batch, ranges, language: None)
    monkeypatch.setattr(web_server, "grab_local_screen", lambda: Image.new("RGB", (800, 600), "green"))
    sent = {}

    class Bot:
        def notify_with_buttons(self, text, rows):
            sent["text"] = text

        def send_photo_with_buttons(self, data, filename, caption, rows):
            sent.update(data=data, filename=filename, caption=caption, rows=rows)
            return 42

    state = _running(tmp_path)
    state.telegram = Bot()
    state.voice_models_used = list(ALL_MODELS)
    state._report_voice_batch_result("b1", "quota", language="en", message="Quota limit reached")
    hold_id = state.current_voice_hold_id()
    assert hold_id
    # the thread is replaced by a direct call here: the alert is built from the state at that moment
    state._send_quota_alert("b1", "001", "en")
    assert sent["data"][:2] == b"\xff\xd8"
    assert sent["filename"].endswith(".jpg")
    assert "Проблема в проекте" in sent["caption"] and "Готово: 0 из 1" in sent["caption"]
    buttons = [button for row in sent["rows"] for _, button in row]
    assert buttons == [
        f"voice_hold:continue:{hold_id}", f"voice_hold:fallback_local:{hold_id}",
        f"voice_hold:skip_render:{hold_id}", f"voice_hold:stop:{hold_id}",
    ]
    assert "text" not in sent  # the picture replaces the plain text message


def test_quota_alert_falls_back_to_text_when_no_picture_can_be_made(tmp_path, monkeypatch):
    monkeypatch.setattr(WebState, "_start_quota_alert", lambda self, batch, ranges, language: None)
    monkeypatch.setattr(web_server, "grab_local_screen", lambda: None)
    sent = {}

    class Bot:
        def notify_with_buttons(self, text, rows):
            sent["text"] = text

        def send_photo_with_buttons(self, data, filename, caption, rows):
            raise AssertionError("no picture, so no photo")

    state = _running(tmp_path)
    state.telegram = Bot()
    state.voice_models_used = list(ALL_MODELS)
    state._report_voice_batch_result("b1", "quota", language="en", message="Quota limit reached")
    state._send_quota_alert("b1", "001", "en")
    assert "Проблема в проекте" in sent["text"]


def test_home_page_names_the_voice_engine_in_use():
    from flowbatch import __version__

    html = (ROOT / "webui" / "index.html").read_text(encoding="utf-8")
    assert "Голос · Chatterbox (ПК)" in html
    assert "Chatterbox озвучит сцены на видеокарте" in html
    assert "function applyVoiceEngineLabels(engine)" in html
    assert "applyVoiceEngineLabels(p.voice_engine)" in html
    assert f"<span>v{__version__}</span>" in html
