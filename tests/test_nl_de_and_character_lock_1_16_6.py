"""Regression & feature tests for v1.16.6:
1. Native Dutch (NL) & German (DE) voiceover recognition (`Озвучка (NL):` / `Voiceover (NL):`,
   `Озвучка (DE):` / `Voiceover (DE):`, `ПОЛНЫЙ НИДЕРЛАНДСКИЙ ТЕКСТ ОЗВУЧКИ`,
   `ПОЛНЫЙ НЕМЕЦКИЙ ТЕКСТ ОЗВУЧКИ`), automatic language detection without machine translation,
   Edge-TTS (`nl-NL` / `de-DE`) voices & synthesis, and `(*...*)` + NL/DE stage remark stripping.
2. Google Flow Character Lock (`Reference Lock`: `off`, `upload`, `auto_first` from Scene 1 or
   `CHARACTER DESIGN BIBLE`, `@name` character tag prepending, extension lock & reset re-attach).
"""
from __future__ import annotations

import base64
import json
import threading
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

import pytest

from flowbatch import edge_tts_engine, voice
from flowbatch.prompt_parser import (
    extract_character_design_bible_prompt,
    extract_full_narration_block,
    has_native_narration,
    native_narration_languages,
    parse_master_prompt,
)
from flowbatch.voice import clean_narration_for_tts
from flowbatch.web_server import FlowBatchHandler, WebState, _image_prompt

PROJECT_ROOT = Path(__file__).resolve().parents[1]


DUTCH_MASTER_SAMPLE = """CHARACTER DESIGN BIBLE
IMAGE PROMPT: Full-body portrait of Willem van Oranje, weathered 45-year-old Dutch nobleman in dark velvet doublet, soft Rembrandt lighting, 16:9.

СЦЕНА 001 | 00:00–00:05 | 5 сек
IMAGE PROMPT: Misty canals of Delft at dawn, oil painting style.
Озвучка (NL): (*fluisterend, rustig*) In de koude herfst van vijftienhonderdtweeëntachtig wachtte Delft in stilte. (pauze) Niemand wist wat er zou komen.

СЦЕНА 002 | 00:05–00:10 | 5 сек
IMAGE PROMPT: Torchlit hall inside Prinsenhof, dramatic shadows.
Voiceover (NL): De prins keek uit het raam (*zucht*) en nam zijn besluit.

5. ПОЛНЫЙ НИДЕРЛАНДСКИЙ ТЕКСТ ОЗВУЧКИ
In de koude herfst van vijftienhonderdtweeëntachtig wachtte Delft in stilte. Niemand wist wat er zou komen.
De prins keek uit het raam en nam zijn besluit.
"""

GERMAN_MASTER_SAMPLE = """SCENE 001 | 00:00–00:06 | 6 sec
IMAGE PROMPT: Medieval Nuremberg workshops at dusk, warm lantern glow.
Озвучка (DE): (*flüsternd, langsam*) Im Winter des Jahres fünfzehnhundert begann eine stille Revolution. (Pause) Kaum jemand bemerkte das erste Uhrwerk.

SCENE 002 | 00:06–00:12 | 6 sec
IMAGE PROMPT: Close-up of brass gears on an oak workbench.
Voiceover (DE): Doch hinter verschlossenen Türen (*leise*) tickte bereits die Zukunft.

5. ПОЛНЫЙ НЕМЕЦКИЙ ТЕКСТ ОЗВУЧКИ
Im Winter des Jahres fünfzehnhundert begann eine stille Revolution. Kaum jemand bemerkte das erste Uhrwerk.
Doch hinter verschlossenen Türen tickte bereits die Zukunft.
"""


# ------------------------------------------------------------------
# Part 1: Native NL / DE parsing, auto-detection, remark stripping & Edge-TTS
# ------------------------------------------------------------------


def test_parse_native_dutch_scenes_and_trailing_summary_block():
    scenes = parse_master_prompt(DUTCH_MASTER_SAMPLE)
    assert len(scenes) == 2
    assert native_narration_languages(scenes) == ["nl"]
    assert has_native_narration(scenes, "nl") is True
    assert has_native_narration(scenes, "de") is False
    assert "wachtte Delft in stilte" in scenes[0].narration_nl
    assert "Озвучка" not in _image_prompt(scenes[0].prompt)
    assert "Voiceover" not in _image_prompt(scenes[1].prompt)
    assert "ПОЛНЫЙ НИДЕРЛАНДСКИЙ" not in scenes[1].prompt

    summary_nl, _ = extract_full_narration_block(DUTCH_MASTER_SAMPLE, "nl")
    assert "De prins keek uit het raam" in summary_nl


def test_parse_native_german_scenes_and_trailing_summary_fallback():
    # Also verify fallback distribution when scene 2 has no inline label but trailing summary block exists
    script = """SCENE 001 | 00:00–00:04 | 4 sec
IMAGE PROMPT: Alpine pass in snow.

SCENE 002 | 00:04–00:08 | 4 sec
IMAGE PROMPT: Monastery library by candlelight.

5. ПОЛНЫЙ НЕМЕЦКИЙ ТЕКСТ ОЗВУЧКИ
Der Schnee fiel dicht über dem Pass.

In der Bibliothek brannte noch eine einzige Kerze.
"""
    scenes = parse_master_prompt(script)
    assert len(scenes) == 2
    assert native_narration_languages(scenes) == ["de"]
    assert scenes[0].narration_de == "Der Schnee fiel dicht über dem Pass."
    assert scenes[1].narration_de == "In der Bibliothek brannte noch eine einzige Kerze."


def test_clean_narration_strips_star_notes_and_nl_de_stage_remarks():
    cleaned_nl = clean_narration_for_tts(
        "(*fluisterend, rustig*) In de koude herfst wachtte Delft. (pauze) (*technische noot*) Niemand wist het."
    )
    assert cleaned_nl == "In de koude herfst wachtte Delft. Niemand wist het."

    cleaned_de = clean_narration_for_tts(
        "(*flüsternd*) Im Winter begann alles. (Pause 2 Sek.) (*Regieanweisung: tiefer Ton*) Die Uhr schlug zwölf."
    )
    assert cleaned_de == "Im Winter begann alles. Die Uhr schlug zwölf."


def test_native_nl_and_de_auto_detect_language_and_skip_machine_translation(tmp_path, monkeypatch):
    def forbid_translate(*_args, **_kwargs):
        raise AssertionError("Machine translation must NOT be called when native NL/DE tags exist!")

    monkeypatch.setattr("flowbatch.web_server.translate_english", forbid_translate)
    monkeypatch.setattr("flowbatch.web_server.is_language_installed", lambda _code: False)

    # 1. Dutch project
    state = WebState(tmp_path / "ws_nl")
    upload_res = state.save_upload("master", "dutch.txt", DUTCH_MASTER_SAMPLE.encode("utf-8"))
    assert upload_res["native_languages"] == ["nl"]

    snap = state.state_snapshot()
    assert snap["master"]["native_languages"] == ["nl"]
    cat = {row["code"]: row for row in state.voice_language_catalog()["languages"]}
    assert cat["nl"]["native"] is True
    assert cat["nl"]["installed"] is True

    # Auto-detects ["nl"] without caller specifying languages, strips (*...*) and (pauze) before TTS!
    plan_nl = state.plan_voice_queue({"voice_name": "Charon"}, allow_empty=True)
    assert plan_nl["total_tracks"] == 2
    prep_nl = state._prepare_voice_queue({"voice_name": "Charon"})
    assert prep_nl["languages"] == ["nl"]
    batch_text_nl = prep_nl["batches"][0]["narration"]
    assert "fluisterend" not in batch_text_nl
    assert "pauze" not in batch_text_nl
    assert "zucht" not in batch_text_nl
    assert "wachtte Delft in stilte" in batch_text_nl

    # 2. German project
    state_de = WebState(tmp_path / "ws_de")
    upload_de = state_de.save_upload("master", "german.txt", GERMAN_MASTER_SAMPLE.encode("utf-8"))
    assert upload_de["native_languages"] == ["de"]

    plan_de = state_de.plan_voice_queue({"voice_name": "Charon"}, allow_empty=True)
    assert plan_de["total_tracks"] == 2
    prep_de = state_de._prepare_voice_queue({"voice_name": "Charon"})
    assert prep_de["languages"] == ["de"]
    batch_text_de = prep_de["batches"][0]["narration"]
    assert "flüsternd" not in batch_text_de
    assert "leise" not in batch_text_de
    assert "stille Revolution" in batch_text_de


def test_edge_tts_catalog_has_requested_dutch_and_german_speakers_and_synthesizes(tmp_path, monkeypatch):
    nl_ids = [v["id"] for v in edge_tts_engine.voices_for_language("nl")]
    de_ids = [v["id"] for v in edge_tts_engine.voices_for_language("de")]
    assert "nl-NL-MaartenNeural" in nl_ids
    assert "nl-NL-ColetteNeural" in nl_ids
    assert "de-DE-ConradNeural" in de_ids
    assert "de-DE-KillianNeural" in de_ids
    assert "de-DE-KatjaNeural" in de_ids

    # Verify Edge-TTS end-to-end track runner writes clean 24kHz WAVs without invoking translation
    synthesized_calls: list[tuple[str, str]] = []

    class FakeEdgeSynth:
        def __init__(self, voice_id: str, _ffmpeg: str, *, rate: str = "+0%"):
            self.voice_id = voice_id
            self.rate = rate
            self.running_note = f"Edge-TTS ({voice_id})"

        def synthesize(self, text: str, output_wav: Path) -> None:
            cleaned = clean_narration_for_tts(text)
            synthesized_calls.append((self.voice_id, cleaned))
            output_wav.parent.mkdir(parents=True, exist_ok=True)
            with wave.open(str(output_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes(b"\x00\x00" * 12000)

        def close(self) -> None:
            pass

    monkeypatch.setattr(edge_tts_engine, "is_available", lambda: True)
    monkeypatch.setattr(edge_tts_engine, "EdgeTtsSynthesizer", FakeEdgeSynth)
    monkeypatch.setattr("flowbatch.web_server.find_ffmpeg", lambda *_a, **_kw: "/usr/bin/ffmpeg")
    monkeypatch.setattr("flowbatch.web_server.is_language_installed", lambda _code: False)

    state = WebState(tmp_path / "ws_edge")
    state.save_upload("master", "dutch.txt", DUTCH_MASTER_SAMPLE.encode("utf-8"))
    started = state.start_edge_voice({"voices": {"nl": "nl-NL-ColetteNeural"}})
    assert started["languages"] == ["nl"]
    assert started["voices"] == {"nl": "nl-NL-ColetteNeural"}

    import time
    deadline = time.monotonic() + 10.0
    while state.local_voice.running() and time.monotonic() < deadline:
        time.sleep(0.05)

    snap = state.local_voice.snapshot()
    assert snap["state"] == "done", snap
    assert len(synthesized_calls) == 2
    assert synthesized_calls[0][0] == "nl-NL-ColetteNeural"
    assert "(*fluisterend" not in synthesized_calls[0][1]
    assert (state.assets_dir / "audio_ai_studio" / "nl" / "001.wav").is_file()
    assert (state.assets_dir / "audio_ai_studio" / "nl" / "002.wav").is_file()


# ------------------------------------------------------------------
# Part 2: Google Flow Character Reference Lock (off / upload / auto_first + @tag)
# ------------------------------------------------------------------


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def test_flow_reference_upload_mode_and_character_tag_prepending(tmp_path):
    state = WebState(tmp_path / "ws_ref_upload")
    state.save_upload(
        "master",
        "master.txt",
        (
            "SCENE 001 | 00:00–00:04 | 4 sec\nIMAGE PROMPT: Standing on castle wall at sunrise.\n"
            "SCENE 002 | 00:04–00:08 | 4 sec\nIMAGE PROMPT: Riding through snowy forest.\n"
        ).encode("utf-8"),
    )

    # Choosing `upload` without uploading a file is rejected cleanly before queue starts
    with pytest.raises(ValueError, match="референс"):
        state.start_flow_queue({"reference_mode": "upload"})

    up = state.save_upload("flow_ref", "hero_portrait.png", PNG_1X1)
    assert up["reference"]["mode"] == "upload"
    assert up["reference"]["has_uploaded"] is True
    assert up["reference"]["ready"] is True

    state.start_flow_queue({"reference_mode": "upload", "character_tag": "hero"})
    first = state.next_flow_prompt()
    assert first["number"] == 1
    assert first["prompt"] == "@hero Standing on castle wall at sunrise."
    assert first["reference_lock"]["enabled"] is True
    assert first["reference_lock"]["mode"] == "upload"
    assert first["reference_lock"]["sha256"] == up["reference"]["sha256"]

    ref_payload = state.flow_reference_payload()
    assert ref_payload["ready"] is True
    assert base64.b64decode(ref_payload["data_base64"]) == PNG_1X1


def test_flow_reference_auto_first_uses_character_design_bible_then_locks_all_scenes(tmp_path):
    state = WebState(tmp_path / "ws_ref_bible")
    state.save_upload("master", "dutch.txt", DUTCH_MASTER_SAMPLE.encode("utf-8"))

    bible = extract_character_design_bible_prompt(DUTCH_MASTER_SAMPLE)
    assert "Willem van Oranje" in bible

    snap = state.start_flow_queue({"reference_mode": "auto_first", "character_tag": "@willem"})
    # 1 portrait step (number=0) + 2 scenes = 3 items
    assert snap["pending"] == 3

    step0 = state.next_flow_prompt()
    assert step0["number"] == 0
    assert step0["is_character_reference"] is True
    assert step0["prompt"].startswith("@willem ")
    assert "Willem van Oranje" in step0["prompt"]
    assert "reference_lock" not in step0  # Generating the portrait itself must not require an existing reference

    saved0 = state.save_flow_image(0, PNG_1X1, "image/png", lease_id=step0["lease_id"])
    assert saved0["is_character_reference"] is True
    rep0 = state.report_flow_result(0, "done", lease_id=step0["lease_id"])
    assert rep0["status"] == "running"
    assert state.flow_reference_snapshot()["has_auto"] is True

    # Scene 1 now automatically receives reference_lock=True with the generated portrait!
    state.flow_pause_until = 0.0
    step1 = state.next_flow_prompt()
    assert step1["number"] == 1
    assert step1["prompt"].startswith("@willem ")
    assert step1["reference_lock"]["enabled"] is True
    assert step1["reference_lock"]["mode"] == "auto_first"


def test_flow_reference_auto_first_without_bible_captures_scene_1_for_remaining_scenes(tmp_path):
    state = WebState(tmp_path / "ws_ref_scene1")
    state.save_upload(
        "master",
        "scenes.txt",
        (
            "SCENE 001 | 00:00–00:04 | 4 sec\nIMAGE PROMPT: Young explorer in leather coat.\n"
            "SCENE 002 | 00:04–00:08 | 4 sec\nIMAGE PROMPT: Explorer crossing rope bridge.\n"
        ).encode("utf-8"),
    )
    snap = state.start_flow_queue({"reference_mode": "auto_first"})
    assert snap["pending"] == 2

    # Scene 1 runs without reference_lock so it can produce the reference image
    s1 = state.next_flow_prompt()
    assert s1["number"] == 1
    assert "reference_lock" not in s1
    state.save_flow_image(1, PNG_1X1, "image/png", lease_id=s1["lease_id"])
    state.report_flow_result(1, "done", lease_id=s1["lease_id"])

    # Scene 2 now automatically locks onto Scene 1's saved image!
    state.flow_pause_until = 0.0
    s2 = state.next_flow_prompt()
    assert s2["number"] == 2
    assert s2["reference_lock"]["enabled"] is True
    assert s2["reference_lock"]["mode"] == "auto_first"
    assert base64.b64decode(state.flow_reference_payload()["data_base64"]) == PNG_1X1


def test_http_endpoints_and_extension_contract_for_reference_lock_and_edge_tts(tmp_path):
    state = WebState(tmp_path / "ws_http")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with urlopen(base + "/api/edge-voice/voices") as resp:
            edge_data = json.loads(resp.read())
        assert edge_data["ok"] is True
        codes = {row["code"] for row in edge_data["languages"]}
        assert {"nl", "de", "ru", "en"}.issubset(codes)

        req = Request(
            base + "/api/flow/reference/settings",
            data=json.dumps({"reference_mode": "auto_first", "character_tag": "knight"}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req) as resp:
            saved = json.loads(resp.read())
        assert saved["reference"]["mode"] == "auto_first"
        assert saved["reference"]["character_tag"] == "@knight"
    finally:
        server.shutdown()
        server.server_close()

    content_js = (PROJECT_ROOT / "chrome_extension" / "content.js").read_text(encoding="utf-8")
    worker_js = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    ui_html = (PROJECT_ROOT / "webui" / "index.html").read_text(encoding="utf-8")

    assert 'message.type === "FLOW_GET_REFERENCE"' in worker_js
    assert "ensureCharacterReferenceAttached(item, initialField)" in content_js
    assert "ensureLockClicked" in content_js
    assert 'id="flowRefMode"' in ui_html
    assert 'id="flowCharTag"' in ui_html
    assert 'data-engine="edge"' in ui_html
