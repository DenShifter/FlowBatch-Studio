import threading
from pathlib import Path

import pytest

from flowbatch.models import SceneSpec
from flowbatch.renderer import (
    ZOOM_SUPERSAMPLE,
    RenderError,
    _piece_thread_count,
    _render_scene_clip,
    _render_worker_count,
    build_timeline_plan,
    render_project,
)


def _scene_args(tmp_path, monkeypatch, zoom):
    image = tmp_path / "001.png"
    image.write_bytes(b"image placeholder")
    scene = SceneSpec(number=1, prompt="visual", start_sec=0, end_sec=2, narration="", image_path=image)
    scheduled = build_timeline_plan([scene], fps=24).scheduled[0]
    captured = {}
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", lambda _ffmpeg, args, **_kw: captured.update(args=args))
    _render_scene_clip(
        "ffmpeg-test", scheduled, tmp_path / "clip.mp4",
        width=1280, height=720, fps=24, zoom=zoom, zoom_in=True,
        encoder="libx264", threads=2, transition_sec=0,
        is_first=True, is_last=True, subtitle_file=None,
        cwd=tmp_path, log=None, cancel_event=None, progress=None,
    )
    return captured["args"], scheduled.frames


def test_zoom_reads_the_still_once_and_zoompan_emits_every_frame(tmp_path, monkeypatch):
    args, frames = _scene_args(tmp_path, monkeypatch, zoom=0.08)
    assert "-loop" not in args  # no per-frame re-decoding of the photo
    assert args[args.index("-i") + 1].endswith("001.png")
    filters = args[args.index("-vf") + 1]
    assert f":d={frames}:" in filters
    assert f"scale={1280 * ZOOM_SUPERSAMPLE}:{720 * ZOOM_SUPERSAMPLE}" in filters
    assert f"crop={1280 * ZOOM_SUPERSAMPLE}:{720 * ZOOM_SUPERSAMPLE}" in filters
    assert "s=1280x720" in filters and "fps=24" in filters
    assert "flags=lanczos" in filters  # 1.16.1: the supersampled copy is scaled with lanczos
    assert args[args.index("-frames:v") + 1] == str(frames)


def test_zero_zoom_keeps_the_static_loop_path(tmp_path, monkeypatch):
    args, _frames = _scene_args(tmp_path, monkeypatch, zoom=0)
    assert args[args.index("-loop") + 1] == "1"
    filters = args[args.index("-vf") + 1]
    assert "zoompan" not in filters


def test_parallel_workers_are_limited_and_share_the_cpu(monkeypatch):
    monkeypatch.setattr("flowbatch.renderer.os.cpu_count", lambda: 8)
    assert _render_worker_count("libx264", 1) == 1
    assert _render_worker_count("libx264", 50) == 4  # half of the cores, at least 3
    assert _render_worker_count("h264_nvenc", 50) == 2
    assert _piece_thread_count("libx264", 4, 3) == 2
    assert _piece_thread_count("h264_nvenc", 4, 2) == 4  # hardware encoders keep the user's value
    monkeypatch.setattr("flowbatch.renderer.os.cpu_count", lambda: 2)
    assert _render_worker_count("libx264", 2) == 2
    assert _piece_thread_count("libx264", 4, 2) == 1


def _two_scene_project(tmp_path):
    image = tmp_path / "001.png"
    image.write_bytes(b"image placeholder")
    return [
        SceneSpec(number=1, prompt="first", start_sec=0, end_sec=1, image_path=image),
        SceneSpec(number=2, prompt="second", start_sec=2, end_sec=3, image_path=image),
        SceneSpec(number=3, prompt="third", start_sec=3, end_sec=4, image_path=image),
    ]


def test_scene_clips_render_concurrently_but_concat_keeps_timeline_order(tmp_path, monkeypatch):
    monkeypatch.setattr("flowbatch.renderer.os.cpu_count", lambda: 8)
    scenes = _two_scene_project(tmp_path)
    barrier = threading.Barrier(2, timeout=5)  # passes only if two clips encode at the same time
    finished_order = []
    lock = threading.Lock()

    def fake_scene(_ffmpeg, _scheduled, output_file, **_kwargs):
        if output_file.name in ("Scene_001.mp4", "Scene_002.mp4"):
            barrier.wait()
        output_file.write_bytes(b"clip")
        with lock:
            finished_order.append(output_file.name)

    def fake_run(_ffmpeg, args, **_kwargs):
        Path(args[-1]).write_bytes(b"video")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", fake_run)
    result = render_project(scenes, tmp_path / "out", ffmpeg="ffmpeg-test", fps=24, encoder="libx264", threads=2)

    concat_lines = (tmp_path / "out" / "concat_list.txt").read_text(encoding="utf-8").splitlines()
    names = [line.split("/")[-1].strip("'") for line in concat_lines if line.startswith("file ")]
    # Scene 1 ends at 1 s and scene 2 starts at 2 s, so a black gap sits between them in the timeline.
    assert names == ["Scene_001.mp4", "Gap_001.mp4", "Scene_002.mp4", "Scene_003.mp4"]
    assert result["video"].read_bytes() == b"video"


def test_a_failed_clip_stops_the_render_with_its_error(tmp_path, monkeypatch):
    monkeypatch.setattr("flowbatch.renderer.os.cpu_count", lambda: 8)
    scenes = _two_scene_project(tmp_path)

    def fake_scene(_ffmpeg, _scheduled, output_file, **_kwargs):
        if output_file.name == "Scene_002.mp4":
            raise RenderError("Сцена 002 не отрендерилась.")
        output_file.write_bytes(b"clip")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", lambda *_a, **_k: None)
    with pytest.raises(RenderError, match="Сцена 002"):
        render_project(scenes, tmp_path / "out", ffmpeg="ffmpeg-test", fps=24, encoder="libx264", threads=2)
    assert not (tmp_path / "out" / "final_video.mp4").exists()


def test_zoom_source_is_capped_at_7680_px_so_1080p_gets_4x():
    # 1.16.1: the cap is 7680 px, so 1080p reaches the 4x supersampling asked for (7680 px source).
    from flowbatch.renderer import _zoom_supersample

    assert _zoom_supersample(1280) == 4   # 5120 px source (720p)
    assert _zoom_supersample(1920) == 4   # 7680 px source (1080p)
    assert _zoom_supersample(2560) == 3   # 7680 px source (1440p)
    assert _zoom_supersample(3840) == 2   # 7680 px source (4K)
    assert _zoom_supersample(7680) == 1   # anything wider would exceed the cap


def test_intermediate_files_go_to_work_dir_and_deliverables_stay_in_output(tmp_path, monkeypatch):
    monkeypatch.setattr("flowbatch.renderer.os.cpu_count", lambda: 4)
    scenes = _two_scene_project(tmp_path)
    output = tmp_path / "project" / "output"
    work = tmp_path / "temp-disk" / "render_work" / "en"

    def fake_scene(_ffmpeg, _scheduled, output_file, **_kwargs):
        output_file.write_bytes(b"clip")

    def fake_run(_ffmpeg, args, **_kwargs):
        Path(args[-1]).write_bytes(b"video")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", fake_run)
    result = render_project(scenes, output, ffmpeg="ffmpeg-test", fps=24, work_dir=work)

    assert (work / "scene_clips" / "Scene_001.mp4").is_file()
    assert (work / "concat_list.txt").is_file()
    assert (work / "timeline_with_subtitles.mp4").is_file()
    assert not (output / "scene_clips").exists()
    assert Path(result["video"]).parent == output.resolve()
    assert (output / "subtitles.ass").is_file()  # the subtitle deliverable stays with the video


def test_more_cores_allow_more_parallel_cpu_clips_up_to_six(monkeypatch):
    monkeypatch.setattr("flowbatch.renderer.os.cpu_count", lambda: 16)
    assert _render_worker_count("libx264", 50) == 6
    monkeypatch.setattr("flowbatch.renderer.os.cpu_count", lambda: 2)
    assert _render_worker_count("libx264", 50) == 2  # never more workers than cores
    assert _render_worker_count("h264_nvenc", 50) == 2
