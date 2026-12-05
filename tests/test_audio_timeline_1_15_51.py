"""1.15.51: audio normalization (48 kHz, stereo, pcm_s16le), timeline from actual durations,
and voice-hold reset when the batch limits change."""
import csv
import json
import subprocess
import wave
from pathlib import Path

import pytest

from flowbatch import renderer
from flowbatch import web_server
from flowbatch.ffmpeg import find_ffmpeg
from flowbatch.models import SceneSpec
from flowbatch.renderer import (
    AUDIO_CHANNELS,
    AUDIO_PCM_CODEC,
    AUDIO_SAMPLE_RATE,
    _normalize_audio_args,
    _normalize_audio_file,
    _retime_plan_for_audio,
    build_timeline_plan,
    merge_audio_files,
    render_project,
    scene_timeline_spans,
)
from flowbatch.web_server import WebState, _voice_text_metrics, voice_batch_stale_reason, voice_batch_limits

FFMPEG = find_ffmpeg()
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="FFmpeg binary is not available")


# ---- 1. normalization arguments ---------------------------------------------------------------

def test_normalization_targets_48k_stereo_pcm_without_padding_when_no_slot_is_given():
    args = _normalize_audio_args(None)
    graph = args[args.index("-af") + 1]
    assert "aresample=48000" in graph
    assert "aformat=sample_fmts=s16:channel_layouts=stereo" in graph
    assert "apad" not in graph and "atrim" not in graph
    assert args[args.index("-ar") + 1] == "48000"
    assert args[args.index("-ac") + 1] == "2"
    assert args[args.index("-c:a") + 1] == "pcm_s16le"
    assert "-vn" in args


def test_normalization_pads_and_trims_to_the_exact_slot():
    args = _normalize_audio_args(1.6)
    graph = args[args.index("-af") + 1]
    assert "apad=whole_dur=1.600000" in graph
    assert "atrim=duration=1.600000" in graph
    assert (AUDIO_SAMPLE_RATE, AUDIO_CHANNELS, AUDIO_PCM_CODEC) == (48000, 2, "pcm_s16le")


@needs_ffmpeg
def test_real_normalization_writes_48k_stereo_pcm_padded_with_exact_silence(tmp_path):
    source = tmp_path / "source.wav"
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1.234:sample_rate=44100",
         "-ac", "1", str(source)],
        check=True,
    )
    target = _normalize_audio_file(FFMPEG, source, tmp_path / "out" / "001.wav", duration=1.6, cwd=tmp_path)

    with wave.open(str(target), "rb") as handle:
        assert handle.getframerate() == 48000
        assert handle.getnchannels() == 2
        assert handle.getsampwidth() == 2  # 16-bit PCM
        frames = handle.getnframes()
        raw = handle.readframes(frames)
    assert frames == round(1.6 * 48000)  # the slot length, to the sample
    tail = raw[-int(0.3 * 48000) * 4:]  # last 0.3 s lie after the 1.234 s source ends
    assert tail == bytes(len(tail))  # the added pause is digital silence in the same format


# ---- 2. timeline from actual durations ---------------------------------------------------------

def _scene(number: int, start: float, end: float) -> SceneSpec:
    return SceneSpec(number=number, prompt="p", start_sec=start, end_sec=end, narration=f"Line {number}.")


def test_spans_are_contiguous_and_match_the_plan_to_the_sample():
    plan = build_timeline_plan([_scene(1, 0, 1), _scene(2, 1, 2.5), _scene(3, 2.5, 4)], fps=30)
    spans = scene_timeline_spans(plan.scheduled, plan.fps)
    for index, (start, end) in enumerate(spans):
        assert round(start * AUDIO_SAMPLE_RATE) == round(plan.scheduled[index].start_frame * 1600)  # 48000/30
        assert abs(start - plan.scheduled[index].start_sec) < 1 / AUDIO_SAMPLE_RATE
        if index:
            assert spans[index - 1][1] == start  # no gap, no overlap
        assert end == round(plan.scheduled[index].end_frame * 1600) / AUDIO_SAMPLE_RATE


def test_black_gaps_between_scenes_are_part_of_the_running_sum():
    plan = build_timeline_plan([_scene(1, 0, 1), _scene(2, 2, 3)], fps=30)
    spans = scene_timeline_spans(plan.scheduled, plan.fps)
    assert spans[1][0] == 2.0  # the second scene starts after the one-second gap, not at 1.0


def test_extension_shifts_later_scenes_and_the_running_sum_follows_it():
    plan = build_timeline_plan([_scene(1, 0, 1), _scene(2, 2, 3)], fps=30)
    retimed, adjustments = _retime_plan_for_audio(plan, {1: 1.5})  # speech 1.5 s in a 1 s slot
    assert adjustments and adjustments[0]["render_end_sec"] == 1.6
    spans = scene_timeline_spans(retimed.scheduled, retimed.fps)
    assert spans[0] == (0.0, 1.6)
    assert spans[1][0] == 2.6  # 1.6 s scene + the 1 s gap that stays where it was


def test_long_timeline_does_not_drift_from_the_video_frames():
    scenes = [_scene(index, index * 2.0, index * 2.0 + 1.0 + (index % 7) / 30) for index in range(1, 301)]
    plan = build_timeline_plan(scenes, fps=30)
    spans = scene_timeline_spans(plan.scheduled, plan.fps)
    total_samples = round(plan.total_frames * 48000 / 30)
    assert round(spans[-1][1] * AUDIO_SAMPLE_RATE) == round(plan.scheduled[-1].end_frame * 48000 / 30)
    assert round(spans[-1][1] * AUDIO_SAMPLE_RATE) <= total_samples
    for (start, _end), item in zip(spans, plan.scheduled):
        assert round(start * AUDIO_SAMPLE_RATE) == round(item.start_frame * 48000 / 30)


def test_merged_narration_is_written_at_48k_stereo_pcm(tmp_path, monkeypatch):
    first, second = tmp_path / "a.wav", tmp_path / "b.wav"
    first.write_bytes(b"a")
    second.write_bytes(b"b")
    calls: list[list[str]] = []
    monkeypatch.setattr(renderer, "_run_ffmpeg", lambda _ff, args, **_kw: (calls.append(args), Path(args[-1]).write_bytes(b"x")))

    merge_audio_files("ffmpeg-test", [first, second], tmp_path / "joined.wav", cwd=tmp_path)

    args = calls[0]
    graph = args[args.index("-filter_complex") + 1]
    assert "aresample=48000" in graph and "aresample=44100" not in graph
    assert args[args.index("-ar") + 1] == "48000"
    assert args[args.index("-c:a") + 1] == "pcm_s16le"
    assert args[args.index("-ac") + 1] == "2"


def test_render_writes_timeline_csv_from_the_running_sum_and_reports_the_format(tmp_path, monkeypatch):
    image = tmp_path / "frame.png"
    image.write_bytes(b"image")
    audio_1, audio_2 = tmp_path / "001.wav", tmp_path / "002.wav"
    audio_1.write_bytes(b"one")
    audio_2.write_bytes(b"two")
    scenes = [
        SceneSpec(number=1, prompt="first", start_sec=0, end_sec=1, narration="Long first line.", image_path=image),
        SceneSpec(number=2, prompt="second", start_sec=2, end_sec=3, narration="Second line.", image_path=image),
    ]
    monkeypatch.setattr(renderer, "_render_scene_clip", lambda _ff, _sch, out, **_kw: out.write_bytes(b"clip"))
    monkeypatch.setattr(renderer, "_run_ffmpeg", lambda _ff, args, **_kw: Path(args[-1]).write_bytes(b"video"))
    monkeypatch.setattr(renderer, "_detect_speech_intervals", lambda *_args: [(0.0, 1.0)])
    monkeypatch.setattr(
        renderer, "_probe_audio_duration",
        lambda _ff, path: {"001.wav": 1.5, "002.wav": 0.5}[Path(path).name],
    )
    result = render_project(
        scenes, tmp_path / "out", ffmpeg="ffmpeg-test", fps=30,
        audio_files=[audio_1, audio_2], bg_music_enabled=False,
    )

    with open(tmp_path / "out" / "timeline.csv", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["start_seconds"] == "0.000000" and rows[0]["end_seconds"] == "1.600000"
    assert rows[1]["start_seconds"] == "2.600000"  # extension of scene 1 + the unchanged one-second gap
    assert rows[1]["end_seconds"] == "3.200000"  # Audio-Driven Duration: 0.5 s speech + 0.1 s tail pad = 0.6 s
    assert float(rows[1]["duration_seconds"]) == pytest.approx(0.6)
    manifest = json.loads((tmp_path / "out" / "render_manifest.json").read_text(encoding="utf-8"))
    assert manifest["narration_audio_format"] == {"sample_rate": 48000, "channels": 2, "codec": "pcm_s16le"}
    assert result["duration_sec"] == pytest.approx(3.2)


# ---- 3. voice hold reset when the batch limits change -----------------------------------------

def _master(*lines: str) -> bytes:
    parts = []
    for index, line in enumerate(lines, start=1):
        parts.append(
            f"Сцена {index:02d} — 00:{(index - 1) * 3:02d}–00:{index * 3:02d} (3 сек.)\n"
            f"Narration excerpt: {line}\nIMAGE PROMPT — ENGLISH:\nV.\n"
        )
    return "".join(parts).encode("utf-8")


def _candidates(*lines: str) -> list[dict]:
    return [{"number": index, "metrics": _voice_text_metrics(line)} for index, line in enumerate(lines, start=1)]


def _held(lines: list[str]) -> dict:
    rows = [{"number": index, "narration": line, "source_narration": line, "speech_text": line}
            for index, line in enumerate(lines, start=1)]
    return {
        "batch_id": "en-001-002-001-x", "number": 1, "start_number": 1, "end_number": len(lines),
        "scene_numbers": [row["number"] for row in rows], "language": "en", "voice_name": "Charon",
        "narration": "\n\n".join(lines), "source_narration": "\n\n".join(lines), "speech_text": "\n\n".join(lines),
        "scenes": rows, "direction": "", "model": "m",
        "batch_limits": voice_batch_limits(),
        "batch_candidates": _candidates(*lines),
    }


def test_held_group_stays_valid_under_unchanged_limits():
    item = _held(["One line.", "Two line."])
    assert voice_batch_stale_reason(item, [1, 2]) == ""


def test_held_group_is_stale_when_the_limits_change(monkeypatch):
    item = _held(["One line.", "Two line."])
    monkeypatch.setattr(web_server, "VOICE_BATCH_MAX_SCENES", 1)
    assert voice_batch_stale_reason(item, [1, 2]) == "лимиты батча изменились"


def test_held_group_is_stale_when_the_partition_no_longer_contains_it():
    item = _held(["One line.", "Two line.", "Three line.", "Four line."])
    # Same limits, but the candidates are now longer: 1-3 fit one group (180 s), scene 4 starts another.
    item["batch_candidates"] = [
        {"number": number, "metrics": {"bytes": 10, "words": 10, "seconds": 60.0}} for number in range(1, 5)
    ]
    assert voice_batch_stale_reason(item, [1, 2, 3, 4]) == "состав сцен не совпадает ни с одной актуальной группой батча"
    assert voice_batch_stale_reason(item, [1, 2]) == ""  # a held part of one current group is still valid


def test_held_group_with_a_missing_language_track_is_a_subset_of_its_group():
    item = _held(["One line.", "Two line."])
    assert voice_batch_stale_reason(item, [2]) == ""  # e.g. scene 1 has no track in this language


def test_hold_from_before_1_15_51_is_kept_because_its_partition_cannot_be_checked():
    item = _held(["One line.", "Two line."])
    item.pop("batch_limits")
    item.pop("batch_candidates")
    assert voice_batch_stale_reason(item, [1, 2]) == ""


def test_restart_with_changed_limits_drops_the_hold_and_logs_it(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    state = WebState(workspace)
    state.save_upload("master", "master.txt", _master("One line.", "Two line."))
    item = _held(["One line.", "Two line."])
    with state.voice_lock:
        state.voice_status = "error_hold"
        state.voice_current = dict(item)
        state.voice_pending = []
        state.voice_errors = [{"number": 1, "language": "en", "message": "x", "batch_id": item["batch_id"],
                               "scene_numbers": [1]}]
        state._persist_voice_hold()

    monkeypatch.setattr(web_server, "VOICE_BATCH_MAX_SCENES", 1)  # limits changed between versions
    restored = WebState(workspace)
    assert restored.voice_current is None
    assert not restored.voice_hold_path.exists()
    assert any("лимиты батча изменились" in row["message"] for row in restored.jobs.logs)


def test_persist_keeps_the_limits_that_were_saved_with_the_hold(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    item = _held(["One line."])
    item["batch_limits"] = {"target_scenes": 1}  # saved under other limits
    with state.voice_lock:
        state.voice_status = "error_hold"
        state.voice_current = dict(item)
        state.voice_pending = []
        state.voice_errors = []
        state._persist_voice_hold()
    assert state.voice_current["batch_limits"] == {"target_scenes": 1}  # setdefault does not overwrite
