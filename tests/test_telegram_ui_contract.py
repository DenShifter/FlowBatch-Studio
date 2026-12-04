"""Keeps the Telegram card, its routes and the voice-plan confirmation between the page and the server in step."""
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_UI = PROJECT_ROOT / "webui" / "index.html"
SERVER = PROJECT_ROOT / "flowbatch" / "web_server.py"


def test_telegram_card_controls_exist_in_settings():
    ui = WEB_UI.read_text(encoding="utf-8")
    for element_id in ("tgCard", "tgToken", "saveTgToken", "tgNewCode", "tgUnpair", "tgNote"):
        assert f'id="{element_id}"' in ui, element_id
    for function in ("renderTelegram", "saveTelegramToken", "telegramAction"):
        assert f"function {function}(" in ui, function
    assert "renderTelegram(data.telegram)" in ui


def test_telegram_routes_used_by_the_page_exist_on_the_server():
    ui = WEB_UI.read_text(encoding="utf-8")
    server = SERVER.read_text(encoding="utf-8")
    for route in ("/api/telegram/token", "/api/telegram/new-code", "/api/telegram/unpair"):
        assert f"'{route}'" in ui or f'"{route}"' in ui, route
        assert f'"{route}"' in server, route
    assert '"/api/telegram"' in server


def test_voice_plan_confirmation_goes_through_the_server_not_the_browser():
    ui = WEB_UI.read_text(encoding="utf-8")
    server = SERVER.read_text(encoding="utf-8")
    assert "voice_unconfirmed" in server and "voice_unconfirmed" in ui
    assert "voice_confirmed:true" in ui
    assert "error.code" in ui and "error.code=data.code" in ui
    assert "voice_signature" in server
    assert "flowbatch-dashboard-pipeline" in ui
    assert "autoVoiceConfirmed" not in ui  # the browser no longer keeps its own confirmation


def test_telegram_token_is_never_sent_back_to_the_page():
    server = SERVER.read_text(encoding="utf-8")
    snapshot = server[server.index("def telegram_status"):server.index("def telegram_set_token")]
    assert '"token":' not in snapshot  # the returned dict has no token key; only the masked hint
    assert "token_hint" in snapshot
