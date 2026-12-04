"""1.15.54: the automatic mode opens only the tabs it needs, and says why a step was skipped."""
import threading
import time

from flowbatch.pipeline import AutoPipeline
from test_auto_pipeline import OPTIONS, FakeController


class PlanController(FakeController):
    """A controller whose plan carries the real fields: voice engine and the photo count."""

    def __init__(self, *, needs_images, needs_voice, voice_engine="ai", images_total=75, images_missing=0, **kwargs):
        super().__init__(needs_images=needs_images, needs_voice=needs_voice, **kwargs)
        self.voice_engine = voice_engine
        self.images_total = images_total
        self.images_missing = images_missing

    def pipeline_plan(self, options):
        self.calls.append(("plan", options))
        return {
            "needs_images": self.needs_images, "needs_voice": self.needs_voice, "voice_engine": self.voice_engine,
            "images_total": self.images_total, "images_missing": self.images_missing,
            "project_slug": self.project,
        }


def _opened(controller, tmp_path):
    runner = AutoPipeline(controller, tmp_path / "state.json", poll_seconds=0.001, navigation_timeout=0.05)
    targets = []
    original = runner._set_navigation

    def record(target, wait=True):
        targets.append(target)
        return original(target, wait=wait)

    runner._set_navigation = record
    runner.start(OPTIONS)
    runner.wait(10)
    return runner.snapshot(), targets


def test_nothing_missing_opens_no_flow_and_no_ai_studio(tmp_path):
    snap, targets = _opened(PlanController(needs_images=False, needs_voice=False), tmp_path)
    assert snap["status"] == "done"
    assert "flow" not in targets and "aistudio" not in targets


def test_missing_photos_open_flow_only(tmp_path):
    _, targets = _opened(PlanController(needs_images=True, needs_voice=False, images_missing=3), tmp_path)
    assert "flow" in targets and "aistudio" not in targets


def test_chatterbox_never_opens_ai_studio_even_with_voice_missing(tmp_path):
    controller = PlanController(needs_images=False, needs_voice=True, voice_engine="local")
    _, targets = _opened(controller, tmp_path)
    assert "aistudio" not in targets
    assert "flow" not in targets


def test_missing_ai_studio_voice_opens_ai_studio(tmp_path):
    _, targets = _opened(PlanController(needs_images=False, needs_voice=True, voice_engine="ai"), tmp_path)
    assert "aistudio" in targets


def test_skipped_photo_step_says_how_many_photos_are_ready(tmp_path):
    controller = PlanController(needs_images=False, needs_voice=False, images_total=75, images_missing=0)
    runner = AutoPipeline(controller, tmp_path / "state.json", poll_seconds=0.001, navigation_timeout=0.05)
    runner.start(OPTIONS)
    runner.wait(10)
    message = runner.snapshot()["steps"]
    assert message["images"] == "skipped"
    assert AutoPipeline._skip_text("images", {"images_total": 75}) == (
        "Шаг 1 (Фото · Flow): пропущен — все 75/75 изображений готовы."
    )


def test_skipped_voice_step_names_the_engine(tmp_path):
    assert AutoPipeline._skip_text("voice", {"voice_engine": "local"}) == (
        "Шаг 2 (Озвучка · Chatterbox ПК): пропущен — все дорожки уже готовы."
    )
    assert AutoPipeline._skip_text("voice", {"voice_engine": "ai"}) == (
        "Шаг 2 (Озвучка · AI Studio): пропущен — все дорожки уже готовы."
    )


def test_a_plan_without_the_new_fields_still_runs(tmp_path):
    """Plans from older callers (no voice_engine, no images_total) keep the old behaviour without an error."""
    snap, _ = _opened(FakeController(needs_images=False, needs_voice=False), tmp_path)
    assert snap["status"] == "done"
