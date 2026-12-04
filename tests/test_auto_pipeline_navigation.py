import threading
import time

from flowbatch.pipeline import AutoPipeline
from test_auto_pipeline import OPTIONS, FakeController


class RecordingController(FakeController):
    """Records queue starts into the same timeline as the tab switches the extension confirms."""

    def __init__(self, events, **kwargs):
        super().__init__(**kwargs)
        self.events = events

    def pipeline_start_images(self):
        super().pipeline_start_images()
        self.events.append(("queue", "images"))

    def pipeline_start_voice(self, voice_options):
        super().pipeline_start_voice(voice_options)
        self.events.append(("queue", "voice"))

    def pipeline_start_render(self, render_options):
        super().pipeline_start_render(render_options)
        self.events.append(("queue", "render"))


def _extension(runner, events, stop):
    """Acts like the Chrome extension: applies each new tab command and acknowledges it."""

    def loop():
        while not stop.is_set():
            request = runner.navigation_request()
            if request["seq"] and runner.acked_seq != request["seq"]:
                events.append(("nav", request["target"]))
                runner.acknowledge_navigation(request["seq"])
            time.sleep(0.001)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return thread


def _runner(controller, timeout=5.0):
    return AutoPipeline(controller, None, poll_seconds=0.001, navigation_timeout=timeout)


def test_run_goes_to_flow_then_back_then_ai_studio_then_back_then_renders():
    events = []
    controller = RecordingController(events)
    runner = _runner(controller)
    stop = threading.Event()
    _extension(runner, events, stop)
    try:
        runner.start(OPTIONS)
        runner.wait(10)
    finally:
        stop.set()
    assert runner.snapshot()["status"] == "done"
    assert events == [
        ("nav", "flow"), ("nav", "aistudio"), ("nav", "program"),  # both tabs opened up front
        ("nav", "flow"), ("queue", "images"),          # photos in Flow
        ("nav", "program"), ("queue", "voice"),        # back in the program, voice queue created
        ("nav", "aistudio"), ("nav", "program"),       # AI Studio generates, then back to the program
        ("queue", "render"),                           # render runs from the program
    ]


def test_queue_does_not_start_before_the_tab_switch_is_confirmed():
    events = []
    controller = RecordingController(events)
    runner = _runner(controller, timeout=0.05)  # nothing acknowledges the command
    runner.start(OPTIONS)
    runner.wait(10)
    assert ("queue", "images") in events  # the run carries on after the timeout
    assert runner.snapshot()["status"] == "done"


def test_stop_while_waiting_for_the_extension_starts_no_queue():
    controller = RecordingController([])
    runner = _runner(controller, timeout=30)
    runner.start(OPTIONS)
    time.sleep(0.1)
    runner.stop()
    runner.wait(5)
    assert runner.snapshot()["status"] == "stopped"
    assert not any(call[0] == "start_images" for call in controller.calls)


def test_a_paused_run_brings_the_user_back_to_the_program():
    events = []
    controller = RecordingController(events, images=("queued", "error_hold"))
    runner = _runner(controller)
    stop = threading.Event()
    _extension(runner, events, stop)
    try:
        runner.start(OPTIONS)
        runner.wait(10)
        deadline = time.monotonic() + 5
        while runner.acked_seq != runner.navigation_request()["seq"] and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        stop.set()
    assert runner.snapshot()["status"] == "paused"
    assert runner.navigation_request()["target"] == "program"
    assert events[-1] == ("nav", "program")


def test_only_the_current_command_is_acknowledged():
    runner = _runner(FakeController(), timeout=0)
    runner._set_navigation("flow", wait=False)
    first = runner.navigation_request()["seq"]
    runner._set_navigation("aistudio", wait=False)
    second = runner.navigation_request()["seq"]
    assert second > first
    assert runner.acknowledge_navigation(first) == {"seq": 0}  # an old command does not count
    assert runner.acknowledge_navigation(second) == {"seq": second}


def test_snapshot_reports_whether_the_current_tab_switch_was_confirmed():
    runner = _runner(FakeController(), timeout=0)
    runner._set_navigation("flow", wait=False)
    assert runner.snapshot()["navigation"] == {"target": "flow", "seq": runner.navigation_request()["seq"],
                                               "acknowledged": False}
    runner.acknowledge_navigation(runner.navigation_request()["seq"])
    assert runner.snapshot()["navigation"]["acknowledged"] is True
