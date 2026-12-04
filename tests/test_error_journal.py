"""The error journal: one place for every error, copyable as text, secrets masked, duplicates skipped."""
import json
import threading
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen

from flowbatch.error_journal import ErrorJournal, redact
from flowbatch.pipeline import AutoPipeline
from flowbatch.web_server import FlowBatchHandler, WebState


def test_secrets_are_masked_before_they_reach_the_file_or_the_screen(tmp_path):
    journal = ErrorJournal(tmp_path / "logs" / "errors.log", "1.0")
    journal.record("тест", "токен 123456789:AAHabcdefghijklmnopqrstuvwxyz12345 и ключ AIzaSyA1234567890abcdefghijk")
    text = journal.as_text()
    file_text = (tmp_path / "logs" / "errors.log").read_text(encoding="utf-8")
    for content in (text, file_text):
        assert "AAHabcdefghijklmnop" not in content
        assert "AIzaSyA1234567890" not in content
        assert "<токен бота скрыт>" in content
        assert "<ключ API скрыт>" in content
    assert redact("без секретов") == "без секретов"


def test_text_has_version_time_source_and_details_and_can_be_cleared(tmp_path):
    journal = ErrorJournal(tmp_path / "errors.log", "1.15.5")
    journal.record("Google Flow", "Фото сцены 003 не создано", "POST /api/flow/queue")
    text = journal.as_text()
    assert "Версия программы: 1.15.5" in text
    assert "Google Flow: Фото сцены 003 не создано" in text
    assert "POST /api/flow/queue" in text
    assert (tmp_path / "errors.log").is_file()
    journal.clear()
    assert journal.count() == 0
    assert not (tmp_path / "errors.log").exists()
    assert "Ошибок пока нет." in journal.as_text()


def test_same_message_from_the_page_is_not_recorded_twice(tmp_path):
    journal = ErrorJournal(tmp_path / "errors.log", "1")
    journal.record("запрос", "Группа сцен занята")
    assert journal.seen_recently("Группа сцен занята")
    assert not journal.seen_recently("Другая ошибка")


def test_request_errors_are_recorded_through_the_real_server(tmp_path):
    state = WebState(tmp_path / "workspace")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        # A page error is posted and then listed.
        request = Request(base + "/api/errors/client", data=json.dumps({"message": "Проверьте поле", "source": "интерфейс"}).encode(),
                          method="POST", headers={"Content-Type": "application/json"})
        with urlopen(request) as response:
            assert json.loads(response.read())["ok"] is True
        with urlopen(base + "/api/errors") as response:
            data = json.loads(response.read())
        assert data["count"] == 1
        assert data["items"][0]["message"] == "Проверьте поле"
        assert "Проверьте поле" in data["text"]
        # A failing API call is recorded by the server itself.
        bad = Request(base + "/api/voice/queue", data=b"{}", method="POST", headers={"Content-Type": "application/json"})
        try:
            urlopen(bad)
        except Exception:
            pass
        with urlopen(base + "/api/errors") as response:
            data = json.loads(response.read())
        assert data["count"] >= 2
        # The text can be downloaded as a file.
        with urlopen(base + "/api/errors/download") as response:
            assert "attachment" in response.headers.get("Content-Disposition", "")
            assert "Журнал ошибок".encode("utf-8") in response.read()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _FailingController:
    def __init__(self):
        self.recorded = []

    def pipeline_plan(self, options):
        return {"needs_images": True, "needs_voice": False, "project_slug": "demo"}

    def pipeline_start_images(self):
        raise RuntimeError("Chrome не ответил на очередь Flow")

    def pipeline_record_error(self, source, message):
        self.recorded.append((source, message))

    def pipeline_current_project(self):
        return "demo"

    def pipeline_stop_step(self, step):
        pass

    def pipeline_surface_url(self, target, options):
        return ""


def test_automatic_mode_failure_is_written_to_the_journal(tmp_path):
    controller = _FailingController()
    runner = AutoPipeline(controller, None, poll_seconds=0.001, navigation_timeout=0.05)
    runner.start({"voice": {}, "render": {}})
    runner.wait(10)
    assert runner.snapshot()["status"] == "error"
    failures = [message for source, message in controller.recorded if message.startswith("Ошибка:")]
    assert len(failures) == 1  # the failure itself is written once, not once more as a chat notice
    assert "Chrome не ответил" in failures[0]


def test_plan_with_all_audio_present_is_a_normal_answer_not_an_error(tmp_path):
    import shutil
    from pathlib import Path as _Path
    from flowbatch.prompt_parser import load_master_prompt

    example = _Path(__file__).resolve().parents[1] / "examples" / "master_prompt_example.txt"
    state = WebState(tmp_path / "workspace")
    state.master_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(example, state.master_path)
    _, scenes = load_master_prompt(state.master_path)
    folder = state.assets_dir / "audio_ai_studio"
    folder.mkdir(parents=True, exist_ok=True)
    for scene in scenes:
        if scene.narration.strip():
            (folder / f"{scene.number:03d}.wav").write_bytes(b"RIFF" + bytes(40))

    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        options = {"voice_name": "Kore", "direction": "", "model": "gemini-2.5-pro-preview-tts", "translate_to_russian": False}
        request = Request(f"http://127.0.0.1:{server.server_port}/api/voice/plan", data=json.dumps(options).encode(),
                          method="POST", headers={"Content-Type": "application/json"})
        with urlopen(request) as response:
            data = json.loads(response.read())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert data["ok"] is True
    assert data["total_tracks"] == 0
    assert data["batches"] == []
    assert state.errors.count() == 0
