"""Regression & quality tests for v1.16.7:
1. True float-subpixel zoom (`cv2.warpAffine` INTER_CUBIC | WARP_INVERSE_MAP) with 0 pixel-stepping
   compared against FFmpeg `zoompan`, covering `standard`, `ken_burns_alternating`, `cinematic_tight`,
   `dynamic_alternating`, hook pacing, subtitles, and audio muxing.
2. Dictionary-backed Russian stress (`RUAccent` `use_dictionary=True` with offline fallback) +
   multilingual number/century/Roman-numeral/symbol/abbreviation normalization (`flowbatch/tts_normalizer.py`)
   across RU, UK, DE, NL, EN, FR, ES, PL, etc. + Ukrainian dictionary stress (`ukrainian-word-stress`).
3. Native Ukrainian (`UK` / `UA`) scenario parsing (`Озвучка (UK):` / `Озвучка (UA):` / `ПОВНИЙ УКРАЇНСЬКИЙ ТЕКСТ ОЗВУЧЕННЯ`),
   Edge-TTS (`uk-UA-OstapNeural`, `uk-UA-PolinaNeural`) integration without machine translation,
   and honest Chatterbox `uk` unsupported boundary.
"""
from __future__ import annotations

import json
import subprocess
import sys
import types
import wave
from pathlib import Path

import pytest

import flowbatch
from flowbatch import chatterbox_engine, chatterbox_profiles, chatterbox_worker, edge_tts_engine, renderer, web_server
from flowbatch.ffmpeg import find_ffmpeg
from flowbatch.models import FRAMING_PRESETS, SceneSpec
from flowbatch.prompt_parser import has_native_narration, native_narration_languages, parse_master_prompt
from flowbatch.renderer import build_timeline_plan, render_ken_burns_project, zoom_motion_frame
from flowbatch.tts_normalizer import (
    apply_ukrainian_dictionary_stress,
    normalize_text_for_tts,
    roman_to_int,
)
from flowbatch.web_server import WebState


# ---------------------------------------------------------------------------
# 1. Subpixel zoom math & real video centroid jitter verification
# ---------------------------------------------------------------------------

def test_zoom_motion_frame_is_smooth_monotone_and_supports_all_presets():
    for preset in FRAMING_PRESETS:
        vals = [zoom_motion_frame(preset, 0, 120, 0.07, idx, scene_number=1) for idx in range(120)]
        assert len(vals) == 120
        for z, fx, fy in vals:
            assert 1.0 <= z <= 1.25
            assert 0.0 <= fx <= 1.0
            assert 0.0 <= fy <= 1.0

    # Ken Burns odd scene pushes in 1.00 -> 1.07; even scene pulls out 1.07 -> 1.00
    odd_z = [zoom_motion_frame("ken_burns_alternating", 0, 60, 0.07, i, scene_number=1)[0] for i in range(60)]
    even_z = [zoom_motion_frame("ken_burns_alternating", 1, 60, 0.07, i, scene_number=2)[0] for i in range(60)]
    assert odd_z[0] == pytest.approx(1.0) and odd_z[-1] == pytest.approx(1.07)
    assert all(b >= a - 1e-12 for a, b in zip(odd_z, odd_z[1:]))
    assert even_z[0] == pytest.approx(1.07) and even_z[-1] == pytest.approx(1.0)
    assert all(b <= a + 1e-12 for a, b in zip(even_z, even_z[1:]))


def test_subpixel_zoom_eliminates_zoompan_centroid_jitter_on_real_render(tmp_path):
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        pytest.skip("FFmpeg not installed in environment")
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    from PIL import Image

    # Build a crisp centered bright disk on dark background so any integer-pixel shift jumps its centroid.
    width, height, fps, frames = 640, 360, 30, 90
    yy, xx = np.mgrid[0:height, 0:width]
    cx, cy = (width - 1) / 2.0, (height - 1) / 2.0
    dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    disk = np.clip((55.0 - dist) * 3.0, 0, 255).astype(np.uint8)
    rgb = np.stack([disk, disk, disk], axis=-1)
    img_path = tmp_path / "001.png"
    Image.fromarray(rgb).save(img_path)

    scene = SceneSpec(number=1, prompt="disk", start_sec=0, end_sec=3, narration="", image_path=img_path)
    scheduled = build_timeline_plan([scene], fps=fps).scheduled[0]

    subpixel_mp4 = tmp_path / "subpixel.mp4"
    renderer._render_scene_clip(
        ffmpeg,
        scheduled,
        subpixel_mp4,
        width=width,
        height=height,
        fps=fps,
        zoom=0.07,
        zoom_in=True,
        encoder="libx264",
        threads=2,
        transition_sec=0.0,
        is_first=True,
        is_last=True,
        subtitle_file=None,
        cwd=tmp_path,
        log=None,
        cancel_event=None,
        progress=None,
        framing_preset="ken_burns_alternating",
    )
    assert subpixel_mp4.is_file() and subpixel_mp4.stat().st_size > 0

    # Also render the legacy FFmpeg `zoompan` filter on the exact same scene (by forcing `_subpixel_engine_available` false) to compare directly!
    zoompan_mp4 = tmp_path / "zoompan.mp4"
    orig_avail = renderer._subpixel_engine_available
    try:
        renderer._subpixel_engine_available = lambda: False
        renderer._render_scene_clip(
            ffmpeg,
            scheduled,
            zoompan_mp4,
            width=width,
            height=height,
            fps=fps,
            zoom=0.07,
            zoom_in=True,
            encoder="libx264",
            threads=2,
            transition_sec=0.0,
            is_first=True,
            is_last=True,
            subtitle_file=None,
            cwd=tmp_path,
            log=None,
            cancel_event=None,
            progress=None,
            framing_preset="ken_burns_alternating",
        )
    finally:
        renderer._subpixel_engine_available = orig_avail

    def _measure_jitter(mp4_path: Path) -> tuple[int, float, float]:
        cap = cv2.VideoCapture(str(mp4_path))
        pts = []
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            gray = frame[:, :, 1].astype(np.float64)
            total = gray.sum()
            pts.append(((gray * xx).sum() / total, (gray * yy).sum() / total))
        cap.release()
        arr = np.array(pts)
        diffs = np.diff(arr, axis=0)
        step_rms = float(np.sqrt(np.mean(diffs ** 2)))
        max_dev = float(np.max(np.abs(arr - np.mean(arr, axis=0))))
        return len(pts), step_rms, max_dev

    n_sub, rms_sub, dev_sub = _measure_jitter(subpixel_mp4)
    n_zp, rms_zp, dev_zp = _measure_jitter(zoompan_mp4)
    assert n_sub == frames and n_zp == frames
    # Subpixel warpAffine eliminates zoompan's pixel-stepping by >2.5x and stays ~1/10th of a pixel
    assert rms_sub < 0.04 and rms_sub < rms_zp * 0.45
    assert dev_sub < 0.12 and dev_sub < dev_zp * 0.55


def test_end_to_end_ken_burns_subpixel_render_records_zoom_engine_in_manifest(tmp_path):
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        pytest.skip("FFmpeg not installed in environment")
    pytest.importorskip("cv2")
    from PIL import Image

    img1, img2 = tmp_path / "001.png", tmp_path / "002.png"
    Image.new("RGB", (640, 360), (35, 65, 95)).save(img1)
    Image.new("RGB", (640, 360), (95, 55, 35)).save(img2)
    wav1 = tmp_path / "001.wav"
    with wave.open(str(wav1), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"\x00\x00" * (24000 * 2))

    scenes = [
        SceneSpec(number=1, prompt="s1", start_sec=0, end_sec=2, narration="Первая сцена.", image_path=img1),
        SceneSpec(number=2, prompt="s2", start_sec=2, end_sec=4, narration="Вторая сцена.", image_path=img2),
    ]
    res = render_ken_burns_project(
        scenes,
        tmp_path / "out",
        ffmpeg=ffmpeg,
        width=320,
        height=180,
        fps=24,
        audio_files=[wav1],
        bg_music_enabled=False,
        loudnorm_enabled=False,
    )
    assert Path(res["video"]).is_file()
    manifest = json.loads(Path(res["manifest"]).read_text(encoding="utf-8"))
    assert manifest["zoom_engine"] == "subpixel_warp_affine"


# ---------------------------------------------------------------------------
# 2. Dictionary Russian stress (`use_dictionary=True`) & multilingual TTS normalizer
# ---------------------------------------------------------------------------

def test_chatterbox_worker_loads_ruaccent_with_full_dictionary_and_normalizes_numbers(monkeypatch, tmp_path):
    load_calls: list[dict] = []

    class FakeRUAccent:
        def load(self, **kwargs):
            load_calls.append(dict(kwargs))

        def process_all(self, text: str) -> str:
            # Simulate dictionary stress placement on expanded Russian words
            return text.replace("тысяча", "т+ысяча").replace("года", "г+ода").replace("веке", "в+еке")

    fake_mod = types.ModuleType("ruaccent")
    fake_mod.RUAccent = FakeRUAccent
    monkeypatch.setitem(sys.modules, "ruaccent", fake_mod)
    monkeypatch.setattr(chatterbox_worker, "FAKE", False)

    eng = chatterbox_worker.Engine()
    eng.prepare_stress()
    assert len(load_calls) == 1
    assert load_calls[0]["use_dictionary"] is True
    assert load_calls[0]["omograph_model_size"] == "turbo3.1"
    assert load_calls[0]["tiny_mode"] is False

    # Verify number/century expansion + stress_to_accent pipeline
    normalized = normalize_text_for_tts("В XIX в. и в 1812 г. выросло на 25%.", language="ru")
    assert "девятнадцатом веке" in normalized
    assert "одна тысяча восемьсот двенадцать" in normalized
    assert "двадцать пять процентов" in normalized
    stressed = chatterbox_profiles.stress_to_accent(eng._stress(normalized))
    assert "ты\u0301сяча" in stressed
    assert "ве\u0301ке" in stressed
    assert "num2words" in chatterbox_engine.STRESS_PACKAGES


def test_chatterbox_worker_falls_back_cleanly_if_full_dictionary_offline(monkeypatch):
    calls: list[bool] = []

    class OfflineRUAccent:
        def load(self, **kwargs):
            use_dict = kwargs.get("use_dictionary", False)
            calls.append(use_dict)
            if use_dict:
                raise OSError("accents.json.gz not in offline cache")

    fake_mod = types.ModuleType("ruaccent")
    fake_mod.RUAccent = OfflineRUAccent
    monkeypatch.setitem(sys.modules, "ruaccent", fake_mod)
    monkeypatch.setattr(chatterbox_worker, "FAKE", False)

    eng = chatterbox_worker.Engine()
    eng.prepare_stress()
    assert calls == [True, False]


@pytest.mark.parametrize(
    ("lang", "raw", "expected_substrings"),
    [
        ("ru", "В XIX веке население выросло на 15% до 10 000 человек.", ["девятнадцатом веке", "пятнадцать процентов", "десять тысяч"]),
        ("uk", "У XVII ст. у 1648 р. військо налічувало 40 тис. козаків.", ["сімнадцятому столітті", "тисяча шістсот сорок вісім", "сорок тисяч"]),
        ("de", "Im Jahr 1871 stieg der Anteil z. B. um 12%.", ["eintausendachthunderteinundsiebzig", "zum Beispiel", "zwölf Prozent"]),
        ("nl", "In 1602 groeide de vloot bijv. met 30%.", ["duizendzeshonderdtwee", "bijvoorbeeld", "dertig procent"]),
        ("en", "In the 21st century, King Louis XIV ruled in 1685.", ["twenty-first", "Louis the fourteenth", "sixteen eighty-five"]),
        ("fr", "Au XIX siècle, p. ex. 25% des navires.", ["dix-neuvième", "par exemple", "vingt-cinq pour cent"]),
        ("es", "En el siglo XVI, p. ej. 50% del oro.", [" cincuenta por ciento", "por ejemplo"]),
        ("pl", "W 1410 roku ponad 30% rycerzy.", ["tysiąc czterysta dziesięć", "trzydzieści procent"]),
    ],
)
def test_multilingual_tts_normalizer_expands_numbers_centuries_and_abbreviations(lang, raw, expected_substrings):
    assert roman_to_int("XIX") == 19
    assert roman_to_int("XVII") == 17
    result = normalize_text_for_tts(raw, language=lang)
    for sub in expected_substrings:
        assert sub.strip().casefold() in result.casefold(), f"{sub!r} missing in {result!r}"


def test_ukrainian_dictionary_stress_places_acute_accents_on_dictionary_words():
    pytest.importorskip("ukrainian_word_stress")
    stressed = apply_ukrainian_dictionary_stress("У столітті Київ став центром культури та ремесел.")
    assert "\u0301" in stressed
    assert "столі\u0301тті" in stressed
    assert "Ки\u0301їв" in stressed


# ---------------------------------------------------------------------------
# 3. Ukrainian (`uk` / `ua`) native parsing, Edge-TTS voices, and honest Chatterbox note
# ---------------------------------------------------------------------------

UKRAINIAN_MASTER = """
СЦЕНА 001 | 00:00–00:05 | 5 сек
IMAGE PROMPT: Golden domes of Kyiv above misty Dnipro river at sunrise, cinematic painting, 16:9.
Озвучка (UK): (*пошепки*) У XVII ст. Київ зустрічав світанок над Дніпром. (пауза) Населення зросло на 20%.

СЦЕНА 002 | 00:05–00:10 | 5 сек
IMAGE PROMPT: Cossack wooden boats sailing downstream at dusk, 16:9.
Озвучка (UA): У 1648 р. почалася нова доба історії.
""".strip()


UKRAINIAN_FULL_BLOCK_MASTER = """
СЦЕНА 001 | 00:00–00:04 | 4 сек
IMAGE PROMPT: Ancient stone fortress in Kamianets-Podilskyi, dramatic clouds, 16:9.
Озвучка (EN): The fortress stood above the canyon.

СЦЕНА 002 | 00:04–00:08 | 4 сек
IMAGE PROMPT: Cobblestone square in Lviv at lantern light, 16:9.
Озвучка (EN): Lanterns lit the evening market.

5. ПОВНИЙ УКРАЇНСЬКИЙ ТЕКСТ ОЗВУЧЕННЯ
[Сцена 1] Фортеця височіла над каньйоном століттями.
[Сцена 2] Ліхтарі освітлювали вечірню площу старого міста.
""".strip()


def test_parser_recognizes_native_ukrainian_tags_and_summary_block():
    scenes = parse_master_prompt(UKRAINIAN_MASTER)
    assert len(scenes) == 2
    assert has_native_narration(scenes, "uk") is True
    assert "uk" in native_narration_languages(scenes)
    assert "Київ зустрічав світанок" in scenes[0].native_narration("uk")
    assert "1648" in scenes[1].native_narration("uk")
    assert "Озвучка" not in web_server._image_prompt(scenes[0].prompt)

    scenes_full = parse_master_prompt(UKRAINIAN_FULL_BLOCK_MASTER)
    assert len(scenes_full) == 2
    assert scenes_full[0].native_narration("uk") == "Фортеця височіла над каньйоном століттями."
    assert scenes_full[1].native_narration("uk") == "Ліхтарі освітлювали вечірню площу старого міста."


def test_ukrainian_edge_tts_and_ai_studio_work_without_machine_translation(tmp_path, monkeypatch):
    voices = edge_tts_engine.voices_for_language("uk")
    voice_ids = [v["id"] for v in voices]
    assert "uk-UA-OstapNeural" in voice_ids
    assert "uk-UA-PolinaNeural" in voice_ids

    # Honest Chatterbox constraint: `uk` is NOT in Chatterbox's 23 native languages, and note points to Edge-TTS / AI Studio
    assert "uk" not in chatterbox_profiles.CHATTERBOX_LANGUAGES
    assert "Edge-TTS" in chatterbox_profiles.NOT_SUPPORTED_NOTE["uk"]

    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "uk_script.txt", UKRAINIAN_MASTER.encode("utf-8"))
    monkeypatch.setattr(web_server, "is_language_installed", lambda _code: False)
    monkeypatch.setattr(
        web_server,
        "translate_english",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Argos must not run for native UK script!")),
    )

    # Edge-TTS track builds native UK items and normalizes numbers/remarks before calling edge_tts
    ffmpeg_bin = find_ffmpeg() or str(tmp_path / "fake-ffmpeg")
    if not Path(ffmpeg_bin).is_file():
        Path(ffmpeg_bin).write_bytes(b"x")
    monkeypatch.setattr(web_server, "find_ffmpeg", lambda _cfg=None: ffmpeg_bin)
    monkeypatch.setattr(edge_tts_engine, "is_available", lambda: True)

    sent_texts: list[str] = []

    async def fake_synth(text: str, voice_id: str, mp3_path: Path, *, rate: str = "+0%") -> None:
        sent_texts.append(f"{voice_id}:{text}")
        mp3_path.write_bytes(b"fake-mp3")

    monkeypatch.setattr(edge_tts_engine, "_synthesize_mp3_async", fake_synth)
    monkeypatch.setattr(edge_tts_engine, "_convert_mp3_to_wav", lambda _ff, _mp3, wav: wav.write_bytes(b"RIFF"))

    build_items, load = state._edge_voice_track("uk", "uk-UA-OstapNeural")
    items, _note = build_items()
    assert len(items) == 2
    synth = load("uk-UA-OstapNeural")
    for _num, txt, target in items:
        synth.synthesize(txt, target)

    assert len(sent_texts) == 2
    # Stage remarks (*пошепки*) and (пауза) stripped, XVII ст. and 20% expanded into Ukrainian words!
    assert "пошепки" not in sent_texts[0] and "пауза" not in sent_texts[0]
    assert "сімнадцятому столітті" in sent_texts[0]
    assert "двадцять відсотків" in sent_texts[0]
    assert "тисяча шістсот сорок вісім" in sent_texts[1]

    assert flowbatch.__version__ == "1.16.7"
