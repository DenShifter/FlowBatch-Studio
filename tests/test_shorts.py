"""1.15.48: YouTube Shorts — window choice, reframing graphs, caption retiming, a real mini render."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from flowbatch import shorts
from flowbatch.ffmpeg import find_ffmpeg, shorts_reframe_filter
from flowbatch.models import (
    SHORTS_DEFAULT_COUNT,
    SHORTS_DEFAULT_DURATION,
    validate_aspect_ratio,
    validate_shorts_options,
)
from flowbatch.renderer import shot_pacing_frames
from flowbatch.shorts import Cue, clip_ass, parse_srt, pick_windows

SRT = """1
00:00:06,000 --> 00:00:09,000
Первое предложение здесь.

2
00:00:09,400 --> 00:00:12,000
Второе короткое.

3
00:00:12,200 --> 00:00:18,000
Третье длинное предложение про войну и мир

4
00:00:18,300 --> 00:00:24,000
и про то, как всё закончилось.

5
00:00:24,800 --> 00:00:31,000
Пятое предложение начинается здесь.

6
00:00:31,200 --> 00:00:38,000
Шестое заканчивает рассказ.

7
00:00:52,000 --> 00:00:58,000
Этот кусок попадает в заставку.
"""


def _cues() -> list[Cue]:
    return parse_srt(SRT)


def _overlap(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


# ---- 1. windows: sentence boundaries, no overlaps, outro and first 5 s excluded -------------------

def test_windows_start_and_end_on_sentence_boundaries_without_overlap_or_outro():
    duration, outro = 120.0, 11.0
    cue_starts = {round(cue.start, 3) for cue in _cues()}
    cue_ends = {round(cue.end, 3) for cue in _cues()}

    # One clip from timings: both ends sit on sentence or pause boundaries.
    (start, end), = pick_windows(duration, 1, 25.0, _cues(), skip_head=5.0, outro_sec=outro)
    assert start >= 5.0 and end <= duration - outro
    assert 20.0 <= end - start <= 25.0
    assert round(start, 3) in cue_starts and round(end, 3) in cue_ends

    # Two clips: never overlapping, never in the first 5 s, never in the end card.
    windows = pick_windows(duration, 2, 25.0, _cues(), skip_head=5.0, outro_sec=outro)
    assert len(windows) == 2 and not _overlap(windows[0], windows[1])
    for clip_start, clip_end in windows:
        assert clip_start >= 5.0 and clip_end <= duration - outro


def test_windows_without_timings_spread_over_ten_to_eighty_five_percent():
    windows = pick_windows(200.0, 3, 35.0, cues=(), skip_head=5.0, outro_sec=11.0)
    assert len(windows) == 3
    assert windows == sorted(windows)
    assert all(20.0 - 1e-6 <= start and end <= 0.85 * 200.0 + 35.0 + 1e-6 for start, end in windows)
    assert not any(_overlap(a, b) for i, a in enumerate(windows) for b in windows[i + 1:])


def test_short_video_is_rejected_instead_of_overlapping_clips():
    with pytest.raises(ValueError):
        pick_windows(60.0, 2, 35.0, cues=(), skip_head=5.0, outro_sec=11.0)


# ---- 2. reframing graphs: smart_crop and blurred_bg end at 1080×1920 -----------------------------

def test_reframe_graphs_are_the_documented_ones():
    crop = shorts_reframe_filter("smart_crop")
    assert "scale=-2:1920" in crop and "crop=1080:1920" in crop and crop.endswith("[v]")
    blurred = shorts_reframe_filter("blurred_bg")
    assert "boxblur=25:5" in blurred and "scale=1080:-2" in blurred and "crop=1080:1920" in blurred
    with pytest.raises(ValueError):
        shorts_reframe_filter("stretch")


@pytest.fixture(scope="module")
def source_video(tmp_path_factory) -> tuple[str, Path]:
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        pytest.skip("FFmpeg not found")
    path = tmp_path_factory.mktemp("shorts_src") / "source_16x9.mp4"
    command = [
        ffmpeg, "-hide_banner", "-y",
        "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30:duration=40",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=40",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(path),
    ]
    subprocess.run(command, check=True, capture_output=True)
    return ffmpeg, path


@pytest.mark.parametrize("mode", ["smart_crop", "blurred_bg"])
def test_reframe_graph_renders_1080x1920_with_audio(source_video, tmp_path, mode):
    ffmpeg, source = source_video
    output = tmp_path / f"{mode}.mp4"
    shorts.render_short(
        ffmpeg, source, output, start=3.0, end=9.0, mode=mode,
        subtitles_text=clip_ass(_cues(), 3.0, 9.0), title="Тест", language="ru",
    )
    info = shorts.probe_media(ffmpeg, output)
    assert (info.width, info.height) == (1080, 1920)
    assert info.has_audio
    assert info.duration == pytest.approx(6.0, abs=0.2)


# ---- 3. captions: timings shifted to 0.0 s, vertical style ----------------------------------------

def test_caption_timings_are_shifted_to_zero_for_the_clip():
    text = clip_ass(_cues(), 12.2, 24.0)  # the third cue begins at 12.2 s
    dialogue = [line for line in text.splitlines() if line.startswith("Dialogue:")]
    assert dialogue, "captions expected inside the window"
    starts = [line.split(",")[1] for line in dialogue]
    assert starts[0] == "0:00:00.00"                 # the first caption starts at the clip start
    assert all(start >= "0:00:00.00" for start in starts)
    # nothing from before the window leaks in: the 6–9 s sentence is outside 12–24 s
    assert "Первое" not in text
    assert "Третье" in text or "ТРЕТЬЕ" in text


def test_vertical_captions_use_big_bold_style_with_margin_at_least_420():
    text = clip_ass(_cues(), 12.0, 24.0)
    style = next(line for line in text.splitlines() if line.startswith("Style: Default"))
    fields = style.split(",")
    assert fields[7] == "-1"                          # Bold
    assert int(fields[-2]) >= 420                     # MarginV, px on a 1920 px frame
    assert "PlayResX: 1080" in text and "PlayResY: 1920" in text
    assert "\\pos(540," in text                       # captions anchored in the lower part of the frame


# ---- 4. end-to-end mini render -----------------------------------------------------------------

def test_end_to_end_short_from_a_finished_video(source_video, tmp_path):
    ffmpeg, source = source_video
    written = shorts.slice_shorts(
        ffmpeg, source, tmp_path / "shorts",
        safe_title="Мой_ролик", language="ru", count=1, duration_sec=8.0, mode="smart_crop",
        cues=_cues(), outro_sec=11.0, title="Мой ролик",
    )
    assert [path.name for path in written] == ["Мой_ролик_short_1_ru.mp4"]
    info = shorts.probe_media(ffmpeg, written[0])
    assert (info.width, info.height) == (1080, 1920)
    assert info.has_audio
    assert 0.8 * 8.0 - 0.2 <= info.duration <= 8.2   # never longer than the requested 8 s


# ---- helpers and contract ----------------------------------------------------------------------

def test_shot_pacing_keeps_shots_in_the_short_range():
    fps = 30
    assert shot_pacing_frames(fps, 2 * fps) == (0, 0)  # short scenes are already one shot
    frames, segment = shot_pacing_frames(fps, 7 * fps)
    assert frames == 7 * fps
    assert 1.8 <= segment / fps <= 2.8


def test_shorts_options_are_validated_with_documented_defaults():
    ok = validate_shorts_options({})
    assert ok["shorts_count"] == SHORTS_DEFAULT_COUNT == 2
    assert ok["shorts_duration_sec"] == SHORTS_DEFAULT_DURATION == 35.0
    assert ok["shorts_reframe_mode"] == "smart_crop" and ok["auto_slice_shorts"] is False
    for bad in ({"shorts_count": 6}, {"shorts_duration_sec": 60}, {"shorts_reframe_mode": "stretch"}):
        with pytest.raises(ValueError):
            validate_shorts_options(bad)
    assert validate_aspect_ratio("9:16") == "9:16" and validate_aspect_ratio(None) == "16:9"
    with pytest.raises(ValueError):
        validate_aspect_ratio("4:3")


# ---- 5. generator: a 9:16 render from scratch ------------------------------------------------------

def test_vertical_render_from_scratch_is_1080x1920_and_skips_the_end_card(source_video, tmp_path):
    import json

    from flowbatch.models import SceneSpec
    from flowbatch.renderer import render_project

    ffmpeg, _ = source_video
    image, card, sound = tmp_path / "scene.png", tmp_path / "outro.png", tmp_path / "voice.wav"
    subprocess.run([ffmpeg, "-hide_banner", "-y", "-f", "lavfi", "-i", "color=c=0x335577:s=720x1280",
                    "-frames:v", "1", str(image)], check=True, capture_output=True)
    subprocess.run([ffmpeg, "-hide_banner", "-y", "-f", "lavfi", "-i", "color=c=0x775533:s=1280x720",
                    "-frames:v", "1", str(card)], check=True, capture_output=True)
    subprocess.run([ffmpeg, "-hide_banner", "-y", "-f", "lavfi", "-i", "sine=frequency=330:duration=6",
                    "-ac", "2", "-ar", "48000", str(sound)], check=True, capture_output=True)
    scenes = [
        SceneSpec(number=1, prompt="a", start_sec=0, end_sec=3, narration="Первая сцена.", image_path=image),
        SceneSpec(number=2, prompt="b", start_sec=3, end_sec=6, narration="Вторая сцена.", image_path=image),
    ]
    result = render_project(
        scenes, tmp_path / "out", ffmpeg=ffmpeg, width=1080, height=1920, fps=30, encoder="libx264",
        threads=2, zoom=0.08, transition_sec=0.4, subtitle_style="karaoke", work_dir=tmp_path / "w",
        audio_files=[sound], audio_language="ru", video_title="Тест", aspect_ratio="9:16",
        outro_image_path=card, outro_duration_sec=11.0,
    )
    info = shorts.probe_media(ffmpeg, Path(result["video"]))
    assert (info.width, info.height) == (1080, 1920)
    assert info.has_audio
    assert info.duration == pytest.approx(6.0, abs=0.3)   # the 11 s end card is not added
    manifest = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
    assert manifest["aspect_ratio"] == "9:16"


# ---- 6. server: 9:16 render settings, automatic cut after 16:9, the standalone task -------------

def _shorts_state(tmp_path, monkeypatch):
    import threading  # noqa: F401  (used by the callers through the returned job function)

    from flowbatch import web_server

    state = web_server.WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", b"SCENE 001 | 00:00-00:02 | 2 sec\nPROMPT: A scene.\n")
    state.save_upload("asset", "images/001.png", b"image")
    captured: dict = {"cuts": []}
    monkeypatch.setattr(web_server, "check_ffmpeg", lambda _path: ("ffmpeg-test", "test ffmpeg"))
    monkeypatch.setattr(web_server, "validate_video_encoder", lambda _ffmpeg, _encoder: None)

    def fake_render_project(scenes, output_dir, **options):
        captured["options"] = options
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        (Path(output_dir) / "final_video.mp4").write_bytes(b"video")
        return {"video": Path(output_dir) / "final_video.mp4"}

    def fake_slice(ffmpeg, source, output_dir, **options):
        captured["cuts"].append({"source": Path(source).name, "output": Path(output_dir), **options})
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        (Path(output_dir) / "demo_short_1_en.mp4").write_bytes(b"short")
        return [Path(output_dir) / "demo_short_1_en.mp4"]

    monkeypatch.setattr(web_server, "render_project", fake_render_project)
    monkeypatch.setattr(web_server, "slice_shorts", fake_slice)
    state.jobs.start = lambda name, function: captured.update({"job_name": name, "job_function": function})
    return state, captured


def test_vertical_render_action_forces_1080x1920_at_30fps(tmp_path, monkeypatch):
    import threading

    state, captured = _shorts_state(tmp_path, monkeypatch)
    state.start_task("render", {"ffmpeg": "ffmpeg-test", "aspect_ratio": "9:16", "width": 1280,
                                "height": 720, "fps": 24, "outro_image_path": None})
    captured["job_function"](lambda _text: None, lambda _phase, _value: None, threading.Event())
    rendered = captured["options"]
    assert (rendered["width"], rendered["height"], rendered["fps"]) == (1080, 1920, 30)
    assert rendered["aspect_ratio"] == "9:16"
    assert captured["cuts"] == []                    # no automatic cut for vertical renders


def test_sixteen_nine_render_cuts_shorts_only_when_asked(tmp_path, monkeypatch):
    import threading

    state, captured = _shorts_state(tmp_path, monkeypatch)
    state.start_task("render", {"ffmpeg": "ffmpeg-test", "aspect_ratio": "16:9", "auto_slice_shorts": True,
                                "shorts_count": 3, "shorts_duration_sec": 40, "shorts_reframe_mode": "blurred_bg"})
    captured["job_function"](lambda _text: None, lambda _phase, _value: None, threading.Event())
    assert captured["options"]["aspect_ratio"] == "16:9"
    assert len(captured["cuts"]) == 1
    cut = captured["cuts"][0]
    assert cut["source"] == "final_video.mp4" and cut["count"] == 3
    assert cut["duration_sec"] == 40.0 and cut["mode"] == "blurred_bg"
    assert cut["output"].name == "shorts"

    state2, captured2 = _shorts_state(tmp_path / "second", monkeypatch)
    state2.start_task("render", {"ffmpeg": "ffmpeg-test", "aspect_ratio": "16:9"})
    captured2["job_function"](lambda _text: None, lambda _phase, _value: None, threading.Event())
    assert captured2["cuts"] == []                   # the default keeps the old behaviour


def test_standalone_shorts_task_and_status_list_files(tmp_path, monkeypatch):
    import threading

    state, captured = _shorts_state(tmp_path, monkeypatch)
    (state.output_dir).mkdir(parents=True, exist_ok=True)
    (state.output_dir / "final_video.mp4").write_bytes(b"video")
    state.start_task("shorts", {"video": "final_video.mp4", "shorts_count": 2, "shorts_duration_sec": 30})
    assert captured["job_name"].startswith("FFmpeg")
    captured["job_function"](lambda _text: None, lambda _phase, _value: None, threading.Event())
    assert captured["cuts"][0]["count"] == 2 and captured["cuts"][0]["duration_sec"] == 30.0
    assert captured["cuts"][0]["outro_sec"] == 11.0  # the end card block is excluded by default

    status = state.shorts_status()
    assert status["sources"][0]["name"] == "final_video.mp4"
    assert status["shorts"] and status["shorts"][0]["name"].startswith("shorts/")

    with pytest.raises(ValueError):
        state.start_task("shorts", {"video": "../secret.mp4"})


def test_pick_windows_keeps_the_sentence_bounded_window_and_tops_up_without_overlap():
    # One clear sentence boundary only; the rest must be filled evenly and never overlap the boundary clip.
    cues = [
        shorts.Cue(start=10.0, end=18.0, text="First sentence here."),
        shorts.Cue(start=18.5, end=18.9, text="Tail."),
        shorts.Cue(start=60.0, end=61.0, text="Late."),
    ]
    windows = shorts.pick_windows(120.0, 3, 10.0, cues)
    assert len(windows) == 3
    for (_, left_end), (right_start, _) in zip(windows, windows[1:]):
        assert left_end <= right_start + 1e-6
    assert all(start >= 5.0 and end <= 120.0 for start, end in windows)
    assert any(abs(start - 10.0) < 1e-6 and abs(end - 18.9) < 1e-6 for start, end in windows)  # boundary window kept
