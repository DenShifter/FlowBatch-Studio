"""A scene whose audio is more than twice its timing is extended to fit, and reported with its file name."""
from flowbatch import renderer
from flowbatch.models import SceneSpec


def _plan():
    scenes = [SceneSpec(number=n, prompt="p", duration_sec=12.0, narration="t", image_path=None) for n in (9, 10)]
    return renderer.build_timeline_plan(scenes, 24)


def test_oversized_scene_is_extended_and_reported_with_its_file():
    oversized: list[dict] = []
    plan, retimed = renderer._retime_plan_for_audio(
        _plan(), {10: 24.30}, sources={10: "010_voice_ru.wav"}, oversized=oversized
    )
    assert oversized == [{"number": 10, "file": "010_voice_ru.wav", "audio_sec": 24.3, "timing_sec": 12.0}]
    assert [item["number"] for item in retimed] == [10]
    # the scene grows so the whole narration fits: at least 24.3 s plus the tail pad
    scene10 = next(item for item in plan.scheduled if item.scene.number == 10)
    assert scene10.end_sec - scene10.start_sec >= 24.3


def test_oversized_scene_without_report_list_still_extends():
    plan, retimed = renderer._retime_plan_for_audio(_plan(), {10: 24.30})
    assert [item["number"] for item in retimed] == [10]
    assert plan.duration_sec > 24.0


def test_normal_extension_is_not_reported_as_oversized():
    oversized: list[dict] = []
    plan, retimed = renderer._retime_plan_for_audio(_plan(), {10: 14.0}, sources={10: "010.wav"}, oversized=oversized)
    assert [item["number"] for item in retimed] == [10]
    assert oversized == []
    assert plan.duration_sec > 24.0
