import json
from pathlib import Path

import pytest

from flowbatch.models import SceneSpec
from flowbatch.word_align import WordAlignError
from flowbatch.renderer import (
    RenderError,
    _render_scene_clip,
    build_timeline_plan,
    render_project,
)


def test_scene_clip_uses_eased_center_locked_zoom_only_and_manual_cpu_threads(tmp_path, monkeypatch):
    image = tmp_path / "001.png"
    image.write_bytes(b"image placeholder")
    scene = SceneSpec(number=1, prompt="visual", start_sec=0, end_sec=2, narration="A sentence.", image_path=image)
    scheduled = build_timeline_plan([scene], fps=30).scheduled[0]
    captured = {}

    def fake_run(_ffmpeg, args, **kwargs):
        captured["args"] = args
        captured.update(kwargs)

    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", fake_run)
    _render_scene_clip(
        "ffmpeg-test", scheduled, tmp_path / "clip.mp4",
        width=128, height=72, fps=30, zoom=0.08, zoom_in=True,
        encoder="libx264", threads=3, transition_sec=0,
        is_first=True, is_last=True, subtitle_file=None,
        cwd=tmp_path, log=None, cancel_event=None, progress=None,
    )

    args = captured["args"]
    filters = args[args.index("-vf") + 1]
    assert "zoompan=z='1+0.08000*" in filters
    assert "3-2*(" in filters  # smoothstep easing; no abrupt start/stop
    assert "x='iw/2-(iw/zoom/2)'" in filters and "y='ih/2-(ih/zoom/2)'" in filters
    assert "rotate=" not in filters and "shake" not in filters and "sin(" not in filters
    assert captured["threads"] == 3
    assert args[args.index("-c:v") + 1] == "libx264"
    assert args[args.index("-threads") + 1] == "3"


def test_render_project_uses_one_smooth_zoom_direction_and_records_selected_resources(tmp_path, monkeypatch):
    image = tmp_path / "001.png"
    image.write_bytes(b"image placeholder")
    scenes = [
        SceneSpec(number=1, prompt="first", start_sec=0, end_sec=1, image_path=image),
        SceneSpec(number=2, prompt="second", start_sec=1, end_sec=2, image_path=image),
    ]
    calls = []

    def fake_scene(_ffmpeg, _scheduled, output_file, **kwargs):
        calls.append(kwargs)
        output_file.write_bytes(b"clip")

    def fake_run(_ffmpeg, args, **_kwargs):
        Path(args[-1]).write_bytes(b"video")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", fake_run)
    result = render_project(
        scenes, tmp_path / "output", ffmpeg="ffmpeg-test", fps=30,
        encoder="h264_nvenc", threads=6, zoom=0.08,
    )

    assert len(calls) == 2
    assert all(call["zoom_in"] is True for call in calls)
    assert all(call["encoder"] == "h264_nvenc" and call["threads"] == 6 for call in calls)
    manifest = json.loads(result["manifest"].read_text(encoding="utf-8"))
    assert manifest["video_encoder"] == "h264_nvenc"
    assert manifest["cpu_filter_threads"] == 6
    assert result["video"].read_bytes() == b"video"


def test_render_progress_is_overall_monotonic_and_reaches_completion(tmp_path, monkeypatch):
    image = tmp_path / "001.png"
    image.write_bytes(b"image placeholder")
    scenes = [
        SceneSpec(number=1, prompt="first", start_sec=0, end_sec=1, image_path=image),
        SceneSpec(number=2, prompt="second", start_sec=1, end_sec=2, image_path=image),
    ]
    updates = []

    def fake_scene(_ffmpeg, _scheduled, output_file, *, progress=None, **_kwargs):
        output_file.write_bytes(b"clip")
        if progress:
            progress(0.25)
            progress(1.0)

    def fake_run(_ffmpeg, args, *, progress=None, **_kwargs):
        if progress:
            progress(0.35)
            progress(1.0)
        Path(args[-1]).write_bytes(b"video")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", fake_run)
    render_project(
        scenes, tmp_path / "progress-output", ffmpeg="ffmpeg-test", fps=30,
        progress=lambda phase, fraction: updates.append((phase, fraction)),
    )

    percentages = [fraction for _phase, fraction in updates]
    assert percentages == sorted(percentages)
    assert percentages[-1] == 1.0
    assert any("Рендер сцены 001" in phase for phase, _ in updates)
    assert any("Склейка сцен" in phase for phase, _ in updates)
    assert any("Финальная сборка MP4" in phase for phase, _ in updates)


def test_scene_clip_embeds_matching_audio_and_pads_only_to_scene_end(tmp_path, monkeypatch):
    image = tmp_path / "001.png"
    audio = tmp_path / "001.wav"
    image.write_bytes(b"image placeholder")
    audio.write_bytes(b"audio placeholder")
    scene = SceneSpec(number=1, prompt="visual", start_sec=0, end_sec=2, narration="Spoken words.", image_path=image)
    scheduled = build_timeline_plan([scene], fps=30).scheduled[0]
    captured = {}
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", lambda _ffmpeg, args, **kwargs: captured.update(args=args, **kwargs))

    _render_scene_clip(
        "ffmpeg-test", scheduled, tmp_path / "clip.mp4",
        width=128, height=72, fps=30, zoom=0, zoom_in=True,
        encoder="libx264", threads=2, transition_sec=0,
        is_first=True, is_last=True, subtitle_file=None,
        cwd=tmp_path, log=None, cancel_event=None, progress=None,
        audio_file=audio, include_audio_track=True,
    )

    args = captured["args"]
    assert str(audio) in args
    assert "1:a:0" in args
    assert "-an" not in args
    audio_filter = args[args.index("-af") + 1]
    assert "apad=whole_dur=2.000000" in audio_filter
    assert "atrim=duration=2.000000" in audio_filter
    assert args[args.index("-c:a") + 1] == "aac"


def test_render_project_embeds_each_audio_and_times_subtitles_to_its_clip(tmp_path, monkeypatch):
    image = tmp_path / "frame.png"
    image.write_bytes(b"image placeholder")
    audio_1 = tmp_path / "001.wav"
    audio_2 = tmp_path / "002.wav"
    audio_1.write_bytes(b"audio 1")
    audio_2.write_bytes(b"audio 2")
    scenes = [
        SceneSpec(number=1, prompt="first", start_sec=0, end_sec=2, narration="First sentence.", image_path=image),
        SceneSpec(number=2, prompt="second", start_sec=2, end_sec=4, narration="Second sentence.", image_path=image),
    ]
    scene_calls = []
    ffmpeg_calls = []

    def fake_scene(_ffmpeg, _scheduled, output_file, **kwargs):
        scene_calls.append(kwargs)
        output_file.write_bytes(b"clip")

    def fake_run(_ffmpeg, args, **_kwargs):
        ffmpeg_calls.append(args)
        Path(args[-1]).write_bytes(b"video")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", fake_run)
    monkeypatch.setattr(
        "flowbatch.renderer._probe_audio_duration",
        lambda _ffmpeg, path: {"001.wav": 1.5, "002.wav": 1.2}[Path(path).name],
    )
    result = render_project(
        scenes, tmp_path / "scene-audio-output", ffmpeg="ffmpeg-test", fps=30,
        audio_files=[audio_1, audio_2], bg_music_enabled=False,
    )

    # 1.15.51: clips take the normalized 48 kHz stereo PCM files, not the raw inputs.
    assert [call["audio_file"].name for call in scene_calls] == ["001.wav", "002.wav"]
    assert all(call["audio_file"].parent.name == "audio_norm" for call in scene_calls)
    assert all(call["include_audio_track"] for call in scene_calls)
    subtitles = result["srt"].read_text(encoding="utf-8-sig")
    assert "00:00:00,000 --> 00:00:01,500" in subtitles
    assert "00:00:01,600 --> 00:00:02,800" in subtitles
    concat_call = next(call for call in ffmpeg_calls if "concat" in call)  # 1.15.51: normalization runs first
    assert "0:a:0" in concat_call  # concatenation keeps embedded scene audio
    final_mux = ffmpeg_calls[-1]
    assert any("[0:a:0]" in str(item) for item in final_mux)  # final mix takes the already-synced track
    assert "-filter_complex" in final_mux and "-stream_loop" not in final_mux  # no music in this test
    assert result["audio"] is None
    manifest = json.loads(result["manifest"].read_text(encoding="utf-8"))
    assert manifest["audio_mode"] == "per_scene_embedded"
    assert manifest["scene_audio_embedded"] is True
    assert manifest["audio_scene_count"] == 2


def test_render_project_falls_back_to_script_duration_when_narrated_scene_audio_is_missing(tmp_path, monkeypatch):
    image = tmp_path / "frame.png"
    image.write_bytes(b"image placeholder")
    audio_1 = tmp_path / "001.wav"
    audio_1.write_bytes(b"audio 1")
    scenes = [
        SceneSpec(number=1, prompt="first", start_sec=0, end_sec=3, narration="First.", image_path=image),
        SceneSpec(number=2, prompt="second", start_sec=3, end_sec=6, narration="Second.", image_path=image),
    ]
    rendered = []
    logs = []

    def fake_scene(_ffmpeg, scheduled, output_file, **kwargs):
        rendered.append((scheduled, kwargs))
        output_file.write_bytes(b"clip")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", lambda _ffmpeg, args, **_kw: Path(args[-1]).write_bytes(b"video"))
    monkeypatch.setattr("flowbatch.renderer._probe_audio_duration", lambda *_args: 1.2)

    result = render_project(
        scenes, tmp_path / "missing-audio-output", ffmpeg="ffmpeg-test", fps=30,
        audio_files=[audio_1], log=logs.append, bg_music_enabled=False,
    )

    assert rendered[0][0].frames == 39  # 1.2 s + 0.1 s pad_tail = 1.3 s at 30 fps
    assert rendered[1][0].frames == 90  # missing audio -> keeps 3.0 s script timing
    assert rendered[1][1]["audio_file"] is None and rendered[1][1]["include_audio_track"] is True
    assert any("002" in warning for warning in result["warnings"])
    assert any("002" in line for line in logs)


def test_render_project_rejects_incomplete_legacy_full_track_before_rendering(tmp_path, monkeypatch):
    image = tmp_path / "frame.png"
    image.write_bytes(b"image placeholder")
    audio = tmp_path / "Narration_full.wav"
    audio.write_bytes(b"audio")
    scene = SceneSpec(number=1, prompt="first", start_sec=0, end_sec=2, narration="Line.", image_path=image)
    monkeypatch.setattr("flowbatch.renderer._probe_audio_duration", lambda *_args: 1.2)
    monkeypatch.setattr(
        "flowbatch.renderer._render_scene_clip",
        lambda *_args, **_kwargs: pytest.fail("Preflight must reject the short full track before rendering."),
    )

    with pytest.raises(RenderError, match="Общая озвучка длится"):
        render_project(
            [scene], tmp_path / "short-full-track-output", ffmpeg="ffmpeg-test", fps=30,
            audio_files=[audio],
        )


def test_render_project_extends_overlong_scene_and_shifts_following_scenes(tmp_path, monkeypatch):
    image = tmp_path / "frame.png"
    image.write_bytes(b"image placeholder")
    audio_1 = tmp_path / "001.wav"
    audio_2 = tmp_path / "002.wav"
    audio_1.write_bytes(b"audio 1")
    audio_2.write_bytes(b"audio 2")
    scenes = [
        SceneSpec(number=1, prompt="first", start_sec=0, end_sec=1, narration="Long first line.", image_path=image),
        SceneSpec(number=2, prompt="second", start_sec=2, end_sec=3, narration="Second line.", image_path=image),
    ]
    rendered = []

    def fake_scene(_ffmpeg, scheduled, output_file, **kwargs):
        rendered.append(scheduled)
        output_file.write_bytes(b"clip")

    def fake_run(_ffmpeg, args, **_kwargs):
        Path(args[-1]).write_bytes(b"video")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", fake_run)
    monkeypatch.setattr(
        "flowbatch.renderer._probe_audio_duration",
        lambda _ffmpeg, path: {"001.wav": 1.5, "002.wav": 0.5}[Path(path).name],
    )
    result = render_project(
        scenes, tmp_path / "retimed-output", ffmpeg="ffmpeg-test", fps=30,
        audio_files=[audio_1, audio_2],
    )

    assert rendered[0].start_sec == 0
    assert rendered[0].end_sec == 1.6  # 1.5 s speech plus 0.1 s tail margin
    assert rendered[1].start_sec == 2.6  # later scenes shift while the original 1 s gap remains
    assert rendered[1].end_sec == 3.2  # Audio-Driven Duration: 0.5 s speech + 0.1 s tail margin = 0.6 s
    assert result["duration_sec"] == 3.2
    subtitles = result["srt"].read_text(encoding="utf-8-sig")
    assert "00:00:02,600 --> 00:00:03,100" in subtitles
    timeline = result["timeline"].read_text(encoding="utf-8-sig")
    assert "002,2.600000,3.200000" in timeline
    manifest = json.loads(result["manifest"].read_text(encoding="utf-8"))
    assert manifest["master_duration_seconds"] == 3.0
    assert manifest["duration_seconds"] == 3.2
    assert manifest["timeline_adjusted_to_audio"] is True
    assert manifest["retimed_scenes"][0]["number"] == 1


def test_all_twelve_reported_audio_overruns_are_automatically_retimed(tmp_path, monkeypatch):
    image = tmp_path / "frame.png"
    image.write_bytes(b"image placeholder")
    measurements = {
        1: (23.0, 24.05), 2: (22.0, 22.21), 3: (23.0, 25.25),
        4: (23.0, 26.29), 5: (23.0, 24.57), 6: (22.0, 27.73),
        12: (23.0, 23.37), 13: (22.0, 22.97), 21: (20.0, 20.25),
        22: (21.0, 22.73), 26: (22.0, 23.05), 29: (21.0, 21.85),
    }
    scenes = []
    audio_files = []
    cursor = 0.0
    for number, (master_duration, _audio_duration) in measurements.items():
        scenes.append(SceneSpec(
            number=number, prompt="visual", start_sec=cursor, end_sec=cursor + master_duration,
            narration="A line of narration.", image_path=image,
        ))
        cursor += master_duration
        audio = tmp_path / f"{number:03d}.wav"
        audio.write_bytes(b"audio")
        audio_files.append(audio)
    rendered = []

    def fake_scene(_ffmpeg, scheduled, output_file, **_kwargs):
        rendered.append(scheduled)
        output_file.write_bytes(b"clip")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", lambda _ffmpeg, args, **_kwargs: Path(args[-1]).write_bytes(b"video"))
    monkeypatch.setattr(
        "flowbatch.renderer._probe_audio_duration",
        lambda _ffmpeg, path: measurements[int(Path(path).stem)][1],
    )
    result = render_project(
        scenes, tmp_path / "all-overruns-output", ffmpeg="ffmpeg-test", fps=30,
        audio_files=audio_files,
    )

    manifest = json.loads(result["manifest"].read_text(encoding="utf-8"))
    assert [item["number"] for item in manifest["retimed_scenes"]] == list(measurements)
    assert len(rendered) == 12
    for scheduled in rendered:
        required_audio = measurements[scheduled.scene.number][1]
        assert scheduled.end_sec - scheduled.start_sec >= required_audio + 0.10 - 1e-9
    assert result["duration_sec"] > cursor + sum(
        audio_duration - master_duration
        for master_duration, audio_duration in measurements.values()
    )
    assert manifest["master_duration_seconds"] == cursor
    assert manifest["timeline_adjusted_to_audio"] is True


def _fake_normalize(_ffmpeg, _source, target, **_kwargs):
    """Stand-in for the FFmpeg normalization step: writes a placeholder at the target path."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"pcm")
    return target


def test_render_project_extends_audio_over_twice_the_scene_duration_and_reports_the_file(tmp_path, monkeypatch):
    class _Stop(Exception):
        pass

    image = tmp_path / "frame.png"
    audio = tmp_path / "001.wav"
    image.write_bytes(b"image placeholder")
    audio.write_bytes(b"audio")
    scene = SceneSpec(number=1, prompt="visual", start_sec=0, end_sec=1, narration="Line.", image_path=image)
    monkeypatch.setattr("flowbatch.renderer._probe_audio_duration", lambda *_args: 2.01)
    monkeypatch.setattr("flowbatch.renderer._normalize_audio_file", _fake_normalize)
    monkeypatch.setattr("flowbatch.renderer._detect_speech_intervals", lambda *_args: [(0.0, 2.0)])
    reported: list[list[dict]] = []
    from flowbatch import renderer as renderer_module

    original_retime = renderer_module._retime_plan_for_audio

    def recording_retime(*args, **kwargs):
        result = original_retime(*args, **kwargs)  # must not raise any more
        reported.append(kwargs.get("oversized") or [])
        return result

    monkeypatch.setattr("flowbatch.renderer._retime_plan_for_audio", recording_retime)

    def stop_before_encoding(*_args, **_kwargs):
        raise _Stop()

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", stop_before_encoding)

    with pytest.raises(_Stop):
        render_project(
            [scene], tmp_path / "long-audio-output", ffmpeg="ffmpeg-test", fps=30, audio_files=[audio],
        )
    assert reported and reported[0][0]["file"] == "001.wav"
    assert reported[0][0]["audio_sec"] == 2.01


def test_bilingual_timing_uses_longer_language_without_shortening_current_subtitles(tmp_path, monkeypatch):
    image = tmp_path / "frame.png"
    image.write_bytes(b"image placeholder")
    english = tmp_path / "001_en.wav"
    russian = tmp_path / "001_ru.wav"
    english.write_bytes(b"english")
    russian.write_bytes(b"russian")
    scene = SceneSpec(number=1, prompt="visual", start_sec=0, end_sec=1, narration="Spoken line.", image_path=image)
    captured = []

    def fake_scene(_ffmpeg, scheduled, output_file, **kwargs):
        captured.append(scheduled)
        output_file.write_bytes(b"clip")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", lambda _ffmpeg, args, **_kwargs: Path(args[-1]).write_bytes(b"video"))
    monkeypatch.setattr(
        "flowbatch.renderer._probe_audio_duration",
        lambda _ffmpeg, path: {"001_en.wav": 0.7, "001_ru.wav": 1.25}[Path(path).name],
    )
    result = render_project(
        [scene], tmp_path / "bilingual-retiming-output", ffmpeg="ffmpeg-test", fps=30,
        audio_files=[english], timing_reference_audio_files=[russian],
    )

    assert captured[0].end_sec == 1.3666666666666667
    subtitles = result["srt"].read_text(encoding="utf-8-sig")
    assert "00:00:00,000 --> 00:00:00,700" in subtitles

    russian_result = render_project(
        [scene], tmp_path / "bilingual-retiming-ru-output", ffmpeg="ffmpeg-test", fps=30,
        audio_files=[russian], timing_reference_audio_files=[english],
    )
    assert captured[1].end_sec == captured[0].end_sec  # the RU pass gets the same shared visual timing
    russian_subtitles = russian_result["srt"].read_text(encoding="utf-8-sig")
    assert "00:00:00,000 --> 00:00:01,250" in russian_subtitles


def test_render_project_uses_text_alignment_word_times_when_installed(tmp_path, monkeypatch):
    image = tmp_path / "frame.png"
    image.write_bytes(b"image placeholder")
    audio_1 = tmp_path / "001.wav"
    audio_1.write_bytes(b"audio 1")
    scenes = [
        SceneSpec(number=1, prompt="first", start_sec=0, end_sec=3, narration="Alpha beta.", image_path=image),
    ]
    align_calls = []

    def fake_align(_ffmpeg, models_dir, audio_path, text, duration, language=None):
        align_calls.append((str(models_dir), Path(audio_path).name, text, duration, language))
        return [(0.25, 0.75), (1.0, 1.6)]

    def fake_scene(_ffmpeg, _scheduled, output_file, **_kwargs):
        output_file.write_bytes(b"clip")

    def fake_run(_ffmpeg, args, **_kwargs):
        Path(args[-1]).write_bytes(b"video")

    monkeypatch.setattr("flowbatch.renderer.align_scene", fake_align)
    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", fake_run)
    monkeypatch.setattr("flowbatch.renderer._probe_audio_duration", lambda *_args: 1.8)
    result = render_project(
        scenes, tmp_path / "out", ffmpeg="ffmpeg-test", fps=30,
        audio_files=[audio_1], word_align_models_dir=tmp_path / "models",
    )

    assert align_calls == [(str(tmp_path / "models"), "001.wav", "Alpha beta.", 1.8, "en")]  # default language
    subtitles = result["srt"].read_text(encoding="utf-8-sig")
    assert "00:00:00,250 -->" in subtitles  # the caption appears with the first aligned word
    ass = (tmp_path / "out" / "subtitles.ass").read_text(encoding="utf-8-sig")
    assert "Dialogue: 0,0:00:01.00," in ass  # karaoke highlight of the second word starts at its aligned time
    manifest = json.loads(result["manifest"].read_text(encoding="utf-8"))
    assert manifest["subtitle_timing"]["mode"] == "word_aligned"
    assert manifest["subtitle_timing"]["word_aligned_scenes"] == [1]


def test_render_project_falls_back_when_text_alignment_fails(tmp_path, monkeypatch):
    image = tmp_path / "frame.png"
    image.write_bytes(b"image placeholder")
    audio_1 = tmp_path / "001.wav"
    audio_1.write_bytes(b"audio 1")
    scenes = [
        SceneSpec(number=1, prompt="first", start_sec=0, end_sec=3, narration="Alpha beta.", image_path=image),
    ]

    def failing_align(*_args):
        raise WordAlignError("Аудио слишком короткое для текста сцены: выравнивание не сошлось.")

    def fake_scene(_ffmpeg, _scheduled, output_file, **_kwargs):
        output_file.write_bytes(b"clip")

    def fake_run(_ffmpeg, args, **_kwargs):
        Path(args[-1]).write_bytes(b"video")

    monkeypatch.setattr("flowbatch.renderer.align_scene", failing_align)
    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", fake_run)
    monkeypatch.setattr("flowbatch.renderer._probe_audio_duration", lambda *_args: 1.8)
    result = render_project(
        scenes, tmp_path / "out", ffmpeg="ffmpeg-test", fps=30,
        audio_files=[audio_1], word_align_models_dir=tmp_path / "models",
    )

    manifest = json.loads(result["manifest"].read_text(encoding="utf-8"))
    assert manifest["subtitle_timing"]["mode"] != "word_aligned"
    assert manifest["subtitle_timing"]["word_align_failed_scenes"] == [1]
    assert any("Выравнивание по тексту не сработало" in warning for warning in manifest.get("warnings", []))
