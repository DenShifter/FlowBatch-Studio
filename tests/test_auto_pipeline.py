import json
from pathlib import Path

import pytest

from flowbatch.pipeline import AutoPipeline


class FakeController:
    """Stands in for WebState: each queue reports the statuses it is given, one per poll."""

    def __init__(self, *, needs_images=True, needs_voice=True, images=("queued", "running", "done"),
                 voice=("queued", "done"), render=(("running", ""), ("done", ""))):
        self.needs_images = needs_images
        self.needs_voice = needs_voice
        self.images = list(images)
        self.voice = list(voice)
        self.render = list(render)
        self.calls = []
        self.project = "demo"
        self.hints = {}

    def pipeline_plan(self, options):
        self.calls.append(("plan", options))
        if options.get("invalid"):
            raise ValueError("Выберите голос Gemini TTS.")
        return {"needs_images": self.needs_images, "needs_voice": self.needs_voice, "project_slug": self.project}

    def pipeline_start_images(self):
        self.calls.append(("start_images",))

    def pipeline_images_status(self):
        return self.images.pop(0) if len(self.images) > 1 else self.images[0]

    def pipeline_start_voice(self, voice_options):
        self.calls.append(("start_voice", voice_options))

    def pipeline_voice_status(self):
        return self.voice.pop(0) if len(self.voice) > 1 else self.voice[0]

    def pipeline_start_render(self, render_options):
        self.calls.append(("start_render", render_options))

    def pipeline_render_status(self):
        return self.render.pop(0) if len(self.render) > 1 else self.render[0]

    def pipeline_hint(self, step):
        return self.hints.get(step, "")

    def pipeline_stop_step(self, step):
        self.calls.append(("stop", step))

    def pipeline_notice(self, step, phase):
        return ""

    def pipeline_new_errors(self, step):
        return []

    def pipeline_surface_url(self, target, options):
        return {"flow": "https://flow.google.com/", "aistudio": "https://aistudio.google.com/generate-speech",
                "program": ""}[target]

    def pipeline_current_project(self):
        return self.project


OPTIONS = {"voice": {"voice_name": "Kore", "model": "m"}, "render": {"fps": 60, "encoder": "libx264", "threads": 4}}


def _runner(controller, tmp_path=None):
    state_path = (tmp_path / "pipeline_state.json") if tmp_path else None
    # No extension in these tests: a tab switch is not confirmed, so the runner moves on after a short wait.
    return AutoPipeline(controller, state_path, poll_seconds=0.001, navigation_timeout=0.05)


def _run(runner, options=OPTIONS):
    runner.start(options)
    runner.wait(10)
    return runner.snapshot()


def test_full_run_goes_images_then_voice_then_render(tmp_path):
    controller = FakeController()
    snap = _run(_runner(controller, tmp_path))
    names = [call[0] for call in controller.calls if call[0] != "plan"]
    assert names == ["start_images", "start_voice", "start_render"]
    assert snap["status"] == "done"
    assert snap["steps"] == {"images": "done", "voice": "done", "render": "done"}
    assert controller.calls[-1] == ("start_render", OPTIONS["render"])
    assert ("start_voice", OPTIONS["voice"]) in controller.calls


def test_steps_that_are_not_needed_are_skipped(tmp_path):
    controller = FakeController(needs_images=False, needs_voice=False)
    snap = _run(_runner(controller, tmp_path))
    names = [call[0] for call in controller.calls if call[0] != "plan"]
    assert names == ["start_render"]
    assert snap["steps"] == {"images": "skipped", "voice": "skipped", "render": "done"}
    assert snap["status"] == "done"


def test_a_failed_flow_queue_pauses_and_a_new_start_continues(tmp_path):
    controller = FakeController(needs_voice=False, images=("running", "done_with_errors"))
    runner = _runner(controller, tmp_path)
    snap = _run(runner)
    assert snap["status"] == "paused"
    assert snap["steps"]["images"] == "pending"
    assert "очередь завершена с ошибками" in snap["message"]
    assert not any(call[0] == "start_render" for call in controller.calls)

    controller.images = ["queued", "done"]  # the user fixed the problem and restarts
    snap = _run(runner)
    assert snap["status"] == "done"
    assert snap["steps"]["render"] == "done"


def test_held_voice_group_pauses_the_run(tmp_path):
    controller = FakeController(needs_images=False, voice=("running", "error_hold"))
    snap = _run(_runner(controller, tmp_path))
    assert snap["status"] == "paused"
    assert snap["steps"]["voice"] == "pending"
    assert all(call[0] != "start_render" for call in controller.calls)


def test_failed_render_is_reported_with_its_error(tmp_path):
    controller = FakeController(needs_images=False, needs_voice=False, render=(("error", "нет ffmpeg"),))
    snap = _run(_runner(controller, tmp_path))
    assert snap["status"] == "paused"
    assert "нет ffmpeg" in snap["message"]


def test_stop_halts_the_active_step_and_stops_its_queue(tmp_path):
    controller = FakeController(needs_voice=False, images=("running",))
    runner = _runner(controller, tmp_path)
    runner.start(OPTIONS)
    import time
    for _ in range(200):
        if runner.snapshot()["step"] == "images":
            break
        time.sleep(0.005)
    runner.stop()
    runner.wait(10)
    snap = runner.snapshot()
    assert snap["status"] == "stopped"
    assert ("stop", "images") in controller.calls


def test_invalid_settings_are_rejected_before_anything_starts(tmp_path):
    controller = FakeController()
    runner = _runner(controller, tmp_path)
    with pytest.raises(ValueError, match="голос"):
        runner.start({"invalid": True})
    assert runner.snapshot()["status"] == "idle"
    assert not any(call[0].startswith("start") for call in controller.calls)


def test_switching_project_pauses_the_run(tmp_path):
    controller = FakeController(needs_voice=False, images=("running",))
    runner = _runner(controller, tmp_path)
    runner.start(OPTIONS)
    controller.project = "another"
    runner.wait(10)
    snap = runner.snapshot()
    assert snap["status"] == "paused"
    assert "проект" in snap["message"].lower()


def test_state_survives_a_server_restart_as_paused(tmp_path):
    controller = FakeController(needs_voice=False, images=("running",))
    runner = _runner(controller, tmp_path)
    runner.start(OPTIONS)
    import time
    for _ in range(200):
        if runner.snapshot()["step"] == "images":
            break
        time.sleep(0.005)
    saved = json.loads((tmp_path / "pipeline_state.json").read_text(encoding="utf-8"))
    assert saved["status"] == "running"  # the file is written while the run is active

    restarted = _runner(FakeController(), tmp_path)  # a new process reads the same file, as after a crash
    snap = restarted.snapshot()
    assert snap["status"] == "paused"
    assert snap["options"]["render"]["fps"] == 60
    assert "перезапущ" in snap["message"]
    runner.stop()  # end the old run that is still polling in this test
    runner.wait(10)


def test_voice_step_is_complete_when_every_track_already_exists(tmp_path):
    class AllAudioExists(FakeController):
        def pipeline_start_voice(self, voice_options):
            self.calls.append(("start_voice", voice_options))
            return False  # nothing is missing: the step is complete, nothing is queued

    controller = AllAudioExists(needs_images=False, needs_voice=True)
    snap = _run(_runner(controller, tmp_path))
    assert snap["status"] == "done", snap
    assert snap["steps"]["voice"] == "done"
    assert not any(call[0] == "stop" for call in controller.calls)
    assert ("start_render", {"fps": 60, "encoder": "libx264", "threads": 4}) in controller.calls


def test_surfaces_are_not_opened_when_their_steps_are_skipped(tmp_path):
    """1.15.54: a run with nothing missing opens no Flow and no AI Studio tab (it used to open both)."""
    controller = FakeController(needs_images=False, needs_voice=False)
    runner = _runner(controller, tmp_path)
    targets = []
    original = runner._set_navigation

    def record(target, wait=True):
        targets.append(target)
        return original(target, wait=wait)

    runner._set_navigation = record
    _run(runner)
    assert "flow" not in targets and "aistudio" not in targets
