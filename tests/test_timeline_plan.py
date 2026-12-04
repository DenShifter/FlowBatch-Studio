from flowbatch.models import SceneSpec
from flowbatch.renderer import build_timeline_plan


def test_absolute_timecodes_are_converted_to_exact_frame_boundaries():
    scenes = [
        SceneSpec(number=1, prompt="a", start_sec=0, end_sec=1.01),
        SceneSpec(number=2, prompt="b", start_sec=1.01, end_sec=2.0),
    ]
    plan = build_timeline_plan(scenes, fps=24)
    assert plan.scheduled[0].start_frame == 0
    assert plan.scheduled[0].end_frame == 24
    assert plan.scheduled[1].start_frame == 24
    assert plan.scheduled[1].end_frame == 48
    assert plan.total_frames == 48


def test_60_fps_preserves_absolute_timing_at_frame_resolution():
    plan = build_timeline_plan(
        [
            SceneSpec(number=1, prompt="a", start_sec=0, end_sec=1.01),
            SceneSpec(number=2, prompt="b", start_sec=1.01, end_sec=2.0),
        ],
        fps=60,
    )
    assert plan.scheduled[0].end_frame == 61
    assert plan.scheduled[1].start_frame == 61
    assert plan.scheduled[1].end_frame == 120
    assert plan.total_frames == 120
    assert plan.duration_sec == 2


def test_duration_only_scenes_are_concatenated_in_number_order():
    scenes = [
        SceneSpec(number=2, prompt="b", duration_sec=3),
        SceneSpec(number=1, prompt="a", duration_sec=2),
    ]
    plan = build_timeline_plan(scenes, fps=24)
    assert [item.scene.number for item in plan.scheduled] == [1, 2]
    assert [(item.start_sec, item.end_sec) for item in plan.scheduled] == [(0, 2), (2, 5)]


def test_gap_is_reported_but_preserved():
    plan = build_timeline_plan(
        [SceneSpec(number=1, prompt="a", start_sec=0, end_sec=1), SceneSpec(number=2, prompt="b", start_sec=2, end_sec=3)],
        fps=24,
    )
    assert plan.total_frames == 72
    assert len(plan.warnings) == 1
    assert "чёрный промежуток" in plan.warnings[0]


def test_zero_duration_scene_is_reported_and_excluded_from_video_timeline():
    plan = build_timeline_plan(
        [
            SceneSpec(number=1, prompt="visible scene", start_sec=0, end_sec=10),
            SceneSpec(number=2, prompt="cover only", start_sec=10, end_sec=10),
        ],
        fps=24,
    )
    assert [item.scene.number for item in plan.scheduled] == [1]
    assert plan.duration_sec == 10
    assert any("нулевую длительность" in warning for warning in plan.warnings)


def test_overlap_is_rejected():

    try:
        build_timeline_plan(
            [SceneSpec(number=1, prompt="a", start_sec=0, end_sec=2), SceneSpec(number=2, prompt="b", start_sec=1.5, end_sec=3)],
            fps=24,
        )
    except ValueError as exc:
        assert "раньше конца предыдущей" in str(exc)
    else:
        raise AssertionError("expected overlap error")
