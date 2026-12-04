"""Telegram remote control for FlowBatch Studio.

The bot talks to Telegram with long polling (outgoing HTTPS only, no open ports). It obeys exactly one
paired chat: the chat is linked with a code shown in the app, and every other chat gets no information.

The interface is buttons: a persistent menu under the input field, inline buttons under status messages,
and a confirmation step before anything that starts or stops work. Typed commands (/status, /run, ...)
still work. The app decides what is worth a message (step boundaries, pauses, errors, the finished video),
so the bot never reports every single scene.

Only the text and keyboard formatting lives here. The controller (WebState) supplies data and runs actions.
"""

from __future__ import annotations

import json
import os
import queue
import re
import secrets
import threading
import time
import urllib.error
import urllib.request

DEFAULT_API_BASE = os.environ.get("FLOWBATCH_TELEGRAM_API", "https://api.telegram.org")
MAX_MESSAGE_CHARS = 3900
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Telegram Bot API does not hand out larger files to bots
TOKEN_PATTERN = re.compile(r"\d{5,}:[A-Za-z0-9_-]{20,}")
CONFIRM_TTL_SECONDS = 600
STALE_GRACE_SECONDS = 30

# Persistent menu under the input field. The texts are also the keys that map to commands.
BTN_STATUS = "📊 Статус"
BTN_RUN = "▶️ Запустить"
BTN_STOP = "⏹ Стоп"
BTN_LOG = "📜 Журнал"
BTN_MASTER = "📎 Мастер"
BTN_HELP = "❓ Помощь"
BTN_SCREEN = "📸 Экран"
MENU_KEYBOARD = {
    "keyboard": [
        [{"text": BTN_STATUS}, {"text": BTN_RUN}],
        [{"text": BTN_STOP}, {"text": BTN_LOG}],
        [{"text": BTN_MASTER}, {"text": BTN_SCREEN}],
        [{"text": BTN_HELP}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}
BUTTON_COMMANDS = {
    BTN_STATUS: "status",
    BTN_RUN: "run",
    BTN_STOP: "stop",
    BTN_LOG: "log",
    BTN_MASTER: "master",
    BTN_HELP: "help",
    BTN_SCREEN: "screen",
}

HELP_TEXT = (
    "🎬 FlowBatch Studio — управление из Telegram\n\n"
    "📊 Статус — что делается прямо сейчас\n"
    "📸 Экран — снимок вкладки Flow или AI Studio из Chrome\n"
    "▶️ Запустить — фото → озвучка → монтаж по сохранённым настройкам\n"
    "⏹ Стоп — остановить всё\n"
    "📜 Журнал — последние события\n"
    "📎 Мастер — как прислать мастер-промпт\n\n"
    "Файл TXT или DOCX, отправленный в этот чат, станет мастер-промптом."
)
WELCOME_TEXT = "🎉 Бот подключён к FlowBatch Studio!\n\n" + HELP_TEXT
PAIR_HELP = (
    "🔐 Чтобы подключить бота, откройте программу → «Настройки» → «Telegram-бот», "
    "скопируйте код и отправьте боту: /start <код>"
)
MASTER_HELP = "📎 Пришлите мастер-промпт файлом TXT или DOCX (до 20 МБ). Я проверю сцены и сохраню его."
STEP_NAMES = {"images": "🖼 Фото (Flow)", "voice": "🎙 Озвучка (AI Studio)", "render": "🎬 Монтаж"}
STATUS_HEADINGS = {
    "running": "▶️ Работает",
    "paused": "⏸ Пауза",
    "done": "🎉 Готово",
    "error": "⚠️ Ошибка",
    "stopped": "⛔ Остановлено",
    "idle": "💤 Не запущено",
}


class TelegramError(Exception):
    """Telegram refused a request or the network failed. The message is safe to show in the app.

    `code` is the HTTP status Telegram answered with (409 = another getUpdates is already running), 0 otherwise.
    """

    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code = int(code or 0)


# 1.15.54: one poller per process. A new poller stops the old one and waits at most this long for its thread.
POLLER_JOIN_SECONDS = 5.0
# Telegram answers 409 while an older getUpdates is still open; the poller waits this long, without an error log.
POLL_CONFLICT_PAUSE_SECONDS = 3.0
_POLLER_GUARD = threading.Lock()
_ACTIVE_POLLER: "TelegramBot | None" = None


# Button verbs of a held voice group and the words that replace the buttons after a press.
HOLD_LABELS = {
    "continue": "▶️ Продолжить",
    "retry": "🔁 Повторить",
    "fallback_local": "🖥 Озвучить здесь",
    "skip_render": "⏭ Без голоса группы",
    "stop": "⏹ Стоп",
}


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    minutes = int(round(seconds / 60))
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} ч {minutes} мин"
    return f"{max(minutes, 1)} мин"


def clip(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def progress_bar(done: float, total: float, width: int = 10) -> str:
    if total <= 0:
        return "░" * width
    filled = max(0, min(width, round(width * done / total)))
    return "▓" * filled + "░" * (width - filled)


def inline_keyboard(rows: list[list[tuple[str, str]]]) -> dict:
    """rows of (button text, callback data). Callback data must stay under 64 bytes."""
    return {"inline_keyboard": [[{"text": text, "callback_data": data} for text, data in row] for row in rows]}


def status_keyboard(running: bool) -> dict:
    main = ("⏹ Стоп", "stop_ask") if running else ("▶️ Запустить", "run_ask")
    return inline_keyboard([[("🔄 Обновить", "status"), ("📜 Журнал", "log")], [main]])


class TelegramApi:
    """Minimal Bot API client on urllib. Errors never contain the token."""

    def __init__(self, token: str, base_url: str | None = None, timeout: float = 35.0) -> None:
        self.token = str(token or "").strip()
        self.base = (base_url or DEFAULT_API_BASE).rstrip("/")
        self.timeout = timeout

    def _call(self, method: str, params: dict | None = None, timeout: float | None = None):
        request = urllib.request.Request(
            f"{self.base}/bot{self.token}/{method}",
            data=json.dumps(params or {}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except (ValueError, OSError):
                payload = {}
            if exc.code == 401:
                raise TelegramError("Telegram не принял токен. Скопируйте его из @BotFather целиком.", 401) from None
            raise TelegramError(
                str(payload.get("description") or f"Telegram ответил кодом {exc.code}."), exc.code
            ) from None
        except (urllib.error.URLError, OSError, TimeoutError, ValueError):
            raise TelegramError("Нет связи с api.telegram.org. Проверьте интернет.") from None
        if not payload.get("ok"):
            raise TelegramError(
                str(payload.get("description") or "Telegram вернул ошибку."), int(payload.get("error_code") or 0)
            )
        return payload.get("result")

    def get_me(self) -> dict:
        return self._call("getMe", timeout=15)

    def delete_webhook(self) -> None:
        self._call("deleteWebhook", {"drop_pending_updates": False}, timeout=15)

    def get_updates(self, offset: int | None, timeout: int = 25) -> list:
        params = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return self._call("getUpdates", params, timeout=timeout + 10) or []

    def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None) -> dict:
        params = {"chat_id": chat_id, "text": clip(text), "disable_web_page_preview": True}
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self._call("sendMessage", params, timeout=15)

    def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup: dict | None = None) -> None:
        # Without reply_markup Telegram removes the inline buttons, which is what a finished confirmation needs.
        params = {"chat_id": chat_id, "message_id": message_id, "text": clip(text), "disable_web_page_preview": True}
        if reply_markup:
            params["reply_markup"] = reply_markup
        self._call("editMessageText", params, timeout=15)

    def remove_keyboard(self, chat_id: int, message_id: int) -> None:
        """Take the inline buttons off an old message (its text stays)."""
        self._call("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []},
        }, timeout=15)

    def answer_callback_query(self, callback_id: str, text: str = "") -> None:
        params = {"callback_query_id": callback_id}
        if text:
            params["text"] = text
        self._call("answerCallbackQuery", params, timeout=15)

    def send_photo(self, chat_id: int, data: bytes, filename: str, caption: str = "", reply_markup: dict | None = None) -> dict:
        boundary = "flowbatch" + secrets.token_hex(12)
        parts = []
        fields = [("chat_id", str(chat_id)), ("caption", clip(caption, 1000))]
        if reply_markup:
            fields.append(("reply_markup", json.dumps(reply_markup, ensure_ascii=False)))
        for name, value in fields:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8"))
        mime = "image/png" if filename.lower().endswith(".png") else "image/jpeg"
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"{filename}\"\r\nContent-Type: {mime}\r\n\r\n".encode("utf-8")
        )
        body = b"".join(parts) + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
        request = urllib.request.Request(
            f"{self.base}/bot{self.token}/sendPhoto", data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = json.loads(response.read().decode("utf-8") or "{}")
        except (urllib.error.URLError, OSError, TimeoutError, ValueError):
            raise TelegramError("Не удалось отправить снимок в Telegram. Попробуйте ещё раз.") from None
        if not payload.get("ok"):
            raise TelegramError("Telegram не принял снимок экрана.")
        return payload.get("result") or {}

    def edit_message_caption(self, chat_id: int, message_id: int, caption: str) -> None:
        self._call("editMessageCaption", {"chat_id": chat_id, "message_id": message_id, "caption": clip(caption, 1000)}, timeout=15)

    def get_file(self, file_id: str) -> dict:
        return self._call("getFile", {"file_id": file_id}, timeout=15)

    def download_file(self, file_path: str, limit: int = MAX_DOWNLOAD_BYTES) -> bytes:
        request = urllib.request.Request(f"{self.base}/file/bot{self.token}/{file_path}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = response.read(limit + 1)
        except (urllib.error.URLError, OSError, TimeoutError):
            raise TelegramError("Не удалось скачать файл из Telegram. Попробуйте ещё раз.") from None
        if len(data) > limit:
            raise TelegramError("Файл больше 20 МБ, Telegram не отдаёт такие файлы боту.")
        return data


class TelegramBot:
    """Long-polling loop plus command and button handling for one paired chat.

    `controller` must provide: telegram_report(), telegram_run_preview(), telegram_start_saved(),
    telegram_stop(), telegram_log_tail(n), telegram_upload_master(name, data) -> str, telegram_screenshot() -> str.
    """

    def __init__(self, controller, api: TelegramApi, chat_id: int | None, pair_code: str, on_pair=None) -> None:
        self.controller = controller
        self.api = api
        self.chat_id = chat_id
        self.pair_code = pair_code
        self.on_pair = on_pair
        self.started_at = time.time()
        self.stop_event = threading.Event()
        self._lock = threading.Lock()  # guards the poller thread's start
        self.thread: threading.Thread | None = None
        self.outbox: queue.Queue = queue.Queue()
        self.sender: threading.Thread | None = None
        self.last_error = ""
        self._confirms: dict[str, tuple[str, float]] = {}  # token -> (action, expires_at)

    # ----- lifecycle --------------------------------------------------------------------

    def start(self) -> None:
        """Start polling. Only one poller lives in the process: an older one is stopped first.

        The old poller is stopped outside _POLLER_GUARD: its stop() takes the same lock.
        """
        global _ACTIVE_POLLER
        with _POLLER_GUARD:
            previous = _ACTIVE_POLLER
            _ACTIVE_POLLER = self
        if previous is not None and previous is not self:
            previous.stop()
        with self._lock:
            if self.thread is not None and self.thread.is_alive():
                return
            self.thread = threading.Thread(target=self._poll_loop, name="flowbatch-telegram", daemon=True)
            self.thread.start()

    def stop(self) -> None:
        global _ACTIVE_POLLER
        self.stop_event.set()
        thread = self.thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=POLLER_JOIN_SECONDS)
        with _POLLER_GUARD:
            if _ACTIVE_POLLER is self:
                _ACTIVE_POLLER = None

    def is_running(self) -> bool:
        return bool(self.thread and self.thread.is_alive() and not self.stop_event.is_set())

    # ----- outgoing ---------------------------------------------------------------------

    def notify(self, text: str) -> None:
        """Send a message to the paired chat, if there is one. Never raises into the caller."""
        if self.chat_id is not None and text:
            self._put(self.chat_id, text, None)

    def notify_with_buttons(self, text: str, rows: list[list[tuple[str, str]]]) -> None:
        """Message to the paired chat with inline buttons. Never raises into the caller."""
        if self.chat_id is not None and text:
            self._put(self.chat_id, text, inline_keyboard(rows))

    def send_photo(self, data: bytes, filename: str, caption: str = "") -> bool:
        if self.chat_id is None:
            return False
        try:
            self.api.send_photo(self.chat_id, data, filename, caption)
        except TelegramError:
            return False
        return True

    def send_photo_with_buttons(self, data: bytes, filename: str, caption: str, rows: list[list[tuple[str, str]]]) -> int:
        """Send a picture with inline buttons. Returns the message id (0 when it was not sent)."""
        if self.chat_id is None:
            return 0
        try:
            message = self.api.send_photo(self.chat_id, data, filename, caption, reply_markup=inline_keyboard(rows))
        except TelegramError:
            return 0
        return int((message or {}).get("message_id", 0) or 0)

    def _reply(self, chat_id: int, text: str, markup: dict | None = None) -> None:
        self._put(chat_id, text, markup)

    def _put(self, chat_id: int, text: str, markup: dict | None) -> None:
        if self.sender is None or not self.sender.is_alive():
            self.sender = threading.Thread(target=self._send_loop, name="flowbatch-telegram-out", daemon=True)
            self.sender.start()
        self.outbox.put((chat_id, text, markup))

    def _send_loop(self) -> None:
        while True:
            chat_id, text, markup = self.outbox.get()
            try:
                self.api.send_message(chat_id, text, markup)
            except TelegramError as exc:
                self.last_error = f"Не отправлено: {exc}"
            finally:
                self.outbox.task_done()

    def _edit(self, chat_id: int, message_id: int, text: str, markup: dict | None = None) -> None:
        try:
            self.api.edit_message_text(chat_id, message_id, text, markup)
        except TelegramError as exc:
            if "not modified" not in str(exc):  # refreshing a status that did not change is not an error
                self.last_error = f"Не обновлено: {exc}"

    def _answer(self, callback_id: str, text: str = "") -> None:
        try:
            self.api.answer_callback_query(callback_id, text)
        except TelegramError as exc:
            self.last_error = f"Кнопка не подтверждена: {exc}"

    # ----- incoming ---------------------------------------------------------------------

    def _poll_loop(self) -> None:
        try:
            self.api.delete_webhook()
        except TelegramError as exc:
            self.last_error = str(exc)
        offset = None
        while not self.stop_event.is_set():
            try:
                updates = self.api.get_updates(offset)
                self.last_error = ""
            except TelegramError as exc:
                if getattr(exc, "code", 0) == 409:
                    # An older getUpdates is still open (the previous poller or another copy). Wait; no error is logged.
                    self.stop_event.wait(POLL_CONFLICT_PAUSE_SECONDS)
                    continue
                self.last_error = str(exc)
                self.stop_event.wait(5)
                continue
            # The whole batch is handled even if a stop arrived meanwhile: Telegram treats fetched updates as
            # delivered once the offset moves on, so a batch dropped here would be lost for good.
            for update in updates:
                offset = int(update["update_id"]) + 1
                if update.get("callback_query"):
                    self._safe(self.dispatch_callback, update["callback_query"])
                    continue
                message = update.get("message")
                # Commands sent while the app was off are not replayed: a stale /run must not start a run.
                if not message or self._is_stale(message):
                    continue
                self._safe(self.dispatch, message)

    def _is_stale(self, message: dict) -> bool:
        return int(message.get("date", 0)) < self.started_at - STALE_GRACE_SECONDS

    def _safe(self, handler, payload: dict) -> None:
        try:
            handler(payload)
        except Exception as exc:  # the loop must survive any single bad message or button
            chat = payload.get("chat") or (payload.get("message") or {}).get("chat") or {}
            chat_id = int(chat.get("id", 0) or 0)
            if chat_id and chat_id == self.chat_id:
                self._reply(chat_id, f"⚠️ Внутренняя ошибка: {exc}", MENU_KEYBOARD)

    def dispatch(self, message: dict) -> None:
        chat_id = int(message["chat"]["id"])
        text = str(message.get("text") or "").strip()
        if self.chat_id is None:
            self._pair(chat_id, text)
            return
        if chat_id != self.chat_id:
            return  # strangers get no answer at all
        if message.get("document"):
            self._handle_document(message["document"])
            return
        if not text:
            return
        if text in BUTTON_COMMANDS:
            command = BUTTON_COMMANDS[text]
        else:
            command = text.split()[0].lower().split("@")[0].lstrip("/")
        if command == "start" or command == "help":
            self._reply(chat_id, HELP_TEXT if command == "help" else WELCOME_TEXT, MENU_KEYBOARD)
        elif command == "status":
            self._show_status(chat_id)
        elif command == "run":
            self._ask("run", chat_id)
        elif command == "stop":
            self._ask("stop", chat_id)
        elif command == "log":
            self._reply(chat_id, self._log_text())
        elif command == "master":
            self._reply(chat_id, MASTER_HELP)
        elif command == "screen":
            self._reply(chat_id, self.controller.telegram_screenshot(), MENU_KEYBOARD)
        else:
            self._reply(chat_id, "🤔 Не понял. Нажмите кнопку внизу или /help.", MENU_KEYBOARD)

    def _pair(self, chat_id: int, text: str) -> None:
        parts = text.split(maxsplit=1)
        code = parts[1].strip() if len(parts) > 1 else ""
        if parts and parts[0].lower().startswith("/start") and code and secrets.compare_digest(code, self.pair_code):
            self.chat_id = chat_id
            if self.on_pair:
                self.on_pair(chat_id)
            self._reply(chat_id, WELCOME_TEXT, MENU_KEYBOARD)
        else:
            self._reply(chat_id, PAIR_HELP)

    def _remove_keyboard(self, chat_id: int, message_id: int) -> None:
        if not message_id:
            return
        try:
            self.api.remove_keyboard(chat_id, message_id)
        except TelegramError as exc:
            self.last_error = f"Кнопки не убраны: {exc}"

    def _dispatch_voice_hold(self, callback_id: str, chat_id: int, message_id: int, action: str, token: str, photo: bool = False) -> None:
        """Hold buttons carry the hold_id. Only the current hold accepts them; anything else is stale."""
        verb, hold_id = "", ""
        if action == "voice_hold":
            verb, _, hold_id = token.partition(":")
        try:
            expected = str(self.controller.current_voice_hold_id())
        except Exception:  # a controller without holds: nothing can match
            expected = ""
        if verb not in HOLD_LABELS or not hold_id or hold_id != expected:
            self._answer(callback_id, "Кнопка устарела")
            self._remove_keyboard(chat_id, message_id)
            return
        self._answer(callback_id)
        handler = {
            "continue": "telegram_voice_continue",
            "retry": "telegram_voice_retry",
            "fallback_local": "telegram_voice_fallback_local",
            "skip_render": "telegram_voice_skip",
            "stop": "telegram_voice_stop",
        }[verb]
        answer = getattr(self.controller, handler)(hold_id)
        self._mark_hold_answered(chat_id, message_id, HOLD_LABELS[verb], photo)
        self._reply(chat_id, answer)

    def _mark_hold_answered(self, chat_id: int, message_id: int, label: str, photo: bool) -> None:
        """After a press: the caption says what was chosen and the buttons go away."""
        if not message_id:
            return
        try:
            if photo:
                self.api.edit_message_caption(chat_id, message_id, f"Выбрано: {label}")
            self.api.remove_keyboard(chat_id, message_id)
        except TelegramError as exc:
            self.last_error = f"Кнопки не убраны: {exc}"

    def dispatch_callback(self, query: dict) -> None:
        callback_id = str(query.get("id") or "")
        message = query.get("message") or {}
        chat_id = int((message.get("chat") or {}).get("id", 0) or 0)
        if self.chat_id is None or chat_id != self.chat_id:
            self._answer(callback_id)  # strangers get no answer at all
            return
        message_id = int(message.get("message_id", 0) or 0)
        action, _, token = str(query.get("data") or "").partition(":")
        if action in {"voice_hold", "voice_continue", "voice_retry"}:
            self._dispatch_voice_hold(callback_id, chat_id, message_id, action, token, photo="photo" in message)
            return
        if self._is_stale(message):
            self._answer(callback_id, "Кнопка устарела. Нажмите «Статус» внизу.")
            return
        self._answer(callback_id)
        if action == "status":
            self._show_status(chat_id, edit_id=message_id)
        elif action == "log":
            self._reply(chat_id, self._log_text())
        elif action == "voice_continue":
            self._reply(chat_id, self.controller.telegram_voice_continue())
        elif action == "voice_retry":
            self._reply(chat_id, self.controller.telegram_voice_retry())
        elif action == "run_ask":
            self._ask("run", chat_id)
        elif action == "stop_ask":
            self._ask("stop", chat_id)
        elif action in {"run", "stop", "cancel"}:
            asked = self._take_confirm(token)
            if asked is None:
                self._edit(chat_id, message_id, "⌛ Это подтверждение устарело. Нажмите кнопку заново.")
            elif action == "cancel":
                self._edit(chat_id, message_id, "↩️ Отменено.")
            elif action == asked == "run":
                self._run_now(chat_id, message_id)
            elif action == asked == "stop":
                self._stop_now(chat_id, message_id)
            else:
                self._edit(chat_id, message_id, "⌛ Это подтверждение устарело. Нажмите кнопку заново.")

    # ----- actions ----------------------------------------------------------------------

    def _show_status(self, chat_id: int, edit_id: int | None = None) -> None:
        report = self.controller.telegram_report()
        text = format_status(report)
        markup = status_keyboard(report["pipeline"]["status"] == "running")
        if edit_id:
            self._edit(chat_id, edit_id, text, markup)
        else:
            self._reply(chat_id, text, markup)

    def _ask(self, kind: str, chat_id: int) -> None:
        if kind == "run":
            try:
                prompt = self.controller.telegram_run_preview()
            except (ValueError, RuntimeError) as exc:
                self._reply(chat_id, f"⚠️ Не запущено: {exc}", MENU_KEYBOARD)
                return
            label = "✅ Да, запускаем"
        else:
            prompt = "⛔ Остановить всё?\nСтанут режим, очереди Flow и AI Studio и монтаж."
            label = "⛔ Да, остановить"
        token = self._new_confirm(kind)
        self._reply(chat_id, prompt, inline_keyboard([[(label, f"{kind}:{token}"), ("✖️ Отмена", f"cancel:{token}")]]))

    def _run_now(self, chat_id: int, message_id: int) -> None:
        try:
            text = self.controller.telegram_start_saved()
        except (ValueError, RuntimeError) as exc:
            text = f"⚠️ Не запущено: {exc}"
        self._edit(chat_id, message_id, text)

    def _stop_now(self, chat_id: int, message_id: int) -> None:
        self._edit(chat_id, message_id, self.controller.telegram_stop())

    def _log_text(self) -> str:
        lines = self.controller.telegram_log_tail(10)
        if not lines:
            return "📜 Событий пока нет."
        return "📜 Последние события:\n" + "\n".join(lines)

    def _new_confirm(self, action: str) -> str:
        now = time.time()
        self._confirms = {key: value for key, value in self._confirms.items() if value[1] > now}
        token = secrets.token_urlsafe(6)
        self._confirms[token] = (action, now + CONFIRM_TTL_SECONDS)
        return token

    def _take_confirm(self, token: str) -> str | None:
        entry = self._confirms.pop(token, None)
        if entry is None or entry[1] < time.time():
            return None
        return entry[0]

    def _handle_document(self, document: dict) -> None:
        chat_id = self.chat_id
        name = str(document.get("file_name") or "master.txt")
        if not name.lower().endswith((".txt", ".docx")):
            self._reply(chat_id, "🚫 Нужен файл мастер-промпта в формате TXT или DOCX.", MENU_KEYBOARD)
            return
        if int(document.get("file_size") or 0) > MAX_DOWNLOAD_BYTES:
            self._reply(chat_id, "🚫 Файл больше 20 МБ, Telegram не отдаёт такие файлы боту.", MENU_KEYBOARD)
            return
        try:
            info = self.api.get_file(str(document["file_id"]))
            data = self.api.download_file(str(info["file_path"]))
            self._reply(chat_id, self.controller.telegram_upload_master(name, data), MENU_KEYBOARD)
        except (TelegramError, ValueError) as exc:
            self._reply(chat_id, f"🚫 Мастер-промпт не принят: {exc}", MENU_KEYBOARD)


# ----- text for the chat ------------------------------------------------------------------


def _flow_line(report: dict) -> str:
    flow = report["flow"]
    steps = report["pipeline"]["steps"]
    if steps.get("images") == "skipped":
        return "🖼 Фото — не нужны, все уже есть ✅"
    if not flow["total"]:
        if steps.get("images") == "running":
            return "🖼 Фото — открываю Flow…"
        return "🖼 Фото — ждёт"
    line = f"🖼 Фото — {progress_bar(flow['done'], flow['total'])} {flow['done']}/{flow['total']}"
    if flow["done"] >= flow["total"]:
        line += " ✅"
    if flow["errors"]:
        line += f"\n      ⚠️ ошибки: сцены {', '.join(flow['errors'][:8])}"
    return line


def _voice_line(report: dict) -> str:
    voice = report["voice"]
    steps = report["pipeline"]["steps"]
    if steps.get("voice") == "skipped":
        return "🎙 Озвучка — не нужна, все дорожки готовы ✅"
    if not voice["total"]:
        if steps.get("voice") == "running":
            return "🎙 Озвучка — открываю AI Studio…"
        return "🎙 Озвучка — ждёт"
    line = f"🎙 Озвучка — {progress_bar(voice['done'], voice['total'])} {voice['done']}/{voice['total']}"
    if voice["done"] >= voice["total"]:
        line += " ✅"
    else:
        details = []
        if voice["current"]:
            details.append(f"сцены {voice['current']}")
        if voice["language"]:
            details.append(voice["language"])
        if details:
            line += "\n      " + " · ".join(details)
    if voice["errors"]:
        line += f"\n      ⚠️ ошибок: {voice['errors']}"
    return line


def _render_line(report: dict) -> str:
    render = report["render"]
    if render["running"]:
        phase = f" · {render['phase']}" if render["phase"] else ""
        return f"🎬 Монтаж — {progress_bar(render['progress'], 100)} {int(render['progress'])}%{phase}"
    if render["status"] == "error":
        return f"🎬 Монтаж — ⚠️ {render['error'] or 'причина не записана'}"
    if report["pipeline"]["steps"].get("render") == "done" or render["status"] == "done":
        line = "🎬 Монтаж — готово ✅"
        if report.get("output"):
            line += f"\n      📁 {report['output']}"
        return line
    return "🎬 Монтаж — ждёт"


def format_status(report: dict) -> str:
    pipeline = report["pipeline"]
    status = pipeline["status"]
    lines = [f"{STATUS_HEADINGS.get(status, status)} · «{report['project']}»"]
    if status == "running" and pipeline["step"]:
        timing = f" · {format_duration(report['elapsed'])}" if report.get("elapsed") else ""
        lines.append(f"🎯 Сейчас: {STEP_NAMES.get(pipeline['step'], pipeline['step'])}{timing}")
    elif status in {"paused", "error", "stopped", "done"} and pipeline.get("message"):
        lines.append(pipeline["message"])
    if pipeline.get("hint"):
        lines.append(f"💡 {pipeline['hint']}")
    lines.append("")
    lines.append(_flow_line(report))
    lines.append(_voice_line(report))
    lines.append(_render_line(report))
    if status != "running":
        lines.append("")
        if report.get("saved"):
            lines.append("▶️ «Запустить» — с теми же настройками, что в программе.")
        else:
            lines.append("🔧 Настройки ещё не сохранены: один раз запустите режим в программе.")
    return "\n".join(lines)
