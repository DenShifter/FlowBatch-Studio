from flowbatch.web_server import WebState

from test_web_server import _scene_block


def test_voice_plan_preview_is_side_effect_free_and_covers_every_scene_group(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.save_upload(
        "master", "master.txt",
        "".join(_scene_block(n, f"Scene {n} has a short narration line for batching.") for n in range(1, 31)).encode("utf-8"),
    )
    plan = state.plan_voice_queue({"model": "gemini-3.8-flash-tts", "translate_to_russian": False})
    assert plan["total_tracks"] == 30
    assert plan["per_language_requests"] == {"en": 2}
    assert [batch["range_label"] for batch in plan["batches"]] == ["001–015", "016–030"]
    assert all(batch["language"] == "en" and batch["status"] == "pending" for batch in plan["batches"])
    # Previewing must not start or alter the queue.
    snapshot = state.voice_queue_snapshot()
    assert snapshot["status"] == "idle"
    assert snapshot["batches"] == []


def test_narration_tab_renders_group_panel_and_per_scene_group_status():
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "webui" / "index.html").read_text(encoding="utf-8")
    for needle in (
        "function renderVoiceBatchPanel(",
        "async function refreshVoicePlanPreview(",
        "function voiceBatchRows(",
        "$('voiceBatchList')",
        "в плане · группа",
        "api('/api/voice/plan'",
        "renderVoiceBatchPanel();refreshVoicePlanPreview();",
    ):
        assert needle in html, needle
