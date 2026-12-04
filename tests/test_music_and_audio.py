"""1.15.47: background music (procedural ambient + the user's tracks), auto-ducking and YouTube loudness."""
import array
import math
import random
import wave
from pathlib import Path

import pytest

from flowbatch import music
from flowbatch.ffmpeg import build_audio_mix_filter
from flowbatch.models import BG_MUSIC_PRESET_LABELS, SceneSpec, validate_bg_music_options
from flowbatch.renderer import render_project
from flowbatch.web_server import WebState

SR = 44100


@pytest.fixture
def short_synth(monkeypatch):
    """The real synth loop is 30 s (about 5 s to render); tests use a 2 s loop with the same code path."""
    monkeypatch.setattr(music, "SYNTH_LOOP_SEC", 2)


def _tone_wav(path, freq, seconds, amp=0.5, start=0.0, end=None):
    """Stereo 44.1 kHz 16-bit WAV: a sine between start and end (seconds), silence elsewhere."""
    frames = round(seconds * SR)
    end = seconds if end is None else end
    samples = array.array("h", [0]) * (2 * frames)
    for i in range(frames):
        t = i / SR
        if start <= t < end:
            value = int(amp * 32767 * math.sin(2 * math.pi * freq * t))
            samples[2 * i] = value
            samples[2 * i + 1] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(SR)
        out.writeframes(samples.tobytes())
    return path


# ---------- A. procedural ambient: valid WAV of the exact length, for every preset ----------

@pytest.mark.parametrize("preset", music.SYNTH_PRESETS)
def test_each_synth_preset_writes_a_valid_stereo_wav_of_exact_duration(tmp_path, preset):
    target = music.synthesize_ambient_wav(preset, 1.5, tmp_path / f"{preset}.wav")
    with wave.open(str(target), "rb") as src:
        assert src.getnchannels() == 2
        assert src.getsampwidth() == 2  # 16-bit PCM
        assert src.getframerate() == 44100
        assert src.getnframes() == round(1.5 * 44100)
        frames = array.array("h")
        frames.frombytes(src.readframes(src.getnframes()))
    peak = max(max(frames), -min(frames))
    assert 1000 < peak <= 32767  # audible, no clipping
    assert sum(abs(v) for v in frames[:4000]) > 0


def test_synth_presets_sound_different_and_low_pass_keeps_highs_quiet():
    samples = {preset: music.synthesize_frames(preset, 1.0) for preset in music.SYNTH_PRESETS}
    assert len({tuple(s[:200]) for s in samples.values()}) == 3
    # low-pass: the average sample-to-sample step is smaller than the average level (no hiss, no harsh highs)
    for preset, frames in samples.items():
        left = frames[0::2]
        step = sum(abs(left[i + 1] - left[i]) for i in range(len(left) - 1)) / (len(left) - 1)
        level = sum(abs(v) for v in left) / len(left)
        assert step < level, preset


def test_synth_loop_closes_without_a_click():
    frames = music.synthesize_frames("epic_drone", 3.0)
    left = frames[0::2]
    steps = [abs(left[i + 1] - left[i]) for i in range(len(left) - 1)]
    seam = abs(left[0] - left[-1])
    assert seam <= max(steps)  # the loop joins like any two neighbouring samples


def test_unknown_synth_preset_is_refused():
    with pytest.raises(music.MusicError):
        music.synthesize_frames("disco", 1.0)


# ---------- B. library tracks and presets ----------

def test_library_only_picks_a_track_from_the_folder(tmp_path, short_synth):
    folder = tmp_path / "music"
    _tone_wav(folder / "a.wav", 220, 4.0)
    _tone_wav(folder / "b.wav", 330, 4.0)
    (folder / "notes.txt").write_text("not music", encoding="utf-8")
    cache = tmp_path / "cache"

    chosen = music.resolve_background("library_only", folder, cache_dir=cache, rng=random.Random(3))
    assert chosen["source"] == "library" and chosen["track"] in {"a.wav", "b.wav"}
    assert chosen["path"].is_file() and chosen["path"].parent == cache

    named = music.resolve_background("library_only", folder, track="b.wav", cache_dir=cache)
    assert named["track"] == "b.wav"


def test_track_names_cannot_escape_the_music_folder(tmp_path):
    folder = tmp_path / "music"
    _tone_wav(folder / "a.wav", 220, 4.0)
    with pytest.raises(music.MusicError):
        music.library_track(folder, "../a.wav")
    with pytest.raises(music.MusicError):
        music.library_track(folder, "missing.wav")


def test_auto_falls_back_to_the_synth_when_the_folder_is_empty(tmp_path, short_synth):
    empty = tmp_path / "music"
    empty.mkdir()
    chosen = music.resolve_background("auto", empty, cache_dir=tmp_path / "cache")
    assert chosen["source"] == "synth" and chosen["preset"] == "epic_drone"
    with wave.open(str(chosen["path"]), "rb") as src:
        assert src.getnframes() == 2 * SR


def test_auto_prefers_the_folder_when_it_has_tracks(tmp_path, short_synth):
    folder = tmp_path / "music"
    _tone_wav(folder / "only.wav", 220, 4.0)
    chosen = music.resolve_background("auto", folder, cache_dir=tmp_path / "cache")
    assert chosen["source"] == "library" and chosen["track"] == "only.wav"


def test_library_only_with_an_empty_folder_is_an_error(tmp_path):
    with pytest.raises(music.MusicError, match="нет треков"):
        music.resolve_background("library_only", tmp_path / "none", cache_dir=tmp_path / "cache")


def test_synth_preset_ignores_the_folder(tmp_path, short_synth):
    folder = tmp_path / "music"
    _tone_wav(folder / "only.wav", 220, 4.0)
    chosen = music.resolve_background("mystery_tension", folder, cache_dir=tmp_path / "cache")
    assert chosen["source"] == "synth" and chosen["preset"] == "mystery_tension"


def test_loop_crossfade_keeps_the_length_and_joins_the_seam():
    frames = array.array("h", [(i * 7) % 20000 for i in range(2 * 10 * SR)])  # 10 s of a sawtooth-like signal
    body = music.make_seamless_loop(frames, crossfade_sec=3.0)
    overlap = min(3 * SR, (len(frames) // 2) // 4)  # frames of the crossfade (a quarter of a short track at most)
    assert len(body) == len(frames) - 2 * overlap   # interleaved samples: the seam is blended, not repeated
    assert list(body[:2]) == list(frames[2 * overlap:2 * overlap + 2])  # the loop starts after the head


def test_music_options_are_validated():
    ok = validate_bg_music_options({"bg_music_preset": "calm_chronicle", "bg_music_volume": 0.3})
    assert ok["bg_music_volume"] == 0.3 and ok["audio_ducking_enabled"] and ok["loudnorm_enabled"]
    assert set(BG_MUSIC_PRESET_LABELS) == {"auto", "epic_drone", "mystery_tension", "calm_chronicle", "library_only"}
    with pytest.raises(ValueError):
        validate_bg_music_options({"bg_music_preset": "techno"})
    with pytest.raises(ValueError):
        validate_bg_music_options({"bg_music_volume": 0.9})
    with pytest.raises(ValueError):
        validate_bg_music_options({"bg_music_track": "sub/a.wav"})


# ---------- C. FFmpeg graph: sidechain ducking, loudness, fades, trim ----------

def test_filter_has_sidechain_ducking_and_youtube_loudness():
    graph, out = build_audio_mix_filter(
        voice_label="[1:a:0]", music_label="[2:a:0]", total_sec=14.0, music_volume=0.18,
        ducking=True, loudnorm=True,
    )
    assert "sidechaincompress=threshold=0.02:ratio=6:attack=150:release=600" in graph
    assert "loudnorm=I=-14:TP=-1.5:LRA=11" in graph
    assert "amix=inputs=2:duration=first" in graph and out == "[aout]"


def test_music_is_trimmed_to_the_full_length_and_faded():
    graph, _ = build_audio_mix_filter(voice_label="[0:a:0]", music_label="[1:a:0]", total_sec=14.0)
    assert "atrim=duration=14.000000" in graph  # outro included, because total_sec includes it
    assert "afade=t=in:st=0:d=2.00" in graph
    assert "afade=t=out:st=11.000000:d=3.00" in graph
    assert "volume=0.1800" in graph


def test_ducking_and_loudness_can_be_switched_off_independently():
    no_duck, _ = build_audio_mix_filter(voice_label="[0:a:0]", music_label="[1:a:0]", total_sec=5, ducking=False)
    assert "sidechaincompress" not in no_duck and "loudnorm" in no_duck
    plain, _ = build_audio_mix_filter(voice_label="[0:a:0]", music_label=None, total_sec=5, loudnorm=False)
    assert "loudnorm" not in plain and plain.endswith("[aout]")
    assert build_audio_mix_filter(voice_label=None, music_label=None, total_sec=5) == ("", None)


# ---------- D. renderer wiring ----------

def _render_capture(tmp_path, monkeypatch, **options):
    image = tmp_path / "001.png"
    image.write_bytes(b"image")
    audio = tmp_path / "001.wav"
    audio.write_bytes(b"audio")
    scenes = [SceneSpec(number=1, prompt="a", start_sec=0, end_sec=2, narration="Текст.", image_path=image)]
    calls = []

    def fake_scene(_ffmpeg, _scheduled, output_file, **_kwargs):
        output_file.write_bytes(b"clip")

    def fake_run(_ffmpeg, args, **_kwargs):
        calls.append(args)
        Path(args[-1]).write_bytes(b"video")

    monkeypatch.setattr("flowbatch.renderer._render_scene_clip", fake_scene)
    monkeypatch.setattr("flowbatch.renderer._run_ffmpeg", fake_run)
    monkeypatch.setattr("flowbatch.renderer._probe_audio_duration", lambda _ffmpeg, _path: 1.5)
    result = render_project(scenes, tmp_path / "out", ffmpeg="ffmpeg-test", fps=30, audio_files=[audio],
                            music_cache_dir=tmp_path / "cache", **options)
    return result, calls[-1]


def test_default_render_mixes_music_with_ducking_and_loudness(tmp_path, monkeypatch, short_synth):
    result, final = _render_capture(tmp_path, monkeypatch, music_dir=tmp_path / "empty")
    graph = final[final.index("-filter_complex") + 1]
    assert "-stream_loop" in final and "-1" in final
    assert "sidechaincompress" in graph and "loudnorm=I=-14:TP=-1.5:LRA=11" in graph
    assert result["background_music"]["source"] == "synth"


def test_music_off_means_no_music_input_but_loudness_stays(tmp_path, monkeypatch):
    result, final = _render_capture(tmp_path, monkeypatch, bg_music_enabled=False)
    graph = final[final.index("-filter_complex") + 1]
    assert "-stream_loop" not in final and "sidechaincompress" not in graph
    assert "loudnorm" in graph and result["background_music"] is None


def test_empty_library_only_folder_renders_without_music_and_warns(tmp_path, monkeypatch):
    result, final = _render_capture(tmp_path, monkeypatch, bg_music_preset="library_only",
                                    music_dir=tmp_path / "empty")
    assert "-stream_loop" not in final
    assert any("Фоновая музыка пропущена" in warning for warning in result["warnings"])


# ---------- E. web state: folder, upload, validation, preview ----------

def test_music_folder_lives_in_the_data_directory(tmp_path):
    state = WebState(tmp_path / "workspace")
    assert state.music_dir == state.workspace / "music"
    assert state.music_status()["tracks"] == []
    assert state.music_dir.is_dir()


def test_music_upload_accepts_audio_only_and_never_overwrites(tmp_path):
    import io
    state = WebState(tmp_path / "workspace")
    first = state.save_upload_stream("music", "Night Walk.mp3", io.BytesIO(b"mp3"), 3)
    second = state.save_upload_stream("music", "Night Walk.mp3", io.BytesIO(b"mp3-2"), 5)
    assert first["saved"] == "Night Walk.mp3" and second["saved"] == "Night Walk_2.mp3"
    assert [t["name"] for t in state.music_status()["tracks"]] == ["Night Walk.mp3", "Night Walk_2.mp3"]
    with pytest.raises(ValueError):
        state.save_upload_stream("music", "notes.txt", io.BytesIO(b"x"), 1)


def test_web_rejects_library_only_without_tracks_before_the_run(tmp_path):
    state = WebState(tmp_path / "workspace")
    with pytest.raises(ValueError, match="нет треков"):
        state.music_options({"bg_music_preset": "library_only"})
    assert state.music_options({"bg_music_preset": "library_only", "bg_music_enabled": False})["bg_music_enabled"] is False


def test_preview_is_a_10_second_wav(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    path = state.music_preview_file("calm_chronicle", "")
    with wave.open(str(path), "rb") as src:
        assert src.getnframes() == music.PREVIEW_SEC * SR



def test_auto_pipeline_hands_the_music_settings_to_the_renderer(tmp_path, monkeypatch):
    from flowbatch import web_server
    import threading

    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "master.txt", b"SCENE 001 | 00:00-00:02 | 2 sec\nPROMPT: A scene.\n")
    state.save_upload("asset", "images/001.png", b"image")
    captured = {}
    monkeypatch.setattr(web_server, "check_ffmpeg", lambda _path: ("ffmpeg-test", "test ffmpeg"))
    monkeypatch.setattr(web_server, "validate_video_encoder", lambda _ffmpeg, _encoder: None)

    def fake_render_project(scenes, output_dir, **options):
        captured["options"] = options
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        (Path(output_dir) / "final_video.mp4").write_bytes(b"video")
        return {"video": Path(output_dir) / "final_video.mp4"}

    monkeypatch.setattr(web_server, "render_project", fake_render_project)
    state.jobs.start = lambda name, function: captured.update({"job_function": function})

    state.pipeline_start_render({
        "ffmpeg": "ffmpeg-test", "bg_music_preset": "mystery_tension", "bg_music_volume": 0.25,
        "audio_ducking_enabled": False, "loudnorm_enabled": True,
    })
    captured["job_function"](lambda _text: None, lambda _phase, _value: None, threading.Event())
    rendered = captured["options"]
    assert rendered["bg_music_preset"] == "mystery_tension"
    assert rendered["bg_music_volume"] == 0.25
    assert rendered["audio_ducking_enabled"] is False and rendered["loudnorm_enabled"] is True
    assert rendered["music_dir"] == state.music_dir
