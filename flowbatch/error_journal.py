"""One journal for everything that went wrong: server requests, queues, automatic mode, the browser page.

The journal is written to <workspace>/logs/errors.log and shown in the program (button «Журнал ошибок»),
so the user can copy the whole text and send it in one piece. Secrets (bot tokens, API keys) are masked.
"""
from __future__ import annotations

import platform
import re
import threading
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_MEMORY_ITEMS = 500
MAX_MESSAGE_CHARS = 1500

_SECRET_PATTERNS = [
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{25,}\b"), "<токен бота скрыт>"),
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "<ключ API скрыт>"),
    (re.compile(r"(?i)(authorization|bearer)\s*[:=]?\s*[A-Za-z0-9._-]{16,}"), r"\1 <скрыто>"),
]


def redact(text: str) -> str:
    value = str(text or "")
    for pattern, replacement in _SECRET_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


class ErrorJournal:
    def __init__(self, path: Path, app_version: str = "") -> None:
        self.path = Path(path)
        self.app_version = app_version
        self.lock = threading.Lock()
        self.items: deque[dict] = deque(maxlen=MAX_MEMORY_ITEMS)
        self.session_started = datetime.now().isoformat(timespec="seconds")

    def record(self, source: str, message: str, details: str = "") -> dict:
        item = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "source": str(source or "программа")[:60],
            "message": redact(str(message or "Неизвестная ошибка"))[:MAX_MESSAGE_CHARS],
            "details": redact(str(details or ""))[:4000],
        }
        with self.lock:
            self.items.append(item)
            self._append_to_file(item)
        return item

    def record_exception(self, source: str, exc: BaseException, context: str = "") -> dict:
        trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        # The last lines of the traceback are the useful part; the full text can be long.
        tail = "\n".join(trace.strip().splitlines()[-12:])
        details = f"{context}\n{tail}".strip()
        return self.record(source, f"{type(exc).__name__}: {exc}" if not str(exc) else str(exc), details)

    def seen_recently(self, message: str, seconds: float = 10.0) -> bool:
        """True when the same text was just recorded (an API error is already logged by the server)."""
        now = datetime.now()
        with self.lock:
            for item in reversed(list(self.items)[-20:]):
                if item["message"] != redact(str(message or ""))[:MAX_MESSAGE_CHARS]:
                    continue
                try:
                    age = (now - datetime.fromisoformat(item["time"])).total_seconds()
                except ValueError:
                    continue
                if 0 <= age <= seconds:
                    return True
        return False

    def recent(self, limit: int = 200) -> list[dict]:
        with self.lock:
            return list(self.items)[-max(1, int(limit)):]

    def count(self) -> int:
        with self.lock:
            return len(self.items)

    def clear(self) -> None:
        with self.lock:
            self.items.clear()
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass

    def as_text(self) -> str:
        header = [
            "Журнал ошибок FlowBatch Studio",
            f"Версия программы: {self.app_version or 'неизвестно'}",
            f"Система: {platform.system()} {platform.release()}",
            f"Сессия началась: {self.session_started}",
            f"Записей в этой сессии: {self.count()}",
            "",
        ]
        lines = []
        for item in self.recent(MAX_MEMORY_ITEMS):
            lines.append(f"[{item['time']}] {item['source']}: {item['message']}")
            if item.get("details"):
                lines.extend(f"    {line}" for line in item["details"].splitlines())
        if not lines:
            lines = ["Ошибок пока нет."]
        return "\n".join(header + lines) + "\n"

    def _append_to_file(self, item: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.is_file() and self.path.stat().st_size > MAX_FILE_BYTES:
                self.path.replace(self.path.with_suffix(".log.1"))
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(f"[{item['time']}] {item['source']}: {item['message']}\n")
                for line in item.get("details", "").splitlines():
                    handle.write(f"    {line}\n")
        except OSError:
            pass  # the in-memory list still works if the disk is not writable
