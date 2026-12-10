"""Regression tests for v1.16.5:
1. Native Russian voiceover (`Озвучка (RU):` + `5. ПОЛНЫЙ РУССКИЙ ТЕКСТ ОЗВУЧКИ`),
   auto-detection / «Использовать готовый текст без перевода» bypass of Argos machine translation,
   backward compatibility with `Озвучка (EN):`-only scenarios, and TTS sanitization of
   parenthetical/bracketed remarks (`(*...*)`, Latin glosses, stage cues).
2. Dynamic camera motion (Ken Burns alternating 1.00->1.07 on odd scenes & 1.07->1.00 on even scenes)
   + 0.25s soft crossfade (`xfade`) between scenes.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from flowbatch import local_tts, prompt_parser, renderer, voice, web_server
from flowbatch.models import FRAMING_PRESETS, SceneSpec
from flowbatch.web_server import WebState


# ---------------------------------------------------------------------------
# Part 1A: Parser (`Озвучка (RU):` + `5. ПОЛНЫЙ РУССКИЙ ТЕКСТ ОЗВУЧКИ`)
# ---------------------------------------------------------------------------

BILINGUAL_SCENARIO = """
1. Общие параметры визуального стиля
Кинематографический исторический документальный фильм, 16:9.

4. Посценовый план

Сцена 001 — 00:00–00:04 (4 сек.)
Озвучка (EN): Rome rose from seven hills (*Septimontium*) to rule the Mediterranean.
Озвучка (RU): Рим вырос на семи холмах (*Septimontium*) и подчинил себе Средиземноморье.
IMAGE PROMPT — ENGLISH:
Ancient Rome overlooking seven hills at golden dawn, cinematic wide shot.

Сцена 002 — 00:04–00:08 (4 сек.)
Озвучка (EN): Yet beneath marble temples (pause) lay fierce senate rivalries.
Озвучка (RU): Но за мраморными храмами (шёпотом) скрывалось ожесточённое соперничество сената.
IMAGE PROMPT — ENGLISH:
Roman Senate chamber with dramatic shafts of light and toga-clad senators.
""".strip()


SUMMARY_BLOCK_SCENARIO = """
Сцена 001 — 00:00–00:03 (3 сек.)
Озвучка (EN): The legion marched north.
IMAGE PROMPT — ENGLISH:
Roman legion marching through misty forest, 35mm film grain.

Сцена 002 — 00:03–00:06 (3 сек.)
Озвучка (EN): Winter arrived before the fortress fell.
IMAGE PROMPT — ENGLISH:
Snow falling on wooden frontier fortress at dusk.

Сцена 003 — 00:06–00:10 (4 сек.)
Озвучка (EN): By spring, a new border stood firm.
IMAGE PROMPT — ENGLISH:
Stone watchtower overlooking river valley in early spring.

5. ПОЛНЫЙ РУССКИЙ ТЕКСТ ОЗВУЧКИ
[Сцена 1] Легион двинулся на север (*Legio IX Hispana*) сквозь густой туман.
[Сцена 2] Зима пришла раньше, чем пала деревянная крепость [пауза].
[Сцена 3] К весне новая граница стояла непоколебимо.
""".strip()


UNNUMBERED_SUMMARY_SCENARIO = """
Сцена 001 — 00:00–00:04 (4 сек.)
IMAGE PROMPT — ENGLISH:
 sunlit atrium with mosaic floor, wide cinematic shot.

Сцена 002 — 00:04–00:08 (4 сек.)
IMAGE PROMPT — ENGLISH:
 ancient harbor filled with wooden triremes at sunset.

5. ПОЛНЫЙ РУССКИЙ ТЕКСТ ОЗВУЧКИ
Утренний свет заливал мозаичный атриум старого дома.

К закату гавань наполнилась деревянными триремами (*triremis*).
""".strip()


def test_parser_recognizes_per_scene_russian_tag_and_preserves_english():
    scenes = prompt_parser.parse_master_prompt(BILINGUAL_SCENARIO)
    assert len(scenes) == 2
    assert scenes[0].narration.startswith("Rome rose from seven hills")
    assert scenes[0].narration_ru == "Рим вырос на семи холмах (*Septimontium*) и подчинил себе Средиземноморье."
    assert scenes[1].narration_ru == "Но за мраморными храмами (шёпотом) скрывалось ожесточённое соперничество сената."
    assert "IMAGE PROMPT" not in scenes[0].narration_ru
    assert "Озвучка (RU)" not in web_server._image_prompt(scenes[0].prompt)
    assert prompt_parser.has_native_russian_narration(scenes) is True


def test_parser_extracts_numbered_full_russian_narration_block_without_creating_fake_scenes():
    scenes = prompt_parser.parse_master_prompt(SUMMARY_BLOCK_SCENARIO)
    assert [s.number for s in scenes] == [1, 2, 3]
    assert scenes[0].narration == "The legion marched north."
    assert scenes[0].narration_ru == "Легион двинулся на север (*Legio IX Hispana*) сквозь густой туман."
    assert scenes[1].narration_ru == "Зима пришла раньше, чем пала деревянная крепость [пауза]."
    assert scenes[2].narration_ru == "К весне новая граница стояла непоколебимо."
    assert "ПОЛНЫЙ РУССКИЙ ТЕКСТ ОЗВУЧКИ" not in scenes[2].prompt


def test_parser_maps_unnumbered_full_russian_paragraphs_and_populates_ru_only_narration():
    scenes = prompt_parser.parse_master_prompt(UNNUMBERED_SUMMARY_SCENARIO)
    assert [s.number for s in scenes] == [1, 2]
    assert scenes[0].narration_ru == "Утренний свет заливал мозаичный атриум старого дома."
    assert scenes[1].narration_ru == "К закату гавань наполнилась деревянными триремами (*triremis*)."
    # When English narration is absent, `scene.narration` falls back to RU so active-voice checks work seamlessly.
    assert scenes[0].narration == scenes[0].narration_ru
    assert scenes[1].narration == scenes[1].narration_ru


# ---------------------------------------------------------------------------
# Part 1B: TTS text cleaning (parenthetical Latin glosses & stage remarks)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "Римский мир (*Pax Romana*) продержался два столетия.",
            "Римский мир продержался два столетия.",
        ),
        (
            "Император произнёс клятву (лат. Sacramentum militare) перед легионами.",
            "Император произнёс клятву перед легионами.",
        ),
        (
            "Тишина опустилась на зал (шёпотом, с тревогой), и свечи погасли [пауза 1 сек].",
            "Тишина опустилась на зал, и свечи погасли.",
        ),
        (
            "Сенат проголосовал за закон (Lex Julia) без промедления.",
            "Сенат проголосовал за закон без промедления.",
        ),
        (
            "Храм был построен за пять лет (для турецкого султана это стало вызовом).",
            "Храм был построен за пять лет (для турецкого султана это стало вызовом).",
        ),
        (
            "The Senate invoked (*Senatus Consultum Ultimum*) [dramatic pause] at dawn.",
            "The Senate invoked at dawn.",
        ),
    ],
)
def test_clean_narration_for_tts_strips_latin_glosses_and_stage_remarks(raw: str, expected: str):
    assert voice.clean_narration_for_tts(raw) == expected


def test_local_tts_and_ai_studio_prompt_receive_sanitized_narration(tmp_path):
    scenes = [
        SceneSpec(
            number=1,
            prompt="visual",
            narration="Рим вырос (*Septimontium*) [пауза] быстро.",
            narration_ru="Рим вырос (*Septimontium*) [пауза] быстро.",
        )
    ]
    items = local_tts.scene_items(scenes, set(), tmp_path / "ru", lambda s: s.narration_ru)
    assert len(items) == 1
    assert items[0][1] == "Рим вырос быстро."

    prompt = voice.build_tts_prompt("Рим вырос (*Septimontium*) (шёпотом) быстро.", "Calm documentary narrator")
    assert "Septimontium" not in prompt
    assert "шёпотом" not in prompt
    assert "Рим вырос быстро." in prompt


# ---------------------------------------------------------------------------
# Part 1C: Skipping machine translation & backward compatibility
# ---------------------------------------------------------------------------

def test_native_russian_skips_argos_translation_even_when_ru_package_is_not_installed(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "bilingual.txt", BILINGUAL_SCENARIO.encode("utf-8"))

    # Simulate RU Argos translation package NOT installed and forbid calling translate_english.
    monkeypatch.setattr(web_server, "is_language_installed", lambda code: False)

    def forbid_translation(*_args, **_kwargs):
        raise AssertionError("Argos translate_english must NOT be called when native Озвучка (RU) is present!")

    monkeypatch.setattr(web_server, "translate_english", forbid_translation)

    catalog = {row["code"]: row for row in state.voice_language_catalog()["languages"]}
    assert catalog["ru"]["installed"] is True
    assert catalog["ru"]["native"] is True
    assert catalog["ru"]["state"] == "native"

    snap = state.state_snapshot()
    assert snap["master"]["has_native_ru"] is True
    assert snap["scenes"][0]["narration_ru"].startswith("Рим вырос на семи холмах")

    plan = state.plan_voice_queue({"languages": ["ru"], "voice_name": "Kore", "model": "gemini-3.8-flash-tts"})
    assert plan["total_tracks"] == 2
    prepared = state._prepare_voice_queue(
        {"languages": ["ru"], "voice_name": "Kore", "model": "gemini-3.8-flash-tts"}
    )
    batches = prepared["batches"]
    assert len(batches) == 1
    tracks = batches[0]["scenes"]
    # Technical notes (*Septimontium*) and (шёпотом) must be stripped before reaching TTS!
    assert tracks[0]["narration"] == "Рим вырос на семи холмах и подчинил себе Средиземноморье."
    assert tracks[1]["narration"] == "Но за мраморными храмами скрывалось ожесточённое соперничество сената."
    assert "Septimontium" not in batches[0]["narration"]
    assert "шёпотом" not in batches[0]["narration"]


def test_use_ready_text_mode_skips_machine_translation_for_ready_script(tmp_path, monkeypatch):
    ready_ru_under_generic_tag = """
Сцена 001 — 00:00–00:04 (4 сек.)
Narration: Готовый дикторский текст (*Imperium*) без машинного перевода.
IMAGE PROMPT — ENGLISH:
 Dramatic clouds above marble columns.
""".strip()
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "ready.txt", ready_ru_under_generic_tag.encode("utf-8"))
    monkeypatch.setattr(web_server, "is_language_installed", lambda code: False)
    monkeypatch.setattr(
        web_server,
        "translate_english",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Translation must be skipped in use_ready_text mode")),
    )

    prepared = state._prepare_voice_queue(
        {
            "languages": ["ru"],
            "use_ready_text": True,
            "voice_name": "Kore",
            "model": "gemini-3.8-flash-tts",
        }
    )
    batches = prepared["batches"]
    assert len(batches) == 1
    assert batches[0]["scenes"][0]["narration"] == "Готовый дикторский текст без машинного перевода."


def test_backward_compatibility_english_only_script_still_uses_translation_pipeline_for_ru(tmp_path, monkeypatch):
    en_only_scenario = """
Сцена 001 — 00:00–00:04 (4 сек.)
Озвучка (EN): The aqueduct carried fresh mountain water (*Aqua Claudia*) into the city.
IMAGE PROMPT — ENGLISH:
 Roman stone aqueduct across sunlit valley.
""".strip()
    state = WebState(tmp_path / "workspace")
    state.save_upload("master", "en_only.txt", en_only_scenario.encode("utf-8"))
    monkeypatch.setattr(web_server, "is_language_installed", lambda code: True)

    translated_calls: list[tuple[list[str], str]] = []

    def fake_translate(texts, code: str) -> list[str]:
        items = list(texts)
        translated_calls.append((items, code))
        return ["Акведук нёс чистую горную воду (*Aqua Claudia*) в город." for _ in items]

    monkeypatch.setattr(web_server, "translate_english", fake_translate)

    prepared = state._prepare_voice_queue(
        {"languages": ["ru"], "voice_name": "Kore", "model": "gemini-3.8-flash-tts"}
    )
    batches = prepared["batches"]
    assert len(translated_calls) == 1
    assert translated_calls[0][1] == "ru"
    # Even translated text gets parenthetical Latin glosses stripped before TTS!
    assert batches[0]["scenes"][0]["narration"] == "Акведук нёс чистую горную воду в город."


# ---------------------------------------------------------------------------
# Part 3: Ken Burns alternating (1.00->1.07 odd / 1.07->1.00 even) + 0.25s xfade
# ---------------------------------------------------------------------------

def test_ken_burns_alternating_zooms_in_1_00_to_1_07_on_odd_and_out_1_07_to_1_00_on_even():
    assert "ken_burns_alternating" in FRAMING_PRESETS

    z_scene_1, x1, y1 = renderer.zoom_motion("ken_burns_alternating", 0, 120, 0.07, scene_number=1)
    z_scene_2, x2, y2 = renderer.zoom_motion("ken_burns_alternating", 1, 120, 0.07, scene_number=2)
    z_scene_3, _, _ = renderer.zoom_motion("ken_burns_alternating", 2, 120, 0.07, scene_number=3)
    z_scene_4, _, _ = renderer.zoom_motion("ken_burns_alternating", 3, 120, 0.07, scene_number=4)

    assert z_scene_1.startswith("1+0.07000*")
    assert z_scene_2.startswith("1.07000-0.07000*")
    assert z_scene_3.startswith("1+0.07000*")
    assert z_scene_4.startswith("1.07000-0.07000*")
    assert x1 == x2 == "iw/2-(iw/zoom/2)"
    assert y1 == y2 == "ih/2-(ih/zoom/2)"


def test_render_ken_burns_project_applies_alternating_zoom_and_0_25s_xfade_crossfade(tmp_path, monkeypatch):
    from PIL import Image

    img1 = tmp_path / "001.png"
    img2 = tmp_path / "002.png"
    Image.new("RGB", (320, 180), (40, 60, 90)).save(img1)
    Image.new("RGB", (320, 180), (90, 50, 40)).save(img2)

    scenes = [
        SceneSpec(number=1, prompt="s1", start_sec=0, end_sec=2, narration="", image_path=img1),
        SceneSpec(number=2, prompt="s2", start_sec=2, end_sec=4, narration="", image_path=img2),
    ]

    ffmpeg_calls: list[list[str]] = []

    def fake_run(_ffmpeg, args, **_kwargs):
        ffmpeg_calls.append(list(args))
        Path(args[-1]).parent.mkdir(parents=True, exist_ok=True)
        Path(args[-1]).write_bytes(b"mp4")

    monkeypatch.setattr(renderer, "_run_ffmpeg", fake_run)

    result = renderer.render_ken_burns_project(
        scenes,
        tmp_path / "out",
        ffmpeg="ffmpeg-test",
        width=320,
        height=180,
        fps=24,
        bg_music_enabled=False,
        loudnorm_enabled=False,
    )

    clip_vf_filters = [
        call[call.index("-vf") + 1]
        for call in ffmpeg_calls
        if "-vf" in call and "zoompan=" in call[call.index("-vf") + 1]
    ]
    assert len(clip_vf_filters) == 2
    assert any("z='1+0.07000*" in vf for vf in clip_vf_filters)
    assert any("z='1.07000-0.07000*" in vf for vf in clip_vf_filters)

    xfade_calls = [
        call[call.index("-filter_complex") + 1]
        for call in ffmpeg_calls
        if "-filter_complex" in call and "xfade=" in call[call.index("-filter_complex") + 1]
    ]
    assert len(xfade_calls) == 1
    assert "xfade=transition=fade:duration=0.250000" in xfade_calls[0]

    manifest = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
    assert manifest["framing_preset"] == "ken_burns_alternating"
    assert manifest["zoom"] == pytest.approx(0.07)
    assert manifest["transition_mode"] == "xfade"
    assert manifest["transition_seconds"] == pytest.approx(0.25)
    # Outgoing clip 1 got +0.25s overlap padding so the 0.25s crossfade keeps total content duration at 4.0s!
    assert manifest["content_duration_seconds"] == pytest.approx(4.0)


def test_webui_exposes_ready_text_toggle_and_ken_burns_crossfade_defaults():
    html = Path("webui/index.html").read_text(encoding="utf-8")
    assert 'id="voiceUseReadyText"' in html
    assert 'id="localVoiceUseReadyText"' in html
    assert "Использовать готовый текст без перевода" in html
    assert '<option value="ken_burns_alternating" selected>' in html
    assert 'id="zoomRange" min="0" max="18" value="7"' in html
    assert 'id="transitionRange" min="0" max="100" step="5" value="25"' in html
    assert '<option value="xfade" selected>' in html
