from __future__ import annotations

import base64
import io
import json
import struct
import threading
import time
import zipfile
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen

import pytest

from flowbatch import web_server
from flowbatch.prompt_parser import decode_master_text, extract_docx_text, load_master_prompt
from flowbatch.web_server import FlowBatchHandler, WebState, _image_prompt, _safe_relative


TINY_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/q5kAAAAASUVORK5CYII=")


def tiny_wav(marker: int = 0) -> bytes:
    samples = bytes([marker & 0xFF, 0, marker & 0xFF, 0])
    header = (
        b"RIFF" + struct.pack("<I", 36 + len(samples)) + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
        + b"data" + struct.pack("<I", len(samples))
    )
    return header + samples


def test_http_handler_silently_closes_when_client_aborts_response():
    class AbortedStream:
        def write(self, data):
            raise ConnectionAbortedError("client disconnected")

    handler = FlowBatchHandler.__new__(FlowBatchHandler)
    handler.close_connection = False
    handler.send_response = lambda status: None
    handler.send_header = lambda name, value: None
    handler.end_headers = lambda: None
    handler.wfile = AbortedStream()

    handler._send_bytes(b"state", "application/json")

    assert handler.close_connection is True


def test_state_snapshot_and_uploads_use_project_folder(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master",
        "master_prompt.txt",
        (
            "SCENE 001 | 00:00–00:04 | 4 seconds\n"
            "PROMPT: A warm cinematic street at dawn.\n"
            "Narration excerpt: “Доброе утро.”\n"
        ).encode(),
    )
    state.save_upload("asset", "images_flow/001.png", b"not-a-real-png")
    state.save_upload("asset", "audio_ai_studio/001.wav", b"not-a-real-wav")

    snapshot = state.state_snapshot()
    assert snapshot["project"]["name"] == "Мой проект"
    assert snapshot["master"]["loaded"] is True
    assert snapshot["summary"]["scenes"] == 1
    assert snapshot["summary"]["images"] == 1
    assert snapshot["summary"]["matched_images"] == 1
    assert snapshot["assets"]["path"] == str(state.assets_dir.resolve())
    assert snapshot["assets"]["image_examples"] == ["images_flow/001.png"]
    assert snapshot["summary"]["audio"] == 1
    assert snapshot["summary"]["duration"] == 4
    assert snapshot["scenes"][0]["image"] == "001.png"
    assert snapshot["scenes"][0]["audio"] == "001.wav"
    json.dumps(snapshot, ensure_ascii=False)


def test_render_preflight_explains_active_assets_path_and_unmatched_image_names(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        b"SCENE 001 | 00:00-00:02 | 2 sec\nPROMPT: A scene.\n",
    )
    state.save_upload("asset", "images/flow-export-without-number.webp", b"image")

    with pytest.raises(ValueError) as exc_info:
        state.start_task("render", {"ffmpeg": "ffmpeg-test"})

    message = str(exc_info.value)
    assert "Не найдены фото сцен: 001" in message
    assert str(state.assets_dir.resolve()) in message
    assert "Найдено поддерживаемых изображений: 1" in message
    assert "flow-export-without-number.webp" in message
    assert "001.png" in message


def test_render_task_passes_60fps_and_custom_subtitle_visual_settings(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        b"SCENE 001 | 00:00-00:02 | 2 sec\nPROMPT: A scene.\n"
        b"SCENE 002 | 00:02-00:02 | 0 sec\nPROMPT: A zero-duration cover.\n",
    )
    state.save_upload("asset", "images/001.png", b"image")
    captured = {}

    monkeypatch.setattr(web_server, "check_ffmpeg", lambda _path: ("ffmpeg-test", "test ffmpeg"))
    monkeypatch.setattr(web_server, "validate_video_encoder", lambda _ffmpeg, _encoder: None)

    def fake_render_project(scenes, output_dir, **options):
        captured["scenes"] = scenes
        captured["output_dir"] = output_dir
        captured["options"] = options
        return {"video": output_dir / "final_video.mp4"}

    monkeypatch.setattr(web_server, "render_project", fake_render_project)
    state.jobs.start = lambda name, function: captured.update({"job_name": name, "job_function": function})
    options = {
        "ffmpeg": "ffmpeg-test", "fps": 60, "encoder": "h264_nvenc", "threads": 8, "subtitle_style": "karaoke",
        "subtitle_color": "#ff3366", "subtitle_font": "Segoe UI",
        "subtitle_size_scale": 125, "subtitle_bottom_margin": 18,
        "subtitle_text_color": "#fefefe", "subtitle_outline_color": "#202020",
        "subtitle_outline_percent": 12, "subtitle_box_color": "#6532a1", "subtitle_box_opacity": 65,
    }

    state.start_task("render", options)
    captured["job_function"](lambda _text: None, lambda _phase, _value: None, threading.Event())

    rendered = captured["options"]
    assert rendered["fps"] == 60
    assert rendered["encoder"] == "h264_nvenc"
    assert rendered["threads"] == 8
    assert rendered["subtitle_font"] == "Segoe UI"
    assert rendered["subtitle_size_scale"] == 125
    assert rendered["subtitle_bottom_margin"] == 18
    assert rendered["subtitle_text_color"] == "#fefefe"
    assert rendered["subtitle_outline_color"] == "#202020"
    assert rendered["subtitle_outline_percent"] == 12
    assert rendered["subtitle_box_color"] == "#6532a1"
    assert rendered["subtitle_box_opacity"] == 65


def test_russian_render_toggle_builds_two_distinct_videos_with_language_matched_audio_and_subtitles(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        "Сцена 001 — 00:00–00:02 (2 сек.)\nNarration excerpt: Hello there.\nIMAGE PROMPT — ENGLISH:\nVisual-only.".encode("utf-8"),
    )
    state.save_upload("asset", "images/001.png", b"image")
    state.save_upload("asset", "audio_ai_studio/001.wav", b"english audio")
    state.save_upload("asset", "audio_ai_studio/ru/001.wav", b"russian audio")
    state._ensure_translated_narrations = lambda _scenes, _language="ru": {1: "Привет."}
    calls = []
    monkeypatch.setattr(web_server, "check_ffmpeg", lambda _path: ("ffmpeg-test", "test ffmpeg"))
    monkeypatch.setattr(web_server, "validate_video_encoder", lambda _ffmpeg, _encoder: None)

    def fake_render_project(scenes, output_dir, **options):
        output_dir.mkdir(parents=True, exist_ok=True)
        video = output_dir / "final_video.mp4"
        video.write_bytes(b"video")
        manifest = output_dir / "render_manifest.json"
        manifest.write_text(json.dumps({"video": str(video)}), encoding="utf-8")
        calls.append({"scenes": scenes, "output_dir": output_dir, "options": options})
        return {"video": video, "manifest": manifest}

    monkeypatch.setattr(web_server, "render_project", fake_render_project)
    captured = {}
    state.jobs.start = lambda name, function: captured.update({"name": name, "function": function})
    state.start_task("render", {"russian_version": True, "encoder": "h264_nvenc", "threads": 6})
    captured["function"](lambda _text: None, lambda _phase, _value: None, threading.Event())

    assert len(calls) == 2
    en_call, ru_call = calls
    assert en_call["scenes"][0].narration == "Hello there."
    assert ru_call["scenes"][0].narration == "Привет."
    assert en_call["options"]["audio_files"] == [state.assets_dir / "audio_ai_studio" / "001.wav"]
    assert ru_call["options"]["audio_files"] == [state.assets_dir / "audio_ai_studio" / "ru" / "001.wav"]
    shared_timing_references = [
        state.assets_dir / "audio_ai_studio" / "001.wav",
        state.assets_dir / "audio_ai_studio" / "ru" / "001.wav",
    ]
    assert en_call["options"]["timing_reference_audio_files"] == shared_timing_references
    assert ru_call["options"]["timing_reference_audio_files"] == shared_timing_references
    assert en_call["options"]["encoder"] == ru_call["options"]["encoder"] == "h264_nvenc"
    assert en_call["options"]["threads"] == ru_call["options"]["threads"] == 6
    assert (state.output_dir / "final_video.mp4").is_file()
    assert (state.output_dir / "final_video_ru.mp4").is_file()
    assert (state.output_dir / "render_manifest_ru.json").is_file()
    outputs = {item["name"] for item in state.state_snapshot()["outputs"]}
    assert {"final_video.mp4", "final_video_ru.mp4"} <= outputs


def test_image_prompt_copy_excludes_label_and_narration():
    text = "PROMPT: A cinematic lake at sunrise.\nNarration excerpt: “Доброе утро.”"
    assert _image_prompt(text) == "A cinematic lake at sunrise."


def test_image_prompt_extracts_only_marked_visual_block():
    text = (
        "Озвучка (EN): narration must not be sent.\n"
        "Описание изображения (RU): short summary only.\n"
        "Монтаж (RU): slow zoom.\n"
        "Текст на экране: no text.\n"
        "IMAGE PROMPT — ENGLISH:\n"
        "A Roman soldier in a quiet frontier barracks at dawn.\n"
        "9. Последовательный список промптов для генерации\n"
        "PROMPT 01\n"
        "This duplicate index must not be appended."
    )
    assert _image_prompt(text) == "A Roman soldier in a quiet frontier barracks at dawn."


def test_image_prompt_stops_before_separator_and_final_production_appendix():
    text = (
        "IMAGE PROMPT — ENGLISH:\n"
        "A fort courtyard at dawn.\n\n"
        "------------------------------------------------------------------------------\n\n"
        "10. ИТОГОВЫЕ ПРОИЗВОДСТВЕННЫЕ ПОКАЗАТЕЛИ\n"
        "Сцен: 31\nКонец документа."
    )
    assert _image_prompt(text) == "A fort courtyard at dawn."


def test_new_multiline_package_keeps_flow_prompt_and_tts_narration_separate(tmp_path):
    master = (
        "СЦЕНА 01: 00:00–00:04 (4 сек.)\n"
        "Озвучка (EN):\n\n"
        "Remember this narration line.\n"
        "It continues on the next line.\n\n"
        "Описание изображения (RU):\n"
        "Марк просыпается в казарме.\n\n"
        "Монтаж (RU): медленный zoom-in.\n"
        "IMAGE PROMPT — ENGLISH:\n"
        "Marcus wakes in a timber barracks at dawn.\n"
    ).encode("utf-8")
    expected_narration = "Remember this narration line. It continues on the next line."
    expected_image = "Marcus wakes in a timber barracks at dawn."

    flow_state = WebState(tmp_path / "flow-workspace")
    flow_state.save_upload("master", "master.txt", master)
    flow_state.start_flow_queue()
    flow_item = flow_state.next_flow_prompt()
    assert flow_item["prompt"] == expected_image

    voice_state = WebState(tmp_path / "voice-workspace")
    voice_state.save_upload("master", "master.txt", master)
    voice_state.start_voice_queue({"voice_name": "Kore"})
    voice_item = voice_state.next_voice_item()
    assert voice_item["narration"] == expected_narration
    assert voice_item["speech_text"].replace("<short pause> ", "") == expected_narration
    assert "Marcus wakes" not in voice_item["speech_text"]
    assert "медленный zoom" not in voice_item["speech_text"]


def test_capcut_task_is_removed_and_claude_export_task_is_wired(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        "СЦЕНА 01: 00:00–00:03 (3 сек.)\nОзвучка (EN): Spoken line.\nIMAGE PROMPT — ENGLISH:\nVisual.".encode("utf-8"),
    )
    with pytest.raises(ValueError, match="Неизвестный тип задачи"):
        state.start_task("capcut", {"include_final": True, "include_scenes": True})

    # PNG header for scene 01 so claude_export validates scene image presence
    png_1x1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    state.save_upload("asset", "images_flow/001.png", png_1x1)
    captured = {}
    state.jobs.start = lambda name, function: captured.update(name=name, function=function)

    state.start_task("claude_export", {"pack_zip": True, "fps": 30, "width": 1920, "height": 1080})
    captured["function"](lambda _text: None, lambda _phase, _value: None, threading.Event())

    export_dir = state.project_dir / "claude_export"
    assert (export_dir / "manifest.json").is_file()
    assert (export_dir / "CLAUDE_PROMPT.txt").is_file()
    assert (export_dir / "assets" / "images" / "scene_001.png").is_file()


def test_cp1251_txt_and_docx_master_uploads_are_decoded_and_parsed(tmp_path):
    from xml.sax.saxutils import escape

    paragraphs = [
        "Сцена 01 — 00:00–00:10 (10 сек.)",
        "Озвучка (EN): Marcus wakes before dawn.",
        "Описание изображения (RU): Солдат просыпается.",
        "IMAGE PROMPT — ENGLISH:",
        "Marcus wakes in a frontier barracks at dawn.",
        "Сцена 02 — 00:10–00:20 (10 сек.)",
        "Озвучка (EN): He walks toward the gate.",
        "IMAGE PROMPT — ENGLISH:",
        "Marcus walks toward a wooden gate.",
    ]
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body>' + ''.join(f'<w:p><w:r><w:t>{escape(line)}</w:t></w:r></w:p>' for line in paragraphs)
        + '</w:body></w:document>'
    ).encode("utf-8")
    docx = io.BytesIO()
    with zipfile.ZipFile(docx, "w") as archive:
        archive.writestr("word/document.xml", xml)
    docx_bytes = docx.getvalue()
    assert extract_docx_text(docx_bytes) == "\n".join(paragraphs)
    source_docx = tmp_path / "source.docx"
    source_docx.write_bytes(docx_bytes)
    loaded_text, loaded_scenes = load_master_prompt(source_docx)
    assert loaded_text == "\n".join(paragraphs)
    assert len(loaded_scenes) == 2
    assert loaded_scenes[0].narration == "Marcus wakes before dawn."

    state = WebState(tmp_path / "workspace")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = Request(
            f"http://127.0.0.1:{server.server_port}/api/upload?kind=master&filename=production_package.docx",
            data=docx_bytes,
            method="POST",
            headers={"Content-Type": "application/octet-stream"},
        )
        with urlopen(request) as response:
            result = json.loads(response.read())
        assert result["source_format"] == "docx"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    snapshot = state.state_snapshot()
    assert snapshot["master"]["filename"] == "production_package.docx"
    assert snapshot["summary"]["scenes"] == 2
    assert snapshot["scenes"][0]["narration"] == "Marcus wakes before dawn."
    assert snapshot["scenes"][0]["prompt"] == "Marcus wakes in a frontier barracks at dawn."

    legacy_state = WebState(tmp_path / "legacy-workspace")
    cp1251_text = "Сцена 01 — 00:00–00:05 (5 сек.)\nIMAGE PROMPT — ENGLISH:\nA Roman camp at sunrise."
    raw = cp1251_text.encode("cp1251")
    assert decode_master_text(raw) == cp1251_text
    legacy_state.save_upload("master", "windows-1251.txt", raw)
    assert legacy_state.state_snapshot()["scenes"][0]["prompt"] == "A Roman camp at sunrise."


def test_zero_duration_scene_keeps_absolute_project_duration_and_is_reported(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        (
            "Сцена 01 — 00:00–00:10 (10 сек.)\n"
            "IMAGE PROMPT — ENGLISH:\nA camp at dawn.\n"
            "Сцена 02 — 00:10–00:10 (0 сек.)\n"
            "IMAGE PROMPT — ENGLISH:\nA final cover image."
        ).encode("utf-8"),
    )
    snapshot = state.state_snapshot()
    assert snapshot["summary"]["scenes"] == 2
    assert snapshot["summary"]["duration"] == 10
    assert snapshot["master"]["error"] == ""
    assert any("не попадёт в видеотаймлайн" in text for text in snapshot["master"]["warnings"])
    assert snapshot["scenes"][1]["duration"] == 0
    assert state.start_flow_queue()["pending"] == 2


def test_project_name_is_safely_slugged_and_switchable(tmp_path):
    state = WebState(tmp_path / "workspace")
    first = state.select_project("Моё видео: осень 2026")
    assert first["slug"] == "Моё-видео-осень-2026"
    state.select_project("Travel Story")
    assert state.project_dir.name == "Travel-Story"
    assert state.project_dir.is_dir()


def test_flow_queue_sends_only_missing_scene_prompts(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        (
            "SCENE 001 | 00:00–00:02 | 2 sec\nPROMPT: Existing scene.\n"
            "SCENE 002 | 00:02–00:04 | 2 sec\nPROMPT: Send this prompt.\n"
            "Narration excerpt: “Keep this out of the image prompt.”\n"
        ).encode(),
    )
    state.save_upload("asset", "images_flow/001.png", b"png")

    snapshot = state.start_flow_queue()
    assert snapshot["status"] == "queued"
    assert snapshot["pending"] == 1
    item = state.next_flow_prompt()
    assert len(item.pop("lease_id")) == 32
    assert item == {"state": "prompt", "number": 2, "prompt": "Send this prompt."}
    assert state.next_flow_prompt()["state"] == "busy"
    saved = state.save_flow_image(2, TINY_PNG, "image/png")
    assert saved["saved"] == "002.png"
    assert (state.assets_dir / "images_flow" / "002.png").read_bytes() == TINY_PNG
    state.report_flow_result(2, "done")
    assert state.report_flow_result(2, "done")["status"] == "done"
    final = state.flow_queue_snapshot()
    assert final["status"] == "done"
    assert final["completed"] == [2]
    assert final["extension_connected"] is True


def test_flow_scene_requires_a_valid_saved_image_before_it_can_be_completed(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        b"SCENE 001 | 00:00-00:02 | 2 sec\nPROMPT: Keep this result local.\n",
    )
    state.start_flow_queue()
    assert state.next_flow_prompt()["number"] == 1

    with pytest.raises(ValueError, match="ещё не сохранено"):
        state.report_flow_result(1, "done")
    with pytest.raises(ValueError, match="формат Flow-изображения"):
        state.save_flow_image(1, b"not an image", "image/png")
    assert state.flow_queue_snapshot()["current"] == 1

    result = state.save_flow_image(1, TINY_PNG, "image/png")
    assert result == {"number": 1, "saved": "001.png", "already_saved": False}
    assert state.report_flow_result(1, "done")["status"] == "done"
    assert state.state_snapshot()["scenes"][0]["image"] == "001.png"


def test_flow_queue_can_requeue_a_current_scene_after_tab_reload(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        b"SCENE 001 | 00:00-00:02 | 2 sec\nPROMPT: Retry me.\n",
    )
    state.start_flow_queue()
    first = state.next_flow_prompt()
    assert first["number"] == 1

    state.retry_current_flow()
    snapshot = state.flow_queue_snapshot()
    assert snapshot["current"] is None
    assert snapshot["pending"] == 1
    again = state.next_flow_prompt()
    assert {k: v for k, v in again.items() if k != "lease_id"} == {k: v for k, v in first.items() if k != "lease_id"}
    assert again["lease_id"] != first["lease_id"]  # a new lease for the requeued scene


def test_flow_explicit_failure_moves_scene_to_tail_and_retries_once_after_cooldown(tmp_path):
    """1.15.54: the retry has its own 60 s timer and the other scenes go on; a retry that fails again
    moves the scene to the end of the queue (one more pass), instead of ending it at once."""
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        (
            "SCENE 001 | 00:00–00:02 | 2 sec\nPROMPT: First scene.\n"
            "SCENE 002 | 00:02–00:04 | 2 sec\nPROMPT: Second scene.\n"
            "SCENE 003 | 00:04–00:06 | 2 sec\nPROMPT: Third scene.\n"
        ).encode(),
    )
    state.start_flow_queue()
    first = state.next_flow_prompt()
    assert first["number"] == 1

    reported = state.report_flow_result(
        1, "error", "Google Flow reported: image generation failed.", retryable=True, attempt=0
    )
    assert reported["retry_scheduled"] is True
    assert reported["retry_after_seconds"] == web_server.FLOW_RETRY_DELAY_SECONDS
    assert reported["pending"] == 3
    assert reported["errors"] == 0

    duplicate = state.report_flow_result(
        1, "error", "Google Flow reported: image generation failed.", retryable=True, attempt=0
    )
    assert duplicate["duplicate"] is True
    assert duplicate["pending"] == 3
    assert duplicate["retry_scheduled"] is True

    # The other scenes are not held back by the retry's timer.
    assert state.next_flow_prompt()["number"] == 2
    state.report_flow_result(2, "error", "Known terminal test error.", retryable=False, attempt=0)
    assert state.next_flow_prompt()["number"] == 3
    state.report_flow_result(3, "error", "Known terminal test error.", retryable=False, attempt=0)
    waiting = state.next_flow_prompt()
    assert waiting["state"] == "waiting"
    assert waiting["retry_number"] == 1
    assert 1 <= waiting["retry_after_seconds"] <= web_server.FLOW_RETRY_DELAY_SECONDS

    # Skip the production timer in the unit test; the retry is then due.
    with state.flow_lock:
        for row in state.flow_pending:
            row["ready_at"] = time.monotonic() - 1

    retry = state.next_flow_prompt()
    assert retry["state"] == "prompt"
    assert retry["number"] == 1
    assert retry["attempts"] == 1
    assert retry["max_retries"] == 1
    failed_again = state.report_flow_result(
        1, "error", "Google Flow still reports generation failed.", retryable=True, attempt=1
    )
    # The automatic retry failed too: the scene goes to the end of the queue as pass 1 of 3.
    assert failed_again["requeued"] is True
    assert failed_again["retry_scheduled"] is True
    assert failed_again["pending"] == 1
    final = state.flow_queue_snapshot()
    assert [row["number"] for row in final["errors"]] == [2, 3]
    assert final["requeued"] == [{"number": 1, "requeue_count": 1, "message": "Google Flow still reports generation failed."}]
    assert state.report_flow_result(
        1, "error", "Google Flow still reports generation failed.", retryable=True, attempt=1
    )["duplicate"] is True
    assert len(state.flow_queue_snapshot()["errors"]) == 2


def test_flow_ambiguous_or_unconfirmed_error_is_not_automatically_retried(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        (
            "SCENE 001 | 00:00–00:02 | 2 sec\nPROMPT: First scene.\n"
            "SCENE 002 | 00:02–00:04 | 2 sec\nPROMPT: Second scene.\n"
        ).encode(),
    )
    state.start_flow_queue()
    state.next_flow_prompt()

    result = state.report_flow_result(1, "error", "Timeout; launch status is ambiguous.", retryable=False)
    assert result["retry_scheduled"] is False
    assert result["pending"] == 1
    assert result["errors"] == 1
    assert state.next_flow_prompt()["number"] == 2


def test_flow_http_api_allows_only_extension_cors_and_runs_queue(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        b"SCENE 001 | 00:00-00:02 | 2 sec\nPROMPT: Visible browser prompt.\n",
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    extension_origin = "chrome-extension://test-extension"
    try:
        preflight = Request(
            base + "/api/flow/report",
            method="OPTIONS",
            headers={
                "Origin": extension_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        with urlopen(preflight) as response:
            assert response.status == 204
            assert response.headers["Access-Control-Allow-Origin"] == extension_origin
            assert response.headers["Access-Control-Allow-Private-Network"] == "true"

        start = Request(base + "/api/flow/queue", data=b"{}", method="POST", headers={"Content-Type": "application/json"})
        with urlopen(start) as response:
            assert json.loads(response.read())["status"] == "queued"

        next_prompt = Request(base + "/api/flow/next", headers={"Origin": extension_origin})
        with urlopen(next_prompt) as response:
            assert response.headers["Access-Control-Allow-Origin"] == extension_origin
            payload = json.loads(response.read())
        assert len(payload.pop("lease_id")) == 32
        assert payload == {"state": "prompt", "number": 1, "prompt": "Visible browser prompt."}

        image = Request(
            base + "/api/flow/image?number=1",
            data=TINY_PNG,
            method="POST",
            headers={"Origin": extension_origin, "Content-Type": "image/png"},
        )
        with urlopen(image) as response:
            image_payload = json.loads(response.read())
            assert response.headers["Access-Control-Allow-Origin"] == extension_origin
        assert image_payload["saved"] == "001.png"
        assert (state.assets_dir / "images_flow" / "001.png").read_bytes() == TINY_PNG

        report = Request(
            base + "/api/flow/report",
            data=json.dumps({"number": 1, "result": "done"}).encode(),
            method="POST",
            headers={"Origin": extension_origin, "Content-Type": "application/json"},
        )
        with urlopen(report) as response:
            assert json.loads(response.read())["status"] == "done"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_google_login_and_generation_are_manual_only(tmp_path):
    state = WebState(tmp_path / "workspace")
    with pytest.raises(ValueError, match="обычном браузере"):
        state.start_signin("flow")
    with pytest.raises(ValueError, match="автоматическую очередь"):
        state.start_task("voice")
    with pytest.raises(ValueError, match="автоматическую очередь"):
        state.start_task("flow")


def test_voice_queue_uses_narration_only_skips_zero_duration_and_saves_by_scene_number(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        (
            "Сцена 001 — 00:00–00:05 (5 сек.)\n"
            "Narration excerpt: This narration is already complete.\n"
            "IMAGE PROMPT — ENGLISH:\nA completely different visual prompt for scene one.\n"
            "Сцена 002 — 00:05–00:10 (5 сек.)\n"
            "Narration excerpt: Marcus walks toward the frontier gate.\n"
            "IMAGE PROMPT — ENGLISH:\nA visual prompt that must never enter TTS.\n"
            "Сцена 097 — 00:10–00:10 (0 сек.)\n"
            "Narration excerpt: This zero-duration scene must be skipped.\n"
            "IMAGE PROMPT — ENGLISH:\nA closing still."
        ).encode("utf-8"),
    )
    old_wav = b"RIFF" + (28).to_bytes(4, "little") + b"WAVE" + bytes(20)
    state.save_upload("asset", "audio_ai_studio/001.wav", old_wav)

    queued = state.start_voice_queue({"voice_name": "Kore", "direction": "Warm documentary narration."})
    assert queued["pending"] == 1
    assert queued["voice_name"] == "Kore"
    assert queued["model"] == "gemini-2.5-pro-preview-tts"
    assert queued["skipped_existing"] == 1
    assert queued["skipped_zero_duration"] == [97]

    item = state.next_voice_item()
    assert item["state"] == "prompt"
    assert item["number"] == 2
    assert item["scene_numbers"] == [2]
    assert item["range_label"] == "002"
    assert item["voice_name"] == "Kore"
    assert item["narration"] == "Marcus walks toward the frontier gate."
    assert item["direction"] == "Warm documentary narration."
    assert "Marcus walks toward the frontier gate." in item["speech_text"]
    assert "visual prompt" not in item["speech_text"].lower()
    assert "This zero-duration scene" not in item["speech_text"]
    assert "Narration:" not in item["speech_text"]
    assert item["speech_text"].replace("<short pause> ", "") == item["narration"]
    assert "prompt" not in item

    wav = tiny_wav(1)
    result = state.report_voice_batch_result(
        item["batch_id"], "done", language="en",
        segments=[{"number": 2, "audio_base64": base64.b64encode(wav).decode("ascii"), "mime": "audio/wav", "ext": "wav"}],
        split_quality="clear",
    )
    saved = state.assets_dir / "audio_ai_studio" / "002.wav"
    assert saved.read_bytes() == wav
    assert result["saved"] == ["audio_ai_studio/002.wav"]
    assert result["status"] == "done"
    assert state.state_snapshot()["scenes"][1]["audio"] == "002.wav"


@pytest.mark.parametrize("selected", ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"])
def test_voice_queue_accepts_selected_tts_model_and_rejects_unknown_model(tmp_path, selected):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        "Сцена 01 — 00:00–00:03 (3 сек.)\nNarration excerpt: A clear model-selection test. The second sentence stays literal.\nIMAGE PROMPT — ENGLISH:\nNot for TTS.".encode("utf-8"),
    )
    snapshot = state.start_voice_queue({"voice_name": "Kore", "model": selected})
    assert snapshot["model"] == selected
    item = state.next_voice_item()
    assert item["model"] == selected
    assert item["speech_text"] == item["narration"] == "A clear model-selection test. The second sentence stays literal."
    model_options = state.state_snapshot()["voice_models"]
    exposed = {model["id"] for model in model_options}
    assert [model["id"] for model in model_options if model["default"]] == ["gemini-2.5-pro-preview-tts"]
    assert exposed == {
        "gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts", "gemini-3.1-flash-tts-preview",
        "gemini-2.5-pro-preview-tts", "gemini-2.5-flash-preview-tts",
    }

    invalid = WebState(tmp_path / "invalid")
    invalid.save_upload(
        "master", "master.txt",
        "Сцена 01 — 00:00–00:03 (3 сек.)\nNarration excerpt: Another line.\nIMAGE PROMPT — ENGLISH:\nNot for TTS.".encode("utf-8"),
    )
    with pytest.raises(ValueError, match="неизвестная модель"):
        invalid.start_voice_queue({"model": "gemini-3.8-flash"})


def test_bilingual_voice_queue_translates_offline_and_saves_one_track_per_scene_from_matching_batches(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        (
            "Сцена 001 — 00:00–00:03 (3 сек.)\nNarration excerpt: The first line stays in English.\nIMAGE PROMPT — ENGLISH:\nVisual-only.\n"
            "Сцена 002 — 00:03–00:06 (3 сек.)\nNarration excerpt: The second line also stays in English.\nIMAGE PROMPT — ENGLISH:\nVisual-only."
        ).encode("utf-8"),
    )
    translated_inputs = []
    def fake_translate(values, language):
        collected = list(values)
        translated_inputs.extend(collected)
        return [f"{language.upper()}: {value}" for value in collected]
    monkeypatch.setattr(web_server, "translate_english", fake_translate)
    monkeypatch.setattr(web_server, "is_language_installed", lambda _code: True)

    options = {
        "translate_to_russian": True,
        "voice_name": "Kore",
        "model": "gemini-3.8-flash-tts",
    }
    plan = state.plan_voice_queue(options)
    assert plan["total_tracks"] == 4
    assert plan["request_total"] == 2
    assert plan["per_language_requests"] == {"en": 1, "ru": 1}
    assert [batch["range_label"] for batch in plan["batches"]] == ["001–002", "001–002"]
    queued = state.start_voice_queue({**options, "plan_token": plan["plan_token"]})
    assert queued["total"] == 4
    assert queued["pending"] == 2
    assert queued["total_requests"] == 2
    assert queued["languages"] == ["en", "ru"]
    assert translated_inputs == ["The first line stays in English.", "The second line also stays in English."]
    items = []
    while state.voice_pending:
        item = state.next_voice_item()
        assert item["state"] == "prompt"
        assert item["scene_numbers"] == [1, 2]
        assert item["range_label"] == "001–002"
        items.append(item)
        if item["language"] == "en":
            assert item["narration"] == "The first line stays in English.\n\nThe second line also stays in English."
            assert item["speech_text"] == item["narration"]
            assert [scene["narration"] for scene in item["scenes"]] == translated_inputs[:0] + [
                "The first line stays in English.", "The second line also stays in English."
            ]
        else:
            assert item["language"] == "ru"
            assert item["narration"] == "RU: The first line stays in English.\n\nRU: The second line also stays in English."
            assert item["speech_text"] == item["narration"]
            assert item["model"] == "gemini-3.8-flash-tts"
        wav = tiny_wav(3)
        state.report_voice_batch_result(
            item["batch_id"], "done", language=item["language"],
            segments=[{"number": number, "audio_base64": base64.b64encode(wav).decode("ascii"), "mime": "audio/wav", "ext": "wav"} for number in item["scene_numbers"]],
            split_quality="clear",
        )

    assert [(item["language"], item["scene_numbers"]) for item in items] == [("en", [1, 2]), ("ru", [1, 2])]
    for number in (1, 2):
        assert (state.assets_dir / "audio_ai_studio" / f"{number:03d}.wav").read_bytes() == wav
        assert (state.assets_dir / "audio_ai_studio" / "ru" / f"{number:03d}.wav").read_bytes() == wav
    snapshot = state.state_snapshot()
    assert snapshot["scenes"][0]["audio"] == "001.wav"
    assert snapshot["scenes"][0]["audio_ru"] == "audio_ai_studio/ru/001.wav"
    assert snapshot["scenes"][0]["narration_ru"] == "RU: The first line stays in English."
    assert len(snapshot["voice_queue"]["completed"]) == 4
    assert snapshot["voice_queue"]["completed_batches"] == 2


def test_russian_audio_does_not_satisfy_english_track_matching(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        "Сцена 001 — 00:00–00:03 (3 сек.)\nNarration excerpt: Same scene.\nIMAGE PROMPT — ENGLISH:\nVisual-only.".encode("utf-8"),
    )
    state.save_upload("asset", "audio_ai_studio/ru/001.wav", b"ru audio")
    snapshot = state.state_snapshot()
    assert snapshot["scenes"][0]["audio"] == ""
    assert snapshot["scenes"][0]["audio_ru"] == "audio_ai_studio/ru/001.wav"


def test_voice_queue_holds_unconfirmed_scene_until_user_confirms_retry(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        "Сцена 01 — 00:00–00:03 (3 сек.)\nNarration excerpt: A short voice line.\nIMAGE PROMPT — ENGLISH:\nVisual-only.".encode("utf-8"),
    )
    state.start_voice_queue({"voice_name": "Puck"})
    item = state.next_voice_item()
    assert item["state"] == "prompt"
    held = state.report_voice_batch_result(item["batch_id"], "error", language="en", message="No new audio was captured.")
    assert held["status"] == "error_hold"
    assert held["current"] == 1
    assert held["pending"] == 0
    assert state.next_voice_item()["state"] == "error_hold"

    retried = state.retry_held_voice_scene()
    assert retried["status"] == "queued"
    assert retried["current"] is None
    assert retried["pending"] == 1
    assert state.next_voice_item()["number"] == 1


def test_voice_queue_persists_active_scene_as_held_after_server_restart(tmp_path):
    workspace = tmp_path / "workspace"
    state = WebState(workspace)
    state.save_upload(
        "master", "master.txt",
        "Сцена 01 — 00:00–00:03 (3 сек.)\nNarration excerpt: A line in progress.\nIMAGE PROMPT — ENGLISH:\nVisual-only.".encode("utf-8"),
    )
    state.start_voice_queue({"voice_name": "Charon"})
    assert state.next_voice_item()["state"] == "prompt"
    assert state.voice_hold_path.is_file()

    restarted = WebState(workspace)
    snapshot = restarted.voice_queue_snapshot()
    assert snapshot["status"] == "error_hold"
    assert snapshot["current"] == 1
    assert restarted.next_voice_item()["state"] == "error_hold"
    assert "restarted" in snapshot["errors"][0]["message"]


def test_voice_queue_migrates_legacy_held_combined_prompt_into_scene_and_speech_fields(tmp_path):
    workspace = tmp_path / "workspace"
    state = WebState(workspace)
    state.save_upload(
        "master", "master.txt",
        "Сцена 01 — 00:00–00:03 (3 сек.)\nNarration excerpt: One line only.\nIMAGE PROMPT — ENGLISH:\nNot for TTS.".encode("utf-8"),
    )
    legacy_direction = "Warm, careful delivery."
    legacy_narration = "One line only."
    state.voice_hold_path.write_text(json.dumps({"current": {
        "number": 1,
        "narration": legacy_narration,
        "prompt": f"{legacy_direction}\n\nNarration:\n{legacy_narration}",
        "voice_name": "Charon",
        "model": "gemini-2.5-pro-preview-tts",
    }}), encoding="utf-8")

    restored = WebState(workspace)
    held = restored.voice_current
    assert held["direction"] == legacy_direction
    assert held["speech_text"] == legacy_narration
    assert "prompt" in held  # old hold stays safe; new content script ignores the combined field
    assert restored.voice_queue_snapshot()["status"] == "error_hold"


def test_voice_api_routes_support_extension_cors_and_report_saved_audio(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        "Сцена 01 — 00:00–00:03 (3 сек.)\nNarration excerpt: A clear voice starts here.\nIMAGE PROMPT — ENGLISH:\nA visual-only prompt.".encode("utf-8"),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = "chrome-extension://example-extension"
    base = f"http://127.0.0.1:{server.server_port}"
    wav = b"RIFF" + (28).to_bytes(4, "little") + b"WAVE" + bytes([2]) * 20
    try:
        options = {"voice_name": "Charon"}
        plan_request = Request(
            base + "/api/voice/plan", data=json.dumps(options).encode("utf-8"),
            method="POST", headers={"Origin": origin, "Content-Type": "application/json"},
        )
        with urlopen(plan_request) as response:
            assert response.headers["Access-Control-Allow-Origin"] == origin
            plan = json.loads(response.read())
        assert plan["request_total"] == 1 and plan["total_tracks"] == 1

        start = Request(
            base + "/api/voice/queue", data=json.dumps({**options, "plan_token": plan["plan_token"]}).encode("utf-8"),
            method="POST", headers={"Origin": origin, "Content-Type": "application/json"},
        )
        with urlopen(start) as response:
            assert response.headers["Access-Control-Allow-Origin"] == origin
            assert json.loads(response.read())["pending"] == 1

        next_item = Request(base + "/api/voice/next", headers={"Origin": origin})
        with urlopen(next_item) as response:
            item = json.loads(response.read())
        assert item["state"] == "prompt" and item["scene_numbers"] == [1]

        report_data = {
            "batch_id": item["batch_id"], "language": "en", "result": "done", "split_quality": "clear",
            "segments": [{"number": 1, "audio_base64": base64.b64encode(tiny_wav(2)).decode(), "mime": "audio/wav", "ext": "wav"}],
        }
        report = Request(
            base + "/api/voice/report-batch", data=json.dumps(report_data).encode(),
            method="POST", headers={"Origin": origin, "Content-Type": "application/json"},
        )
        with urlopen(report) as response:
            payload = json.loads(response.read())
        assert payload["status"] == "done"
        assert payload["saved"] == ["audio_ai_studio/001.wav"]
        assert (state.assets_dir / "audio_ai_studio" / "001.wav").read_bytes() == tiny_wav(2)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_extension_health_probe_is_minimal_and_cors_enabled_without_touching_queue_status(tmp_path):
    state = WebState(tmp_path / "workspace")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = "chrome-extension://health-probe"
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        request = Request(base + "/api/extension/health", headers={"Origin": origin})
        with urlopen(request) as response:
            payload = json.loads(response.read())
            assert response.headers["Access-Control-Allow-Origin"] == origin
        assert payload == {"ok": True, "service": "FlowBatch Studio"}
        assert state.voice_last_seen == 0

        preflight = Request(
            base + "/api/extension/health", method="OPTIONS",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
        )
        with urlopen(preflight) as response:
            assert response.status == 204
            assert response.headers["Access-Control-Allow-Origin"] == origin
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_safe_relative_rejects_parent_and_absolute_paths():
    for path in ("../outside.txt", "folder/../../outside.txt", "/etc/passwd", ""):
        with pytest.raises(ValueError):
            _safe_relative(path)


def test_zip_upload_extracts_within_assets_and_rejects_traversal(tmp_path):
    state = WebState(tmp_path / "workspace")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("images/scene_001.png", b"image-data")
        zipped.writestr("audio/001.wav", b"audio-data")
    result = state.save_upload("asset", "materials.zip", archive.getvalue())
    assert result["extracted"] == 2
    assert (state.assets_dir / "images" / "scene_001.png").read_bytes() == b"image-data"
    assert (state.assets_dir / "audio" / "001.wav").read_bytes() == b"audio-data"

    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as zipped:
        zipped.writestr("../../escape.txt", b"no")
    with pytest.raises(ValueError):
        state.save_upload("asset", "bad.zip", bad.getvalue())
    assert not (tmp_path / "escape.txt").exists()


def _seed_two_scene_generated_media(state: WebState) -> None:
    state.save_upload(
        "master", "master.txt",
        (
            "SCENE 001 | 00:00–00:02 | 2 sec\nPROMPT: First image.\nNarration excerpt: First narration.\n"
            "SCENE 002 | 00:02–00:04 | 2 sec\nPROMPT: Second image.\nNarration excerpt: Second narration.\n"
        ).encode(),
    )
    for name, payload in (
        ("images_flow/001.png", b"flow-image-1"),
        ("images_flow/002.webp", b"flow-image-2"),
        ("images/001.png", b"manual-image-1"),
        ("audio_ai_studio/001.wav", b"generated-en-1"),
        ("audio_ai_studio/ru/001.wav", b"generated-ru-1"),
        ("audio_ai_studio/002.wav", b"generated-en-2"),
        ("audio/001.wav", b"manual-audio-1"),
    ):
        state.save_upload("asset", name, payload)
    state.output_dir.mkdir(parents=True, exist_ok=True)
    (state.output_dir / "final_video.mp4").write_bytes(b"render")


def test_generated_media_deletion_is_per_scene_and_never_removes_manual_assets_or_renders(tmp_path):
    state = WebState(tmp_path / "workspace")
    _seed_two_scene_generated_media(state)

    before = state.state_snapshot()
    assert before["scenes"][0]["image_generated"] is True
    assert before["scenes"][0]["audio_generated"] is True
    assert before["scenes"][0]["audio_ru_generated"] is True
    assert before["assets"]["generated_images"] == 2
    assert before["assets"]["generated_audio"] == 3

    image_result = state.delete_generated_media("images", 1)
    assert image_result == {"kind": "images", "number": 1, "deleted": 1, "files": ["images_flow/001.png"]}
    assert not (state.assets_dir / "images_flow" / "001.png").exists()
    assert (state.assets_dir / "images_flow" / "002.webp").is_file()
    assert (state.assets_dir / "images" / "001.png").read_bytes() == b"manual-image-1"
    assert (state.output_dir / "final_video.mp4").read_bytes() == b"render"

    audio_result = state.delete_generated_media("audio", 1)
    assert audio_result["kind"] == "audio" and audio_result["number"] == 1
    assert audio_result["deleted"] == 2
    assert set(audio_result["files"]) == {"audio_ai_studio/001.wav", "audio_ai_studio/ru/001.wav"}
    assert not (state.assets_dir / "audio_ai_studio" / "001.wav").exists()
    assert not (state.assets_dir / "audio_ai_studio" / "ru" / "001.wav").exists()
    assert (state.assets_dir / "audio_ai_studio" / "002.wav").is_file()
    assert (state.assets_dir / "audio" / "001.wav").read_bytes() == b"manual-audio-1"
    assert (state.output_dir / "final_video.mp4").is_file()

    after = state.state_snapshot()
    assert after["scenes"][0]["image_generated"] is False
    assert after["scenes"][0]["audio_generated"] is False
    assert after["scenes"][0]["audio_ru_generated"] is False
    assert after["assets"]["generated_images"] == 1
    assert after["assets"]["generated_audio"] == 1
    assert state.flow_status == "idle"
    assert state.voice_status == "idle"


def test_bulk_generated_media_deletion_is_scoped_and_busy_queues_are_protected(tmp_path):
    state = WebState(tmp_path / "workspace")
    _seed_two_scene_generated_media(state)

    with state.flow_lock:
        state.flow_status = "running"
        state.flow_current = {"number": 2, "prompt": "active"}
    with pytest.raises(RuntimeError, match="очередь Flow"):
        state.delete_generated_media("images")
    assert (state.assets_dir / "images_flow" / "001.png").is_file()
    with state.flow_lock:
        state.flow_status = "idle"
        state.flow_current = None

    with state.voice_lock:
        state.voice_status = "running"
        state.voice_current = {"number": 2, "language": "en"}
    with pytest.raises(RuntimeError, match="очередь AI Studio"):
        state.delete_generated_media("audio")
    assert (state.assets_dir / "audio_ai_studio" / "001.wav").is_file()
    with state.voice_lock:
        state.voice_status = "idle"
        state.voice_current = None

    image_result = state.delete_generated_media("images")
    audio_result = state.delete_generated_media("audio")
    assert image_result["deleted"] == 2
    assert audio_result["deleted"] == 3
    assert not (state.assets_dir / "images_flow").exists()
    assert not (state.assets_dir / "audio_ai_studio").exists()
    assert (state.assets_dir / "images" / "001.png").is_file()
    assert (state.assets_dir / "audio" / "001.wav").is_file()
    assert (state.output_dir / "final_video.mp4").is_file()


def test_project_create_select_and_permanent_delete_require_exact_name_and_switch_safely(tmp_path):
    state = WebState(tmp_path / "workspace")
    default_dir = state.project_dir
    default_slug = state.current_slug
    created = state.create_project("Экспериментальный проект")
    created_dir = state.projects_root / created["slug"]
    assert state.current_slug == created["slug"]
    assert (created_dir / "assets").is_dir()
    with pytest.raises(ValueError, match="уже существует"):
        state.create_project("Экспериментальный проект")

    state.save_upload("master", "master.txt", b"SCENE 001 | 00:00-00:01 | 1 sec\nPROMPT: Test.\n")
    (state.output_dir / "generated.mp4").write_bytes(b"project output")
    assert state.open_project(default_slug)["slug"] == default_slug
    assert state.open_project(created["slug"])["slug"] == created["slug"]

    with pytest.raises(ValueError, match="не совпадает"):
        state.delete_project(created["slug"], "wrong name")
    assert created_dir.is_dir()
    result = state.delete_project(created["slug"], "Экспериментальный проект")
    assert result["deleted"] == {"name": "Экспериментальный проект", "slug": created["slug"]}
    assert not created_dir.exists()
    assert state.current_slug == default_slug
    assert state.project_dir == default_dir

    final_result = state.delete_project(default_slug, "Мой проект")
    assert not default_dir.exists()
    assert final_result["project"]["slug"] != default_slug
    assert final_result["project"]["name"].startswith("Новый проект")
    assert state.project_dir.is_dir()
    assert state.current_slug in {item["slug"] for item in state.project_list()}


def test_project_deletion_is_blocked_during_active_work(tmp_path):
    state = WebState(tmp_path / "workspace")
    project_slug = state.current_slug
    project_dir = state.project_dir
    with state.flow_lock:
        state.flow_status = "running"
        state.flow_current = {"number": 1, "prompt": "active"}
    with pytest.raises(RuntimeError, match="Очередь Flow ещё работает"):
        state.select_project("Не переключать во время очереди")
    with pytest.raises(RuntimeError, match="очередь Flow"):
        state.delete_project(project_slug, "Мой проект")
    assert project_dir.is_dir()
    with state.flow_lock:
        state.flow_status = "idle"
        state.flow_current = None

    with state.jobs.lock:
        state.jobs.current["running"] = True
    try:
        with pytest.raises(RuntimeError, match="текущей задачи"):
            state.delete_project(project_slug, "Мой проект")
        assert project_dir.is_dir()
    finally:
        with state.jobs.lock:
            state.jobs.current["running"] = False


def test_project_and_media_lifecycle_http_endpoints(tmp_path):
    state = WebState(tmp_path / "workspace")
    default_slug = state.current_slug
    state.save_upload("asset", "images_flow/001.png", b"generated-image")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def post(path: str, payload: dict) -> dict:
        request = Request(
            base + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request) as response:
            return json.loads(response.read())

    try:
        deleted = post("/api/assets/delete", {"kind": "images", "number": 1})
        assert deleted["deleted"] == 1
        assert not (state.assets_dir / "images_flow" / "001.png").exists()

        created = post("/api/project/create", {"name": "HTTP project"})
        slug = created["project"]["slug"]
        assert state.current_slug == slug
        removed = post("/api/project/delete", {"slug": slug, "confirmation": "HTTP project"})
        assert removed["deleted"]["slug"] == slug
        assert state.current_slug == default_slug
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_open_project_uses_the_existing_folder_slug_even_if_display_name_differs(tmp_path):
    state = WebState(tmp_path / "workspace")
    created = state.create_project("Original folder name")
    folder = state.projects_root / created["slug"]
    meta_path = folder / "project.json"
    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    metadata["name"] = "Friendly display name"
    meta_path.write_text(json.dumps(metadata), encoding="utf-8")

    opened = state.open_project(created["slug"])
    assert opened == {"name": "Friendly display name", "slug": created["slug"]}
    assert state.project_dir == folder
    assert len([item for item in state.project_list() if item["name"] == "Friendly display name"]) == 1


def test_generated_media_delete_refuses_a_symlink_outside_the_project(tmp_path):
    state = WebState(tmp_path / "workspace")
    outside = tmp_path / "outside-media"
    outside.mkdir()
    protected_file = outside / "001.png"
    protected_file.write_bytes(b"do not delete")
    link = state.assets_dir / "images_flow"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Directory symlinks are not available here: {exc}")

    with pytest.raises(ValueError, match="вне assets"):
        state.delete_generated_media("images")
    assert protected_file.read_bytes() == b"do not delete"


def _scene_block(number: int, narration: str, seconds: int = 2) -> str:
    start = (number - 1) * seconds
    end = number * seconds
    return (
        f"Сцена {number:03d} — {start // 60:02d}:{start % 60:02d}–{end // 60:02d}:{end % 60:02d} ({seconds} сек.)\n"
        f"Narration excerpt: {narration}\n"
        "IMAGE PROMPT — ENGLISH:\nVisual-only.\n"
    )


def test_voice_plan_batches_many_scenes_into_a_few_balanced_requests(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        "".join(
            _scene_block(number, f"This is scene number {number} with a short narration line for batching.")
            for number in range(1, 61)
        ).encode("utf-8"),
    )
    plan = state.plan_voice_queue({"model": "gemini-3.8-flash-tts"})
    assert plan["total_tracks"] == 60
    assert 2 <= plan["request_total"] <= 4
    covered = [number for batch in plan["batches"] for number in batch["scene_numbers"]]
    assert covered == list(range(1, 61))
    assert all(batch["scene_count"] <= 25 for batch in plan["batches"])
    assert plan["batches"][0]["range_label"].count("–") == 1


def test_voice_plan_rejects_a_stale_token_and_long_single_scene_text(tmp_path):
    workspace = tmp_path / "workspace"
    state = WebState(workspace)
    state.save_upload("master", "master.txt", _scene_block(1, "A short first line.").encode("utf-8"))
    plan = state.plan_voice_queue({"voice_name": "Puck"})
    state.save_upload("master", "master.txt", _scene_block(1, "A different first line after replan.").encode("utf-8"))
    with pytest.raises(ValueError, match="план озвучки изменился|План озвучки изменился"):
        state.start_voice_queue({"voice_name": "Puck", "plan_token": plan["plan_token"]})

    long_state = WebState(tmp_path / "long")
    long_state.save_upload(
        "master", "master.txt",
        _scene_block(1, " ".join(["narration"] * 600)).encode("utf-8"),
    )
    with pytest.raises(ValueError, match="слишком длинная"):
        long_state.plan_voice_queue({"voice_name": "Puck"})


def test_group_report_requires_every_scene_wav_and_never_writes_partial_files(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        (_scene_block(1, "First grouped line.") + _scene_block(2, "Second grouped line.")).encode("utf-8"),
    )
    state.start_voice_queue({"model": "gemini-3.8-flash-tts"})
    item = state.next_voice_item()
    assert item["scene_numbers"] == [1, 2]
    wav = tiny_wav(7)
    encoded = base64.b64encode(wav).decode("ascii")
    with pytest.raises(ValueError, match="ровно один разделённый WAV"):
        state.report_voice_batch_result(item["batch_id"], "done", language="en", segments=[{"number": 1, "audio_base64": encoded}])
    with pytest.raises(ValueError, match="не совпадает с диапазоном"):
        state.report_voice_batch_result(
            item["batch_id"], "done", language="en",
            segments=[{"number": number, "audio_base64": encoded} for number in (1, 3)],
        )
    assert not (state.assets_dir / "audio_ai_studio" / "001.wav").exists()
    assert not (state.assets_dir / "audio_ai_studio" / "002.wav").exists()

    (state.assets_dir / "audio_ai_studio").mkdir(parents=True, exist_ok=True)
    (state.assets_dir / "audio_ai_studio" / "002.wav").write_bytes(b"manual upload")
    with pytest.raises(ValueError, match="не будет перезаписан"):
        state.report_voice_batch_result(
            item["batch_id"], "done", language="en",
            segments=[{"number": number, "audio_base64": encoded} for number in (1, 2)],
        )
    assert (state.assets_dir / "audio_ai_studio" / "002.wav").read_bytes() == b"manual upload"
    assert not (state.assets_dir / "audio_ai_studio" / "001.wav").exists()


def test_held_group_retry_only_resubmits_scenes_without_saved_wav(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        "".join(_scene_block(number, f"Grouped line {number}.") for number in (1, 2, 3)).encode("utf-8"),
    )
    state.start_voice_queue({"model": "gemini-3.8-flash-tts"})
    item = state.next_voice_item()
    held = state.report_voice_batch_result(
        item["batch_id"], "error", language="en",
        message="Не удалось надёжно найти паузы для разделения группы.",
    )
    assert held["status"] == "error_hold"
    assert held["current_start"] == 1 and held["current_end"] == 3
    assert held["errors"][0]["scene_numbers"] == [1, 2, 3]
    assert state.next_voice_item()["state"] == "error_hold"

    (state.assets_dir / "audio_ai_studio").mkdir(parents=True, exist_ok=True)
    (state.assets_dir / "audio_ai_studio" / "002.wav").write_bytes(tiny_wav(4))

    retried = state.retry_held_voice_scene()
    assert retried["status"] == "queued"
    assert retried["current"] is None
    assert retried["pending"] == 1
    resumed = state.next_voice_item()
    assert resumed["scene_numbers"] == [1, 3]
    assert resumed["scenes"][0]["narration"] == "Grouped line 1."
    assert resumed["scenes"][1]["narration"] == "Grouped line 3."
    assert resumed["narration"] == "Grouped line 1.\n\nGrouped line 3."


def test_restarted_server_restores_the_whole_held_group(tmp_path):
    workspace = tmp_path / "workspace"
    state = WebState(workspace)
    state.save_upload(
        "master", "master.txt",
        (_scene_block(1, "Restored first line.") + _scene_block(2, "Restored second line.")).encode("utf-8"),
    )
    state.start_voice_queue({"model": "gemini-3.8-flash-tts"})
    item = state.next_voice_item()
    assert item["scene_numbers"] == [1, 2]

    restarted = WebState(workspace)
    snapshot = restarted.voice_queue_snapshot()
    assert snapshot["status"] == "error_hold"
    assert snapshot["current_scene_numbers"] == [1, 2]
    assert snapshot["current_start"] == 1 and snapshot["current_end"] == 2
    assert "restarted" in snapshot["errors"][0]["message"]
    busy = restarted.next_voice_item()
    assert busy["state"] == "error_hold"


def test_busy_port_gives_actionable_message_instead_of_raw_socket_error(tmp_path):
    import socket

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]
    try:
        with pytest.raises(RuntimeError) as info:
            web_server.serve("127.0.0.1", busy_port, workspace=tmp_path / "data", open_browser=False)
        message = str(info.value)
        assert f"порт {busy_port}" in message
        assert "FlowBatchStudio.exe снова" in message
        assert "excludedportrange" in message
    finally:
        blocker.close()


def test_default_port_falls_back_to_the_next_free_local_port_when_one_is_taken(tmp_path):
    import socket

    from flowbatch import web_server

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]
    server = None
    try:
        server, chosen = web_server._bind_first_free_port("127.0.0.1", busy_port, explicit=False)
        assert chosen != busy_port
        assert chosen in web_server.LOCAL_PORTS
    finally:
        if server is not None:
            server.server_close()
        blocker.close()


def test_explicit_port_is_never_changed_silently(tmp_path):
    import socket

    from flowbatch import web_server

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]
    try:
        with pytest.raises(RuntimeError):
            web_server._bind_first_free_port("127.0.0.1", busy_port, explicit=True)
    finally:
        blocker.close()


# ---- 1.15.49: Flow lease (lease_id) ------------------------------------------------------------

def _flow_state_with_one_scene(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", b"SCENE 001 | 00:00-00:02 | 2 sec\nPROMPT: Lease me.\n")
    state.start_flow_queue()
    return state


def test_next_flow_prompt_issues_a_lease_and_the_holder_can_finish(tmp_path):
    state = _flow_state_with_one_scene(tmp_path)
    prompt = state.next_flow_prompt()
    assert prompt["state"] == "prompt"
    assert len(prompt["lease_id"]) == 32
    assert state.next_flow_prompt()["state"] == "busy"          # nobody else gets the scene meanwhile
    failed = state.report_flow_result(1, "error", "tab finished", retryable=False, attempt=0, lease_id=prompt["lease_id"])
    assert failed.get("ignored") is not True
    assert failed["status"] == "done_with_errors"


def test_stale_report_with_a_wrong_lease_changes_nothing(tmp_path):
    state = _flow_state_with_one_scene(tmp_path)
    prompt = state.next_flow_prompt()
    stale = state.report_flow_result(1, "error", "old tab", retryable=False, attempt=0, lease_id="0" * 32)
    assert stale["ignored"] is True and stale["lease_expired"] is True
    snapshot = state.flow_queue_snapshot()
    assert snapshot["current"] == 1 and snapshot["errors"] == []
    assert prompt["lease_id"]  # the real holder still owns the scene


def test_image_from_an_old_lease_is_refused_and_not_written(tmp_path):
    state = _flow_state_with_one_scene(tmp_path)
    state.next_flow_prompt()
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    with pytest.raises(ValueError) as refused:
        state.save_flow_image(1, png, "image/png", lease_id="f" * 32)
    assert getattr(refused.value, "code", "") == "flow_lease_mismatch"
    assert not list((tmp_path / "workspace").rglob("001.png"))  # nothing was written


def test_expired_lease_returns_the_scene_once_then_reports_it(tmp_path):
    state = _flow_state_with_one_scene(tmp_path)
    first = state.next_flow_prompt()
    with state.flow_lock:
        state.flow_lease_expires = time.monotonic() - 1      # the tab went silent
    retry = state.next_flow_prompt()
    assert retry["state"] == "prompt"
    assert retry["number"] == 1 and retry["attempts"] == 1
    assert retry["lease_id"] != first["lease_id"]
    # the old tab wakes up late: its answer is ignored, the new holder keeps the scene
    late = state.report_flow_result(1, "done", attempt=0, lease_id=first["lease_id"])
    assert late["ignored"] is True
    with state.flow_lock:
        state.flow_lease_expires = time.monotonic() - 1
    final = state.next_flow_prompt()
    assert final["state"] == "done_with_errors"
    assert [row["number"] for row in state.flow_queue_snapshot()["errors"]] == [1]


def test_old_extension_without_lease_still_works(tmp_path):
    state = _flow_state_with_one_scene(tmp_path)
    state.next_flow_prompt()
    result = state.report_flow_result(1, "error", "no lease sent", retryable=False, attempt=0)
    assert result["status"] == "done_with_errors"
