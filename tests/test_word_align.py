import os
from pathlib import Path

import pytest

from flowbatch import word_align
from flowbatch.models import SceneSpec, ScheduledScene
from flowbatch.subtitles import karaoke_groups, make_ass, make_srt

TEXT = "Когда первые лучи коснулись гор, маленькая деревня уже просыпалась."


def _scheduled(text=TEXT, duration=6.0, number=1):
    scene = SceneSpec(number=number, prompt="", narration=text)
    return ScheduledScene(scene=scene, start_frame=0, end_frame=180, frames=180, start_sec=0, end_sec=duration)


def _word_starts(groups):
    return {item.raw: item.start for group in groups for item in group.words}


def test_word_spans_set_caption_timing_when_counts_match():
    words = TEXT.split(" ")
    spans = [(0.1 + index * 0.4, 0.1 + index * 0.4 + 0.3) for index in range(len(words))]
    groups = karaoke_groups(TEXT, 6.0, None, spans)
    starts = _word_starts(groups)
    for word, (start, _) in zip(words, spans):
        assert abs(starts[word] - start) < 1e-9
    assert groups[-1].end == 6.0


def test_word_spans_with_wrong_count_fall_back_to_proportional_timing():
    with_bad_spans = karaoke_groups(TEXT, 6.0, None, [(0.0, 1.0)])
    without = karaoke_groups(TEXT, 6.0)
    assert [(g.start, g.end, g.text) for g in with_bad_spans] == [(g.start, g.end, g.text) for g in without]


def test_word_spans_are_clamped_to_the_scene_duration():
    words = TEXT.split(" ")
    spans = [(index * 1.0, index * 1.0 + 1.0) for index in range(len(words))]
    groups = karaoke_groups(TEXT, 3.0, None, spans)
    assert all(item.end <= 3.0 for group in groups for item in group.words)


def test_srt_and_ass_use_word_spans_from_alignment():
    scheduled = _scheduled()
    words = TEXT.split(" ")
    spans = [(0.5 + index * 0.35, 0.5 + index * 0.35 + 0.3) for index in range(len(words))]
    srt = make_srt([scheduled], None, {1: spans})
    assert "00:00:00,500 -->" in srt
    ass = make_ass([scheduled], word_spans_by_scene={1: spans})
    assert "Dialogue: 0,0:00:00.50," in ass


def test_finalize_spans_keeps_timeline_monotonic_and_fills_gaps():
    result = word_align.finalize_spans([(0.2, 0.5), None, (0.1, 0.9), (1.0, 9.0)], limit=2.0)
    assert result[0] == (0.2, 0.5)
    assert result[1] == (0.5, 0.55)  # a token with no span takes 50 ms after the previous word, never zero
    assert result[2] == (0.55, 0.9)  # start pushed forward to keep order
    assert result[3] == (1.0, 2.0)  # end clamped to the scene length


def test_status_without_model_reports_available(tmp_path: Path):
    info = word_align.status(tmp_path)
    assert info["installed"] is False
    assert info["model_ready"] is False
    assert "CC-BY-NC" in info["license"]
    assert "1,2 ГБ" in info["size"]


def test_small_or_broken_model_file_is_not_treated_as_installed(tmp_path: Path):
    target = word_align.model_file(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x" * 1024)
    assert word_align.status(tmp_path)["model_ready"] is False


def test_romanize_keeps_latin_and_transliterates_cyrillic():
    pytest.importorskip("uroman")
    romanizer = word_align._romanizer()
    assert word_align.romanize_word("Hello,", romanizer) == "hello"
    assert word_align.romanize_word("Привіт", romanizer).startswith("priv")
    assert word_align.romanize_word("2026", romanizer) == ""


@pytest.mark.skipif(
    not os.environ.get("FLOWBATCH_ALIGN_TEST_MODEL_DIR") or not os.environ.get("FLOWBATCH_TEST_FFMPEG"),
    reason="Needs the downloaded MMS model and an FFmpeg binary; run manually.",
)
def test_real_model_aligns_english_test_clip():  # pragma: no cover - manual check
    from torchaudio.utils import _download_asset

    clip = _download_asset("tutorial-assets/Lab41-SRI-VOiCES-src-sp0307-ch127535-sg0042.wav")
    text = "I had that curiosity beside me at this moment."
    spans = word_align.align_scene(
        os.environ["FLOWBATCH_TEST_FFMPEG"], os.environ["FLOWBATCH_ALIGN_TEST_MODEL_DIR"], clip, text, 3.4
    )
    assert len(spans) == len(text.split())
    assert abs(spans[3][0] - 1.086) < 0.2  # "curiosity" starts near 1.09 s in the reference alignment
    starts = [start for start, _ in spans]
    assert starts == sorted(starts)


def _dialogue_intervals(ass_text):
    intervals = []
    for line in ass_text.splitlines():
        if line.startswith("Dialogue:"):
            fields = line.split(",", 9)
            intervals.append((fields[1], fields[2]))
    return intervals


def test_karaoke_captions_do_not_blink_between_aligned_words():
    # Aligned word ends leave silence before the next word. Without holding each word until the next
    # one starts, the caption disappears for a frame between every word (the blinking the user saw).
    scheduled = _scheduled(text="Alpha beta gamma delta.", duration=3.0)
    spans = [(0.20, 0.50), (0.80, 1.10), (1.30, 1.60), (1.90, 2.40)]
    ass = make_ass([scheduled], word_spans_by_scene={1: spans})
    events = _dialogue_intervals(ass)
    assert events, "karaoke events were not written"
    for (_, end), (next_start, _) in zip(events, events[1:]):
        assert end == next_start, f"caption blinks: {end} -> {next_start}"


def test_short_pause_between_caption_groups_is_bridged_but_long_pause_stays_empty():
    # 0.3 s between phrases used to show an empty frame; a long pause (1.2 s) is still a real gap.
    scheduled = _scheduled(text="Alpha beta gamma delta epsilon zeta.", duration=5.0)
    short_gap = [(0.2, 0.5), (0.6, 0.9), (1.0, 1.3), (1.6, 1.9), (2.0, 2.3), (2.4, 2.7)]
    events = _dialogue_intervals(make_ass([scheduled], word_spans_by_scene={1: short_gap}))
    assert all(end == next_start for (_, end), (next_start, _) in zip(events, events[1:]))
    long_gap = [(0.2, 0.5), (0.6, 0.9), (1.0, 1.3), (2.5, 2.8), (2.9, 3.2), (3.3, 3.6)]
    events = _dialogue_intervals(make_ass([scheduled], word_spans_by_scene={1: long_gap}))
    assert any(end != next_start for (_, end), (next_start, _) in zip(events, events[1:]))


# ---- 1.15.49: numbers, symbols, the 10 ms grid, minimum word length, silence ----------------------

def test_numbers_and_symbols_are_spoken_for_the_aligner_but_text_is_kept():
    assert word_align.speakable("1453", "en") == "one thousand four hundred fifty three"
    assert word_align.speakable("IV", "en") == "four"
    assert word_align.speakable("$500", "en") == "five hundred dollars"
    assert word_align.speakable("100%", "en") == "one hundred percent"
    assert word_align.speakable("3.5", "en") == "three point five"
    assert word_align.speakable("2026", "ru") == "две тысячи двадцать шесть"
    assert word_align.speakable("Hello,", "en") == "Hello,"          # plain words pass unchanged
    assert word_align.speakable("—", "en") == "—"


def test_number_tokens_are_no_longer_empty_after_romanizing():
    spoken = word_align.speakable("1453", "en")
    assert word_align.romanize_word(spoken, None) == "onethousandfourhundredfiftythree"


def test_symbol_token_gets_a_short_real_span_not_zero_length():
    result = word_align.finalize_spans([(0.0, 0.4), None, (0.6, 1.0)], limit=2.0)
    dash_start, dash_end = result[1]
    assert 0.04 <= dash_end - dash_start <= 0.06
    assert result[2][0] >= dash_end                       # next word after the dash, no overlap


def test_spans_are_on_the_10_ms_grid_monotonic_and_at_least_30_ms():
    result = word_align.finalize_spans([(0.123, 0.131), (0.131, 0.140), (0.142, 0.1421)], limit=5.0)
    for start, end in result:
        assert round(start * 100, 6) == round(start * 100)   # 10 ms grid
        assert round(end * 100, 6) == round(end * 100)
        assert end - start >= 0.03 - 1e-9
    for (_, previous_end), (next_start, _) in zip(result, result[1:]):
        assert next_start >= previous_end - 1e-9


def test_last_word_never_runs_past_the_scene_length():
    result = word_align.finalize_spans([(0.5, 0.9), (1.8, 4.0)], limit=2.0)
    assert result[-1][1] <= 2.0
    assert all(end <= 2.0 for _, end in result)


def test_digital_silence_is_refused_before_the_model_is_loaded(tmp_path):
    import numpy as np

    silent = np.zeros(16_000, dtype=np.float32)
    with pytest.raises(word_align.WordAlignError):
        word_align.align_words(tmp_path / "no-model", silent, ["hello"], 1.0)


def test_register_torch_dlls_is_a_no_op_off_windows():
    if os.name != "nt":
        assert word_align.register_torch_dlls() == []
