"""1.15.46: dynamic hook (first 45 s), framing presets, outro card, clean metadata, file names."""
import io
import threading
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from flowbatch.ffmpeg import final_metadata_args, find_ffmpeg
from flowbatch.models import FRAMING_PRESETS, SceneSpec, validate_framing_preset
from flowbatch.renderer import hook_pacing_frames, render_project, zoom_motion
from flowbatch.web_server import WebState, _add_named_copy, final_video_name

FPS = 24


# ---------- hook: first 45 seconds only, segments of at most 3.5 s ----------

def test_hook_is_off_by_default_and_outside_the_first_45_seconds():
    assert hook_pacing_frames(0.0, 3.5, FPS, 0, 10 * FPS) == (0, 0)
    assert hook_pacing_frames(45.0, 3.5, FPS, 45 * FPS, 10 * FPS) == (0, 0)  # scene starts after the hook


def test_hook_never_runs_past_45_seconds_and_segments_are_at_most_3_5_seconds():
    hook_frames, segment = hook_pacing_frames(45.0, 3.5, FPS, 40 * FPS, 10 * FPS)
    assert hook_frames == 5 * FPS  # only the 5 s of this scene that fall inside 0..45 s
    assert segment <= round(3.5 * FPS)
    assert hook_frames <= round(45.0 * FPS) - 40 * FPS


def test_short_scenes_inside_the_hook_are_not_cut():
    assert hook_pacing_frames(45.0, 3.5, FPS, 0, round(3.0 * FPS)) == (0, 0)


def test_hook_motion_restarts_every_segment_and_alternates_zoom_direction():
    from flowbatch.renderer import _hook_zoom

    expr = _hook_zoom("ZOOM", 0.08, 300, 84)
    assert expr.startswith("if(lt(on,300),")
    assert "mod(floor(on/84),2)" in expr  # zoom-in on even segments, zoom-out on odd ones
    assert expr.endswith(",ZOOM)")  # after the hook the normal motion continues


# ---------- framing presets ----------

def test_standard_preset_keeps_the_original_motion():
    z, x, y = zoom_motion("standard", 0, 48, 0.08)
    assert z.startswith("1+0.08000*")
    assert zoom_motion("standard", 1, 48, 0.08) == zoom_motion("standard", 0, 48, 0.08)


def test_each_preset_produces_different_motion_over_a_sequence_of_scenes():
    sequences = {
        preset: [zoom_motion(preset, index, 48, 0.08) for index in range(6)] for preset in FRAMING_PRESETS
    }
    assert len({tuple(seq) for seq in sequences.values()}) == len(FRAMING_PRESETS)
    # cinematic_tight: tight frame (scale 1.035 base) and a pull back on every third scene
    tight_z = [z for z, _, _ in sequences["cinematic_tight"]]
    assert all(z.startswith("1.03500") for z in tight_z[:2])
    assert "-" in tight_z[2] and tight_z[2].startswith("1.11500-")
    # dynamic_alternating: the horizontal pan changes direction between scenes
    dynamic_x = [x for _, x, _ in sequences["dynamic_alternating"]]
    assert len(set(dynamic_x)) >= 3


def test_unknown_framing_preset_is_rejected():
    assert validate_framing_preset("standard") == "standard"
    with pytest.raises(ValueError):
        validate_framing_preset("spinning")


# ---------- metadata and file names ----------

def test_final_metadata_strips_everything_and_writes_only_title_and_language():
    args = final_metadata_args("ru", "Солдаты: день")
    assert args[:2] == ["-map_metadata", "-1"]
    assert "title=Солдаты: день" in args
    assert "language=rus" in args and "-metadata:s:a:0" in args
    assert final_metadata_args(None, None) == ["-map_metadata", "-1", "-fflags", "+bitexact"]
    assert final_metadata_args("en", None)[-1] == "language=eng"


def test_existing_final_video_names_are_unchanged():
    assert final_video_name("en") == "final_video.mp4"
    assert final_video_name("ru") == "final_video_ru.mp4"


def test_named_copy_is_a_real_copy_and_leaves_the_original_in_place(tmp_path):
    source = tmp_path / "final_video.mp4"
    source.write_bytes(b"video")
    target = tmp_path / "Мой-проект_ru_20260101_120000.mp4"
    logs = []
    _add_named_copy(source, target, logs.append)
    assert target.read_bytes() == b"video" and source.exists()
    source.write_bytes(b"re-rendered")  # a later re-render must not change the named copy
    assert target.read_bytes() == b"video"
    assert logs and "понятным именем" in logs[0]


# ---------- outro upload and path safety (web state) ----------

def test_outro_upload_lands_in_the_project_and_rejects_non_images(tmp_path):
    state = WebState(tmp_path / "workspace")
    result = state.save_upload_stream("outro", "card.PNG", io.BytesIO(b"png-bytes"), 9)
    saved = Path(result["path"])
    assert saved.parent == (state.project_dir / "render_assets")
    assert saved.name == "outro.png" and saved.read_bytes() == b"png-bytes"
    assert state._resolve_outro_path(str(saved)) == str(saved.resolve())
    with pytest.raises(ValueError):
        state.save_upload_stream("outro", "notes.txt", io.BytesIO(b"x"), 1)


def test_outro_path_outside_the_project_is_refused(tmp_path):
    state = WebState(tmp_path / "workspace")
    outside = tmp_path / "elsewhere.png"
    outside.write_bytes(b"x")
    assert state._resolve_outro_path("") is None
    with pytest.raises(ValueError):
        state._resolve_outro_path(str(outside))


# ---------- real FFmpeg: outro timing, subtitles, language tag ----------

ffmpeg_required = pytest.mark.skipif(find_ffmpeg() is None, reason="FFmpeg не найден")


def _duration_and_audio(ffmpeg, path):
    text = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True, text=True).stderr
    match = re.search(r"Duration: (\d+):(\d+):([\d.]+)", text)
    seconds = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))
    audio = re.search(r"Stream #0:1[^\n]*\((\w+)\)", text)
    return seconds, (audio.group(1) if audio else None)


def _lavfi(ffmpeg, out, *args):
    subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *args, str(out)], check=True)


@ffmpeg_required
def test_outro_adds_exactly_its_length_and_subtitles_do_not_move(tmp_path):
    ffmpeg = find_ffmpeg()
    red, blue, card = tmp_path / "a.png", tmp_path / "b.png", tmp_path / "outro.png"
    _lavfi(ffmpeg, red, "-f", "lavfi", "-i", "color=c=red:s=320x180", "-frames:v", "1")
    _lavfi(ffmpeg, blue, "-f", "lavfi", "-i", "color=c=blue:s=320x180", "-frames:v", "1")
    _lavfi(ffmpeg, card, "-f", "lavfi", "-i", "color=c=white:s=320x180", "-frames:v", "1")
    scenes = [
        SceneSpec(number=1, prompt="a", start_sec=0, end_sec=3, narration="", image_path=red),
        SceneSpec(number=2, prompt="b", start_sec=3, end_sec=6, narration="", image_path=blue),
    ]
    common = dict(ffmpeg=ffmpeg, width=320, height=180, fps=FPS, encoder="libx264", threads=2,
                  zoom=0.08, transition_sec=0.4, subtitle_style="classic")

    plain = render_project(scenes, tmp_path / "plain", work_dir=tmp_path / "w1", **common)
    with_outro = render_project(
        scenes, tmp_path / "outro", work_dir=tmp_path / "w2", outro_image_path=card,
        outro_duration_sec=11.0, **common,
    )

    plain_sec, _ = _duration_and_audio(ffmpeg, plain["video"])
    outro_sec, _ = _duration_and_audio(ffmpeg, with_outro["video"])
    assert abs(plain_sec - 6.0) < 0.1
    assert abs(outro_sec - (6.0 + 11.0)) < 0.1
    assert with_outro["manifest"] and "Outro.mp4" in (tmp_path / "w2" / "concat_list.txt").read_text(encoding="utf-8")
    assert plain["ass"].read_bytes() == with_outro["ass"].read_bytes()  # same subtitle timing


@ffmpeg_required
def test_rendered_file_carries_language_tag_and_no_encoder_tag(tmp_path):
    ffmpeg = find_ffmpeg()
    image, sound = tmp_path / "a.png", tmp_path / "001.wav"
    _lavfi(ffmpeg, image, "-f", "lavfi", "-i", "color=c=red:s=320x180", "-frames:v", "1")
    _lavfi(ffmpeg, sound, "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5", "-ac", "2", "-ar", "48000")
    scenes = [SceneSpec(number=1, prompt="a", start_sec=0, end_sec=3, narration="Текст.", image_path=image)]
    result = render_project(
        scenes, tmp_path / "out", ffmpeg=ffmpeg, width=320, height=180, fps=FPS, encoder="libx264", threads=2,
        zoom=0.08, transition_sec=0.4, subtitle_style="classic", work_dir=tmp_path / "w",
        audio_files=[sound], audio_language="ru", video_title="Тест",
    )
    text = subprocess.run([ffmpeg, "-hide_banner", "-i", str(result["video"])], capture_output=True, text=True).stderr
    assert re.search(r"Stream #0:1[^\n]*\(rus\)", text)
    assert "Lavf" not in text  # the muxer's own tag is gone
    assert "Тест" in text


# ---------- the render action end to end (fake renderer, real option handling) ----------

def _render_state(tmp_path, monkeypatch):
    from flowbatch import web_server

    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", b"SCENE 001 | 00:00-00:02 | 2 sec\nPROMPT: A scene.\n")
    state.save_upload("asset", "images/001.png", b"image")
    captured = {}
    monkeypatch.setattr(web_server, "check_ffmpeg", lambda _path: ("ffmpeg-test", "test ffmpeg"))
    monkeypatch.setattr(web_server, "validate_video_encoder", lambda _ffmpeg, _encoder: None)

    def fake_render_project(scenes, output_dir, **options):
        captured["output_dir"] = Path(output_dir)
        captured["options"] = options
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        (Path(output_dir) / "final_video.mp4").write_bytes(b"video")
        return {"video": Path(output_dir) / "final_video.mp4"}

    monkeypatch.setattr(web_server, "render_project", fake_render_project)
    state.jobs.start = lambda name, function: captured.update({"job_function": function})
    return state, captured


def test_render_action_passes_hook_framing_outro_and_title_and_writes_named_copy(tmp_path, monkeypatch):
    state, captured = _render_state(tmp_path, monkeypatch)
    state.save_upload("outro", "card.png", b"png-bytes")
    card = state.project_dir / "render_assets" / "outro.png"
    assert card.is_file()

    state.start_task("render", {
        "ffmpeg": "ffmpeg-test", "hook_duration_sec": 45, "framing_preset": "dynamic_alternating",
        "outro_image_path": str(card), "outro_duration_sec": 11,
    })
    captured["job_function"](lambda _text: None, lambda _phase, _value: None, threading.Event())

    rendered = captured["options"]
    assert rendered["hook_duration_sec"] == 45.0
    assert rendered["hook_max_scene_sec"] == 3.5
    assert rendered["framing_preset"] == "dynamic_alternating"
    assert rendered["outro_image_path"] == str(card.resolve())
    assert rendered["outro_duration_sec"] == 11.0
    assert rendered["audio_language"] == "en"
    assert rendered["video_title"] == state.current_name
    # the stable name stays, and the readable copy sits next to it
    assert (captured["output_dir"] / "final_video.mp4").is_file()
    copies = list(captured["output_dir"].glob("*_en_*.mp4"))
    assert len(copies) == 1 and copies[0].read_bytes() == b"video"


def test_render_action_defaults_keep_the_old_behaviour(tmp_path, monkeypatch):
    state, captured = _render_state(tmp_path, monkeypatch)
    state.start_task("render", {"ffmpeg": "ffmpeg-test"})
    captured["job_function"](lambda _text: None, lambda _phase, _value: None, threading.Event())
    rendered = captured["options"]
    assert rendered["hook_duration_sec"] == 0.0
    assert rendered["framing_preset"] == "standard"
    assert rendered["outro_image_path"] is None


def test_render_action_rejects_bad_framing_and_outro_outside_the_project(tmp_path, monkeypatch):
    state, _captured = _render_state(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        state.start_task("render", {"ffmpeg": "ffmpeg-test", "framing_preset": "spinning"})
    outside = tmp_path / "elsewhere.png"
    outside.write_bytes(b"x")
    with pytest.raises(ValueError):
        state.start_task("render", {"ffmpeg": "ffmpeg-test", "outro_image_path": str(outside)})
