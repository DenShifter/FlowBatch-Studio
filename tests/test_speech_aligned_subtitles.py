import pytest

from flowbatch.ffmpeg import find_ffmpeg
from flowbatch.models import SceneSpec, ScheduledScene
from flowbatch.renderer import _detect_speech_intervals
from flowbatch.subtitles import karaoke_groups, make_srt, speech_chunks

TEXT = "Когда первые лучи коснулись гор, маленькая деревня уже просыпалась. Старый пастух вывел стадо на луг у реки."


def _first_word_start(groups, word):
    for group in groups:
        for item in group.words:
            if item.text == word:
                return item.start
    raise AssertionError(word)


def test_captions_follow_real_pause_between_sentences():
    # Speech: 0–3.2 s, pause 3.2–4.7 s, second sentence 4.7–9.6 s.
    groups = karaoke_groups(TEXT, 10.0, [(0.0, 3.2), (4.7, 9.6)])
    assert abs(_first_word_start(groups, "Старый") - 4.7) < 0.01
    # The first sentence caption must not stay on screen through the whole pause.
    first_sentence_end = max(group.end for group in groups if group.words[-1].text == "просыпалась")
    assert first_sentence_end <= 3.2 + 0.3
    assert groups[-1].end == 10.0


def test_old_proportional_timing_is_used_without_speech_data():
    with_none = karaoke_groups(TEXT, 10.0)
    with_empty = karaoke_groups(TEXT, 10.0, [])
    assert [(g.start, g.end, g.text) for g in with_none] == [(g.start, g.end, g.text) for g in with_empty]
    assert with_none[0].start == 0 and with_none[-1].end == 10.0


def test_short_commas_do_not_split_speech_chunks():
    assert speech_chunks([(0.0, 1.0), (1.15, 2.0)], 3.0) == [(0.0, 2.0)]
    assert speech_chunks([(0.0, 1.0), (1.5, 2.0)], 3.0) == [(0.0, 1.0), (1.5, 2.0)]


def test_mismatched_pause_count_spreads_words_over_speech_time_only():
    groups = karaoke_groups("Раз два три четыре пять шесть.", 10.0, [(0.0, 2.0), (8.0, 9.0)])
    assert groups[0].start == 0.0
    assert groups[-1].end == 10.0
    starts = [word.start for group in groups for word in group.words]
    assert starts == sorted(starts)
    # Words sit inside speech intervals, not in the silence between them.
    for word in (w for group in groups for w in group.words):
        assert word.start <= 2.0 or word.start >= 8.0


def test_srt_and_ass_accept_speech_per_scene():
    scene = SceneSpec(number=1, prompt="", narration=TEXT)
    scheduled = ScheduledScene(scene=scene, start_frame=0, end_frame=600, frames=600, start_sec=0, end_sec=10)
    srt = make_srt([scheduled], {1: [(0.0, 3.2), (4.7, 9.6)]})
    assert "00:00:04,700" in srt
    from flowbatch.subtitles import make_ass

    ass = make_ass([scheduled], speech_by_scene={1: [(0.0, 3.2), (4.7, 9.6)]})
    assert "Dialogue: 0,0:00:04.70," in ass


def _ffmpeg_for_tests():
    found = find_ffmpeg()
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


@pytest.mark.skipif(_ffmpeg_for_tests() is None, reason="ffmpeg not installed")
def test_silencedetect_finds_speech_intervals(tmp_path):
    import subprocess

    ffmpeg = _ffmpeg_for_tests()
    wav = tmp_path / "scene.wav"
    subprocess.run(
        [
            str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=220:duration=3.2",
            "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=1.5",
            "-f", "lavfi", "-i", "sine=frequency=330:duration=4.9",
            "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.8",
            "-filter_complex", "[0][1][2][3]concat=n=4:v=0:a=1", "-ac", "1", str(wav),
        ],
        check=True,
    )
    speech = _detect_speech_intervals(ffmpeg, wav, 10.0)
    assert speech is not None and len(speech) == 2
    assert abs(speech[0][0]) < 0.05 and abs(speech[0][1] - 3.2) < 0.05
    assert abs(speech[1][0] - 4.7) < 0.05 and abs(speech[1][1] - 9.6) < 0.05
