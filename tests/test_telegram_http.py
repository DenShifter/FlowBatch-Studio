"""The real TelegramApi and TelegramBot against a local fake of the Telegram Bot API over HTTP."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from flowbatch.telegram_bot import TelegramApi, TelegramBot, TelegramError

TOKEN = "123456:AAHfakeTokenForTestsOnly_abcdef"
WRONG = "000000:BADTokenForTestsOnly_zzzzzzzz"
DOC_BYTES = b"Scene 001\nHello there.\n"


class FakeTelegram:
    def __init__(self):
        self.updates = []
        self.sent = []
        self.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.fail_next_updates = False
        self.edits = []
        self.answers = []

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, status, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == f"/file/bot{TOKEN}/documents/file_1.txt":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(DOC_BYTES)))
                    self.end_headers()
                    self.wfile.write(DOC_BYTES)
                    return
                self._json(404, {"ok": False, "description": "Not Found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                params = json.loads(self.rfile.read(length) or b"{}")
                prefix = f"/bot{TOKEN}/"
                if not self.path.startswith(prefix):
                    self._json(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
                    return
                method = self.path[len(prefix):]
                fake.requests.append(method)
                if method == "getMe":
                    self._json(200, {"ok": True, "result": {"id": 1, "is_bot": True, "username": "FlowTestBot"}})
                elif method == "deleteWebhook":
                    self._json(200, {"ok": True, "result": True})
                elif method == "getUpdates":
                    if fake.fail_next_updates:
                        fake.fail_next_updates = False
                        self._json(503, {"ok": False, "description": "Service Unavailable"})
                        return
                    if fake.updates:
                        batch, fake.updates = fake.updates, []
                    else:
                        time.sleep(0.05)
                        batch = []
                    self._json(200, {"ok": True, "result": batch})
                elif method == "sendMessage":
                    fake.sent.append(params)
                    self._json(200, {"ok": True, "result": {"message_id": len(fake.sent)}})
                elif method == "editMessageText":
                    fake.edits.append(params)
                    self._json(200, {"ok": True, "result": True})
                elif method == "answerCallbackQuery":
                    fake.answers.append(params)
                    self._json(200, {"ok": True, "result": True})
                elif method == "getFile":
                    self._json(200, {"ok": True, "result": {"file_id": params["file_id"], "file_path": "documents/file_1.txt"}})
                else:
                    self._json(404, {"ok": False, "description": "Not Found"})

        return Handler


@pytest.fixture()
def fake():
    server = FakeTelegram()
    yield server
    server.close()


class Controller:
    def __init__(self):
        self.uploads = []
        self.runs = 0

    def telegram_report(self):
        return {
            "project": "Demo",
            "pipeline": {"status": "idle", "step": None, "steps": {}, "message": "", "hint": "", "started_at": None},
            "flow": {"done": 0, "total": 0, "pending": 0, "errors": []},
            "voice": {"done": 0, "total": 0, "errors": 0, "current": "", "language": ""},
            "render": {"running": False, "status": "idle", "progress": 0, "phase": "", "error": ""},
            "output": "", "elapsed": None, "saved": False,
        }

    def telegram_run_preview(self):
        return "🚀 Запустить автоматический режим?"

    def telegram_start_saved(self):
        self.runs += 1
        return "🚀 Запускаю."

    def telegram_stop(self):
        return "⛔ Останавливаю."

    def telegram_log_tail(self, count):
        return []

    def telegram_upload_master(self, name, data):
        self.uploads.append((name, data))
        return f"📎 Мастер-промпт принят ✅ ({name})"


def _wait(predicate, seconds=10.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _message(update_id, text, chat=42, date=None, document=None):
    message = {"chat": {"id": chat}, "date": int(time.time()) if date is None else date, "text": text}
    if document:
        message["document"] = document
    return {"update_id": update_id, "message": message}


def test_get_me_works_and_a_wrong_token_is_reported_without_the_token(fake):
    api = TelegramApi(TOKEN, base_url=fake.base)
    assert api.get_me()["username"] == "FlowTestBot"
    with pytest.raises(TelegramError) as wrong:
        TelegramApi(WRONG, base_url=fake.base).get_me()
    text = str(wrong.value)
    assert "не принял токен" in text
    assert WRONG not in text and "BADTokenForTests" not in text


def test_unreachable_telegram_is_a_short_message_without_url(fake):
    api = TelegramApi(TOKEN, base_url="http://127.0.0.1:9")
    with pytest.raises(TelegramError) as info:
        api.get_me()
    assert str(info.value) == "Нет связи с api.telegram.org. Проверьте интернет."
    assert TOKEN not in str(info.value)


def test_pairing_then_status_over_real_http(fake):
    fake.updates = [_message(1, "/start 654321"), _message(2, "/start 123456")]
    paired = []
    controller = Controller()
    bot = TelegramBot(controller, TelegramApi(TOKEN, base_url=fake.base), chat_id=None, pair_code="123456",
                      on_pair=paired.append)
    bot.start()
    try:
        assert _wait(lambda: len(fake.sent) >= 2)
        assert paired == [42] and bot.chat_id == 42
        assert "/start <код>" in fake.sent[0]["text"]  # the wrong code gets the hint, not a pairing
        assert "подключён" in fake.sent[1]["text"]
        assert fake.sent[1]["reply_markup"]["keyboard"][0][0]["text"] == "📊 Статус"
        assert fake.sent[1]["chat_id"] == 42
        fake.updates = [_message(3, "/status")]
        assert _wait(lambda: len(fake.sent) >= 3)
        assert fake.sent[2]["text"].startswith("💤 Не запущено")
        assert fake.sent[2]["reply_markup"]["inline_keyboard"][-1][0]["text"] == "▶️ Запустить"
        assert fake.sent[2]["disable_web_page_preview"] is True
    finally:
        bot.stop()


def test_wrong_code_gets_the_pairing_hint_and_stays_unpaired(fake):
    fake.updates = [_message(1, "/start 000000")]
    bot = TelegramBot(Controller(), TelegramApi(TOKEN, base_url=fake.base), chat_id=None, pair_code="123456")
    bot.start()
    try:
        assert _wait(lambda: len(fake.sent) >= 1)
        assert bot.chat_id is None
        assert "/start" in fake.sent[0]["text"]
    finally:
        bot.stop()


def test_run_and_master_file_over_real_http(fake):
    controller = Controller()
    bot = TelegramBot(controller, TelegramApi(TOKEN, base_url=fake.base), chat_id=42, pair_code="123456")
    fake.updates = [
        _message(1, "/run"),
        _message(2, "", document={"file_id": "file_1", "file_name": "master.txt", "file_size": len(DOC_BYTES)}),
    ]
    bot.start()
    try:
        assert _wait(lambda: len(fake.sent) >= 2)
        assert controller.runs == 0  # /run only asks; the start needs the button
        assert fake.sent[0]["reply_markup"]["inline_keyboard"][0][0]["text"] == "✅ Да, запускаем"
        assert controller.uploads == [("master.txt", DOC_BYTES)]
        assert fake.sent[1]["text"].startswith("📎 Мастер-промпт принят ✅")
        assert "getFile" in fake.requests
    finally:
        bot.stop()


def test_commands_from_before_the_app_started_are_not_run(fake):
    controller = Controller()
    bot = TelegramBot(controller, TelegramApi(TOKEN, base_url=fake.base), chat_id=42, pair_code="123456")
    fake.updates = [_message(1, "/run", date=int(bot.started_at) - 3600)]
    bot.start()
    try:
        assert _wait(lambda: "getUpdates" in fake.requests)
        time.sleep(0.2)
        assert controller.runs == 0 and fake.sent == []
    finally:
        bot.stop()


def test_a_failed_poll_does_not_stop_the_bot(fake):
    controller = Controller()
    bot = TelegramBot(controller, TelegramApi(TOKEN, base_url=fake.base), chat_id=42, pair_code="123456")
    fake.fail_next_updates = True
    bot.start()
    try:
        assert _wait(lambda: bot.last_error != "", seconds=5)
        assert bot.is_running()
        fake.updates = [_message(5, "/status")]
        assert _wait(lambda: len(fake.sent) == 1, seconds=15)
        assert fake.sent[0]["text"].startswith("💤 Не запущено")
        assert bot.last_error == ""
    finally:
        bot.stop()


def test_buttons_over_real_http_ask_then_start_then_edit_the_message(fake):
    controller = Controller()
    bot = TelegramBot(controller, TelegramApi(TOKEN, base_url=fake.base), chat_id=42, pair_code="123456")
    fake.updates = [{"update_id": 1, "callback_query": {
        "id": "cbq1", "data": "run_ask",
        "message": {"message_id": 3, "chat": {"id": 42}, "date": int(time.time())}}}]
    bot.start()
    try:
        assert _wait(lambda: len(fake.sent) >= 1)
        prompt = fake.sent[0]
        assert prompt["text"].startswith("🚀 Запустить")
        buttons = prompt["reply_markup"]["inline_keyboard"][0]
        assert [b["text"] for b in buttons] == ["✅ Да, запускаем", "✖️ Отмена"]
        assert all(len(b["callback_data"].encode()) <= 64 for b in buttons)
        assert fake.answers[0]["callback_query_id"] == "cbq1"
        assert controller.runs == 0  # asking does not start anything

        token = buttons[0]["callback_data"].split(":", 1)[1]
        fake.updates = [{"update_id": 2, "callback_query": {
            "id": "cbq2", "data": f"run:{token}",
            "message": {"message_id": 4, "chat": {"id": 42}, "date": int(time.time())}}}]
        assert _wait(lambda: controller.runs == 1)
        assert _wait(lambda: len(fake.edits) >= 1)
        assert fake.edits[-1]["message_id"] == 4
        assert fake.edits[-1]["text"] == "🚀 Запускаю."
        assert "reply_markup" not in fake.edits[-1]  # the confirmation buttons are gone
    finally:
        bot.stop()
