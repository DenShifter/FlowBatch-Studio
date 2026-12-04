import time

import pytest

from flowbatch.telegram_bot import (
    BTN_HELP,
    BTN_LOG,
    BTN_MASTER,
    BTN_RUN,
    BTN_STATUS,
    BTN_STOP,
    HELP_TEXT,
    MENU_KEYBOARD,
    TelegramBot,
    TelegramError,
    format_status,
    progress_bar,
)

CHAT = 555
STRANGER = 999


class FakeApi:
    def __init__(self):
        self.sent = []  # (chat_id, text, markup)
        self.edits = []  # (chat_id, message_id, text, markup)
        self.answers = []  # (callback_id, text)
        self.files = {"f1": b"Scene 001\nNarration\n"}
        self.edit_error = None

    def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return {"message_id": len(self.sent)}

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        if self.edit_error:
            raise self.edit_error
        self.edits.append((chat_id, message_id, text, reply_markup))

    def answer_callback_query(self, callback_id, text=""):
        self.answers.append((callback_id, text))

    def get_file(self, file_id):
        return {"file_path": f"docs/{file_id}.txt"}

    def download_file(self, file_path, limit=0):
        return self.files["f1"]


class FakeController:
    def __init__(self):
        self.calls = []
        self.preview_error = None
        self.start_error = None
        self.report = {
            "project": "Demo",
            "pipeline": {"status": "running", "step": "voice", "steps": {"images": "done", "voice": "running", "render": "pending"},
                         "message": "Шаг «Озвучка · AI Studio».", "hint": "", "started_at": "2026-11-06T10:00:00"},
            "flow": {"done": 40, "total": 40, "pending": 0, "errors": []},
            "voice": {"done": 14, "total": 40, "errors": 0, "current": "021–030", "language": "EN"},
            "render": {"running": False, "status": "idle", "progress": 0, "phase": "", "error": ""},
            "output": "",
            "elapsed": 1500,
            "saved": True,
        }

    def telegram_report(self):
        self.calls.append(("report",))
        return self.report

    def telegram_run_preview(self):
        self.calls.append(("preview",))
        if self.preview_error:
            raise self.preview_error
        return "🚀 Запустить автоматический режим?\n🖼 Фото: 2 сцен без картинки"

    def telegram_start_saved(self):
        self.calls.append(("run",))
        if self.start_error:
            raise self.start_error
        return "🚀 Запускаю."

    def telegram_stop(self):
        self.calls.append(("stop",))
        return "⛔ Останавливаю всё."

    def telegram_log_tail(self, count):
        return ["10:00:01 Запущено: Flow", "10:00:05 Очередь Flow остановлена."][-count:]

    def telegram_upload_master(self, name, data):
        self.calls.append(("upload", name, data))
        return f"📎 Мастер-промпт принят ✅ ({name})"


def _bot(controller=None, api=None, chat_id=CHAT):
    paired = []
    bot = TelegramBot(controller or FakeController(), api or FakeApi(), chat_id=chat_id, pair_code="123456",
                      on_pair=lambda chat: paired.append(chat))
    bot.paired = paired
    return bot


def _message(text, chat=CHAT, date=None, document=None):
    message = {"chat": {"id": chat}, "date": int(time.time()) if date is None else date, "text": text, "message_id": 1}
    if document:
        message["document"] = document
    return message


def _callback(data, message_id=7, chat=CHAT, date=None):
    return {
        "id": "cb1",
        "data": data,
        "message": {"message_id": message_id, "chat": {"id": chat}, "date": int(time.time()) if date is None else date},
    }


def _flush(bot):
    bot.outbox.join()


def _texts(bot):
    _flush(bot)
    return [text for _, text, _ in bot.api.sent]


def _buttons(markup):
    return [button for row in markup["inline_keyboard"] for button in row]


def _token(markup, index=0):
    return _buttons(markup)[index]["callback_data"].split(":", 1)[1]


def test_unpaired_chat_can_pair_only_with_the_right_code_and_gets_the_menu():
    bot = _bot(chat_id=None)
    bot.dispatch(_message("/start 000000", chat=STRANGER))
    assert bot.chat_id is None and bot.paired == []
    _flush(bot)
    assert "/start <код>" in bot.api.sent[-1][1]

    bot.dispatch(_message("/start 123456", chat=STRANGER))
    assert bot.chat_id == STRANGER and bot.paired == [STRANGER]
    _flush(bot)
    text, markup = bot.api.sent[-1][1], bot.api.sent[-1][2]
    assert "подключён" in text and markup == MENU_KEYBOARD


def test_unpaired_chat_gets_only_the_pairing_hint():
    bot = _bot(chat_id=None)
    bot.dispatch(_message(BTN_STATUS))
    _flush(bot)
    assert len(bot.api.sent) == 1 and "/start <код>" in bot.api.sent[0][1]
    assert bot.controller.calls == []


def test_strangers_get_no_answer_once_paired_and_no_button_action():
    bot = _bot()
    bot.dispatch(_message("/status", chat=STRANGER))
    bot.dispatch(_message(BTN_STOP, chat=STRANGER))
    bot.dispatch_callback(_callback("stop_ask", chat=STRANGER))
    _flush(bot)
    assert bot.api.sent == [] and bot.api.edits == []
    assert bot.controller.calls == []


def test_menu_buttons_work_like_commands():
    bot = _bot()
    bot.dispatch(_message(BTN_STATUS))
    bot.dispatch(_message(BTN_LOG))
    bot.dispatch(_message(BTN_HELP))
    bot.dispatch(_message(BTN_MASTER))
    texts = _texts(bot)
    assert texts[0].startswith("▶️ Работает")
    assert texts[1].startswith("📜 Последние события:")
    assert texts[2] == HELP_TEXT
    assert "TXT или DOCX" in texts[3]
    assert bot.api.sent[2][2] == MENU_KEYBOARD  # help brings the menu back


def test_status_shows_progress_bars_and_the_right_buttons():
    bot = _bot()
    bot.dispatch(_message("/status"))
    _flush(bot)
    _, text, markup = bot.api.sent[-1]
    assert text.splitlines()[0] == "▶️ Работает · «Demo»"
    assert "🎯 Сейчас: 🎙 Озвучка (AI Studio) · 25 мин" in text
    assert "🖼 Фото — ▓▓▓▓▓▓▓▓▓▓ 40/40 ✅" in text
    assert "🎙 Озвучка — " in text and "14/40" in text and "сцены 021–030 · EN" in text
    assert "🎬 Монтаж — ждёт" in text
    labels = [button["text"] for button in _buttons(markup)]
    assert labels == ["🔄 Обновить", "📜 Журнал", "⏹ Стоп"]
    assert "фотка" not in text.lower() and "сгенерирован" not in text.lower()


def test_idle_status_offers_run_and_explains_unsaved_settings():
    controller = FakeController()
    controller.report["pipeline"]["status"] = "idle"
    controller.report["pipeline"]["steps"] = {}
    controller.report["saved"] = False
    controller.report["flow"] = {"done": 0, "total": 0, "pending": 0, "errors": []}
    controller.report["voice"] = {"done": 0, "total": 0, "errors": 0, "current": "", "language": ""}
    bot = _bot(controller)
    bot.dispatch(_message("/status"))
    _flush(bot)
    _, text, markup = bot.api.sent[-1]
    assert text.startswith("💤 Не запущено")
    assert "🔧 Настройки ещё не сохранены" in text
    assert [button["text"] for button in _buttons(markup)][-1] == "▶️ Запустить"


def test_run_asks_first_and_starts_only_after_the_button():
    bot = _bot()
    bot.dispatch(_message(BTN_RUN))
    _flush(bot)
    _, prompt, markup = bot.api.sent[-1]
    assert prompt.startswith("🚀 Запустить автоматический режим?")
    assert all(call[0] != "run" for call in bot.controller.calls)  # nothing started yet
    labels = [button["text"] for button in _buttons(markup)]
    assert labels == ["✅ Да, запускаем", "✖️ Отмена"]

    bot.dispatch_callback(_callback(f"run:{_token(markup)}", message_id=9))
    _flush(bot)
    assert ("run",) in bot.controller.calls
    edit = bot.api.edits[-1]
    assert edit[1] == 9 and edit[2] == "🚀 Запускаю." and edit[3] is None  # buttons disappear


def test_cancel_does_not_start_anything():
    bot = _bot()
    bot.dispatch(_message("/run"))
    _flush(bot)
    token = _token(bot.api.sent[-1][2], index=1)
    bot.dispatch_callback(_callback(f"cancel:{token}"))
    _flush(bot)
    assert bot.api.edits[-1][2] == "↩️ Отменено."
    assert ("run",) not in bot.controller.calls


def test_a_confirmation_can_be_used_only_once():
    bot = _bot()
    bot.dispatch(_message("/run"))
    _flush(bot)
    token = _token(bot.api.sent[-1][2])
    bot.dispatch_callback(_callback(f"run:{token}"))
    bot.dispatch_callback(_callback(f"run:{token}"))
    _flush(bot)
    assert bot.controller.calls.count(("run",)) == 1
    assert "устарело" in bot.api.edits[-1][2]


def test_a_confirmation_expires_after_ten_minutes():
    bot = _bot()
    bot.dispatch(_message("/run"))
    _flush(bot)
    token = _token(bot.api.sent[-1][2])
    action, _ = bot._confirms[token]
    bot._confirms[token] = (action, time.time() - 1)
    bot.dispatch_callback(_callback(f"run:{token}"))
    assert ("run",) not in bot.controller.calls
    assert "устарело" in bot.api.edits[-1][2]


def test_run_refusal_is_one_line_without_buttons():
    controller = FakeController()
    controller.preview_error = ValueError("настройки ещё не сохранены.")
    bot = _bot(controller)
    bot.dispatch(_message(BTN_RUN))
    _flush(bot)
    assert bot.api.sent[-1][1] == "⚠️ Не запущено: настройки ещё не сохранены."
    assert bot.api.sent[-1][2] == MENU_KEYBOARD


def test_run_failure_after_the_button_is_reported_in_the_same_message():
    controller = FakeController()
    controller.start_error = RuntimeError("режим уже работает. Нажмите «📊 Статус».")
    bot = _bot(controller)
    bot.dispatch(_message("/run"))
    _flush(bot)
    bot.dispatch_callback(_callback(f"run:{_token(bot.api.sent[-1][2])}"))
    assert bot.api.edits[-1][2].startswith("⚠️ Не запущено: режим уже работает")


def test_stop_asks_and_then_stops_everything():
    bot = _bot()
    bot.dispatch(_message(BTN_STOP))
    _flush(bot)
    _, prompt, markup = bot.api.sent[-1]
    assert prompt.startswith("⛔ Остановить всё?")
    assert [button["text"] for button in _buttons(markup)] == ["⛔ Да, остановить", "✖️ Отмена"]
    bot.dispatch_callback(_callback(f"stop:{_token(markup)}", message_id=12))
    assert ("stop",) in bot.controller.calls
    assert bot.api.edits[-1] == (CHAT, 12, "⛔ Останавливаю всё.", None)


def test_status_refresh_edits_the_same_message_and_ignores_unchanged_text():
    bot = _bot()
    bot.dispatch_callback(_callback("status", message_id=5))
    assert bot.api.edits[-1][1] == 5 and bot.api.edits[-1][2].startswith("▶️ Работает")
    bot.api.edit_error = TelegramError("Bad Request: message is not modified: specified new message content")
    bot.dispatch_callback(_callback("status", message_id=5))
    assert bot.last_error == ""  # no false alarm when nothing changed


def test_button_from_before_the_app_started_is_ignored():
    bot = _bot()
    bot.dispatch_callback(_callback("run_ask", date=int(bot.started_at) - 3600))
    assert bot.api.sent == []
    assert bot.api.answers[-1][1].startswith("Кнопка устарела")


def test_master_file_is_handed_to_the_controller():
    bot = _bot()
    bot.dispatch(_message("", document={"file_id": "f1", "file_name": "master.txt", "file_size": 20}))
    assert ("upload", "master.txt", b"Scene 001\nNarration\n") in bot.controller.calls
    assert _texts(bot)[-1].startswith("📎 Мастер-промпт принят ✅")


def test_wrong_file_types_and_huge_files_are_refused_without_download():
    bot = _bot()
    bot.dispatch(_message("", document={"file_id": "f1", "file_name": "photo.jpg", "file_size": 20}))
    bot.dispatch(_message("", document={"file_id": "f1", "file_name": "master.txt", "file_size": 60 * 1024 * 1024}))
    texts = _texts(bot)
    assert texts[-2] == "🚫 Нужен файл мастер-промпта в формате TXT или DOCX."
    assert texts[-1].startswith("🚫 Файл больше 20 МБ")
    assert not any(call[0] == "upload" for call in bot.controller.calls)


def test_controller_refusal_for_master_is_sent_back():
    controller = FakeController()

    def refuse(name, data):
        raise ValueError("сейчас идёт автоматический режим.")

    controller.telegram_upload_master = refuse
    bot = _bot(controller)
    bot.dispatch(_message("", document={"file_id": "f1", "file_name": "master.txt", "file_size": 20}))
    assert _texts(bot)[-1] == "🚫 Мастер-промпт не принят: сейчас идёт автоматический режим."


def test_typed_commands_still_work_and_unknown_text_gets_the_menu():
    bot = _bot()
    bot.dispatch(_message("/status@FlowBatchBot"))
    bot.dispatch(_message("привет"))
    _flush(bot)
    assert bot.api.sent[-2][1].startswith("▶️ Работает")
    assert bot.api.sent[-1][1].startswith("🤔 Не понял")
    assert bot.api.sent[-1][2] == MENU_KEYBOARD


def test_messages_from_before_the_app_started_are_not_replayed():
    bot = _bot()
    stale = {"update_id": 1, "message": _message("/run", date=int(bot.started_at) - 3600)}
    fresh = {"update_id": 2, "message": _message("/status")}
    handled = []
    bot._safe = lambda handler, payload: handled.append(payload["text"])

    class OneShotApi(FakeApi):
        calls = 0

        def delete_webhook(self):
            pass

        def get_updates(self, offset, timeout=25):
            OneShotApi.calls += 1
            if OneShotApi.calls == 1:
                return [stale, fresh]
            bot.stop_event.set()
            return []

    bot.api = OneShotApi()
    bot._poll_loop()
    assert handled == ["/status"]


def test_notify_goes_only_to_the_paired_chat():
    bot = _bot(chat_id=None)
    bot.notify("Фото: готово 40 из 40.")
    _flush(bot)
    assert bot.api.sent == []
    bot.chat_id = CHAT
    bot.notify("⚠️ Пауза.")
    assert _texts(bot) == ["⚠️ Пауза."]


def test_a_failed_send_does_not_break_the_bot():
    class BrokenApi(FakeApi):
        def send_message(self, chat_id, text, reply_markup=None):
            raise TelegramError("Нет связи с api.telegram.org.")

    bot = _bot(api=BrokenApi())
    bot.notify("тест")
    _flush(bot)
    assert bot.last_error.startswith("Не отправлено")


def test_unexpected_error_in_a_button_is_reported_to_the_paired_chat():
    controller = FakeController()
    controller.telegram_report = lambda: 1 / 0
    bot = _bot(controller)
    bot._safe(bot.dispatch_callback, _callback("status", message_id=3))
    _flush(bot)
    assert bot.api.sent[-1][1].startswith("⚠️ Внутренняя ошибка")


@pytest.mark.parametrize("status, expected", [
    ("paused", "⏸ Пауза"),
    ("error", "⚠️ Ошибка"),
    ("stopped", "⛔ Остановлено"),
    ("done", "🎉 Готово"),
    ("idle", "💤 Не запущено"),
])
def test_status_headings(status, expected):
    report = FakeController().report
    report["pipeline"]["status"] = status
    report["pipeline"]["step"] = None
    assert format_status(report).startswith(expected)


def test_flow_errors_and_unsaved_settings_are_visible_in_status():
    report = FakeController().report
    report["pipeline"]["status"] = "idle"
    report["flow"] = {"done": 38, "total": 40, "pending": 0, "errors": ["007", "019"]}
    report["saved"] = False
    text = format_status(report)
    assert "🖼 Фото — " in text and "38/40" in text
    assert "⚠️ ошибки: сцены 007, 019" in text
    assert "🔧 Настройки ещё не сохранены" in text


def test_waiting_for_a_surface_is_not_reported_as_never_started():
    report = FakeController().report
    report["pipeline"]["steps"] = {"images": "running", "voice": "pending", "render": "pending"}
    report["flow"] = {"done": 0, "total": 0, "pending": 0, "errors": []}
    report["voice"] = {"done": 0, "total": 0, "errors": 0, "current": "", "language": ""}
    text = format_status(report)
    assert "🖼 Фото — открываю Flow…" in text
    assert "🎙 Озвучка — ждёт" in text


def test_progress_bar_is_clamped_and_empty_safe():
    assert progress_bar(0, 0) == "░" * 10
    assert progress_bar(5, 10) == "▓▓▓▓▓░░░░░"
    assert progress_bar(99, 10) == "▓" * 10


def test_a_batch_fetched_while_the_bot_is_restarted_is_still_answered():
    bot = _bot()
    message = _message("/status")

    class RestartingApi(FakeApi):
        calls = 0

        def delete_webhook(self):
            pass

        def get_updates(self, offset, timeout=25):
            RestartingApi.calls += 1
            if RestartingApi.calls == 1:
                bot.stop_event.set()  # saving the token in the app stops this bot mid-poll
                return [{"update_id": 1, "message": message}]
            return []

    bot.api = RestartingApi()
    bot._poll_loop()
    assert _texts(bot)[-1].startswith("▶️ Работает")
