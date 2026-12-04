"""The Telegram bot's /screen asks the Chrome extension for a picture; the extension answers via the program."""
import base64
from pathlib import Path

from flowbatch.web_server import WebState

ROOT = Path(__file__).resolve().parents[1]
JPEG = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xd9").decode()


def test_screen_needs_a_recently_seen_extension(tmp_path):
    state = WebState(tmp_path / "workspace")
    assert "не отвечает" in state.telegram_screenshot()


def test_request_is_pending_until_the_extension_answers(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    monkeypatch.setattr(state, "_notify_chat", lambda text: None)
    state.pending_extension_screenshot()  # the extension polls and is alive
    assert state.telegram_screenshot().startswith("📸 Запросил")
    pending = state.pending_extension_screenshot()["id"]
    assert pending == 1
    assert state.telegram_screenshot().startswith("📸 Снимок уже запрошен")
    state.receive_extension_screenshot({"image": JPEG, "request_id": pending})
    assert state.pending_extension_screenshot()["id"] == 0  # answered: nothing pending any more


def test_failure_is_reported_once_and_clears_the_request(tmp_path, monkeypatch):
    sent = []
    state = WebState(tmp_path / "workspace")
    monkeypatch.setattr(state, "_notify_chat", lambda text: sent.append(text))
    state.pending_extension_screenshot()
    state.telegram_screenshot()
    request_id = state.pending_extension_screenshot()["id"]
    state.fail_extension_screenshot({"request_id": request_id, "message": "Откройте Flow"})
    state.fail_extension_screenshot({"request_id": request_id, "message": "Откройте Flow"})  # duplicate: ignored
    assert sent == ["⚠️ Откройте Flow"]
    assert state.pending_extension_screenshot()["id"] == 0


def test_bot_has_the_screen_button_and_command():
    bot = (ROOT / "flowbatch" / "telegram_bot.py").read_text(encoding="utf-8")
    assert 'BTN_SCREEN = "📸 Экран"' in bot
    assert 'elif command == "screen":' in bot
    assert "telegram_screenshot" in bot


def test_extension_polls_requests_and_has_no_in_panel_screenshot_button():
    worker = (ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    panel = (ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    assert "/api/extension/screenshot/pending" in worker and "/api/extension/screenshot/failed" in worker
    assert "active: true" in worker  # the wanted tab is brought forward before the capture
    assert "voiceShot" not in panel
