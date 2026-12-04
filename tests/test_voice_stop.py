"""A user stop must end the AI Studio group for good: no held "check scene" loop, late answers ignored."""
from pathlib import Path

from flowbatch.pipeline import AutoPipeline
from flowbatch.web_server import WebState

ROOT = Path(__file__).resolve().parents[1]


def _held_group(state):
    batch = {"batch_id": "en-001-002-001-x", "number": 1, "start_number": 1, "end_number": 2,
             "scene_numbers": [1, 2], "language": "en", "narration": "A.", "scenes": []}
    with state.voice_lock:
        state.voice_status = "error_hold"
        state.voice_current = dict(batch)
        state.voice_batches = [{**state._voice_batch_public(batch, "error_hold")}]
        state.voice_pending = []
    return batch


def test_stop_drops_the_held_group_so_check_scene_does_not_come_back(tmp_path):
    state = WebState(tmp_path / "workspace")
    batch = _held_group(state)
    snap = state.stop_voice_queue()
    assert snap["status"] == "stopped"
    assert snap["current"] is None
    assert state.voice_current is None
    assert state.next_voice_item()["state"] == "stopped"
    # Nothing to "retry": the held group is gone, so the normal start is what continues the work.
    import pytest
    with pytest.raises(ValueError, match="Нет удерживаемой группы"):
        state.retry_held_voice_scene()
    assert [row["status"] for row in state.voice_batches] == ["stopped"]
    assert state.voice_batches[0]["batch_id"] == batch["batch_id"]


def test_late_answer_for_a_stopped_group_is_ignored_not_an_error(tmp_path):
    state = WebState(tmp_path / "workspace")
    batch = _held_group(state)
    state.stop_voice_queue()
    snap = state.report_voice_batch_result(batch["batch_id"], "stopped", language="en", message="stop")
    assert snap["status"] == "stopped"
    # An error answer that arrives late is also ignored instead of raising a confusing message.
    state.report_voice_batch_result(batch["batch_id"], "error", language="en", message="late")
    assert state.voice_status == "stopped"


def test_stopping_twice_is_harmless(tmp_path):
    state = WebState(tmp_path / "workspace")
    _held_group(state)
    state.stop_voice_queue()
    snap = state.stop_voice_queue()
    assert snap["status"] == "stopped"


class _Controller:
    def __init__(self):
        self.stopped_steps = []

    def pipeline_plan(self, options):
        return {"needs_images": False, "needs_voice": False, "project_slug": "demo"}

    def pipeline_stop_step(self, step):
        self.stopped_steps.append(step)

    def pipeline_current_project(self):
        return "demo"


def test_stop_while_paused_closes_the_run_and_stops_the_held_queue(tmp_path):
    controller = _Controller()
    runner = AutoPipeline(controller, None, poll_seconds=0.001, navigation_timeout=0.05)
    runner.status = "paused"
    runner.step = "voice"
    snap = runner.stop()
    assert snap["status"] == "stopped"
    assert controller.stopped_steps == ["voice"]


def test_extension_checks_stop_during_every_wait_and_can_press_ai_studio_stop():
    source = (ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    assert "queueIsStopped" not in source
    assert source.count("await throwIfStopped(") >= 4
    assert "async function pressAiStudioStop" in source
    assert "findAiStudioStopButton" in source


def test_stopping_flow_does_not_hold_the_scene_that_blocks_voice_and_automatic_mode(tmp_path):
    # Regression (Telegram screenshot): after «Стоп» the scene in progress stayed "held", so
    # «Запустить» answered "Сначала завершите или разрешите удерживаемую сцену очереди изображений Flow".
    import shutil
    from flowbatch.web_server import WebState as _WebState
    example = ROOT / "examples" / "master_prompt_example.txt"
    state = _WebState(tmp_path / "workspace")
    state.master_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(example, state.master_path)
    state.start_flow_queue()
    state.flow_status = "running"
    state.flow_current = {"number": 1, "prompt": "in progress", "attempts": 0}
    state.stop_flow_queue()
    assert state.flow_current is None
    assert state.flow_status == "stopped"
    plan = state.pipeline_plan({"voice": {"voice_name": "Kore", "model": "gemini-2.5-pro-preview-tts"},
                                "render": {"fps": 60, "encoder": "libx264", "threads": 4}})
    assert plan["needs_voice"] is True
    # Flow can be started again straight away.
    started = state.start_flow_queue()
    assert started["status"] in {"queued", "running"}


def test_late_flow_answers_after_a_stop_are_ignored_not_errors(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.flow_status = "stopped"
    state.flow_current = None
    result = state.report_flow_result(3, "stopped", message="stop")
    assert result["status"] == "stopped"
    result = state.report_flow_result(3, "done")
    assert result.get("ignored") is True
    assert state.save_flow_image(3, b"\x89PNG\r\n\x1a\n" + bytes(64), "image/png").get("ignored") is True
