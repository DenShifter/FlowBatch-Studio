"""Tests for v1.16.8: complete CapCut removal + Claude Animation / Remotion Export Pack."""
from __future__ import annotations

import io
import json
import math
import struct
import threading
import urllib.request
import wave
import zipfile
from pathlib import Path

from PIL import Image
import pytest

from flowbatch import browser, claude_export, launcher, web_server
from flowbatch.claude_export import (
    build_claude_prompt_text,
    camera_motion_for_scene,
    claude_export_status,
    export_claude_package,
    extract_scene_overlay_text,
    safe_ascii_pack_slug,
    transition_out_for_scene,
)
from flowbatch.ffmpeg import find_ffmpeg
from flowbatch.models import SceneSpec
from flowbatch.web_server import FlowBatchHandler, ThreadingHTTPServer, WebState

ROOT = Path(__file__).resolve().parents[1]


def _make_wav(path: Path, duration_sec: float = 1.5, sample_rate: int = 24000, freq_hz: float = 440.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(round(duration_sec * sample_rate)))
    buf = bytearray()
    for i in range(n_frames):
        val = int(12000 * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate)))
        buf.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))
    return path


def _make_image(path: Path, fmt: str = "PNG", color: tuple[int, int, int] = (40, 90, 160)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (320, 180), color=color)
    img.save(path, format=fmt)
    return path


class TestCapCutRemovedCompletely:
    def test_capcut_absent_from_browser_and_web_server(self):
        assert not hasattr(browser, "CAPCUT_URL")
        assert not hasattr(browser, "capcut_upload")
        assert not hasattr(browser, "_capcut_upload")
        assert not hasattr(web_server, "capcut_upload")

        browser_src = (ROOT / "flowbatch" / "browser.py").read_text(encoding="utf-8")
        server_src = (ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")
        assert "capcut" not in browser_src.lower()
        assert "capcut" not in server_src.lower()

    def test_capcut_absent_from_ui_and_claude_export_present(self):
        ui = (ROOT / "webui" / "index.html").read_text(encoding="utf-8")
        assert "capcut" not in ui.lower()
        assert 'id="page-montage"' in ui
        assert 'data-page="montage"' in ui
        assert 'id="claudeExportStart"' in ui
        assert 'id="claudePackZip"' in ui
        assert 'id="claudeCopyPrompt"' in ui
        assert 'id="claudeDownloadManifest"' in ui
        assert 'id="claudeDownloadZip"' in ui
        assert 'id="claudeOpenFolder"' in ui
        assert "Экспорт пакета для Claude (Анимация / Remotion)" in ui
        assert "Сразу упаковать в .zip" in ui

    def test_start_signin_rejects_all_services_including_capcut(self, tmp_path):
        state = WebState(tmp_path / "workspace")
        for svc in ("capcut", "flow", "voice"):
            with pytest.raises(ValueError, match="обычном браузере"):
                state.start_signin(svc)


class TestClaudeExportHelpers:
    def test_safe_ascii_pack_slug_transliterates_cyrillic_and_strips_spaces(self):
        slug = safe_ascii_pack_slug("Падение Рима: Часть 1 (Финал)")
        assert slug == "padenie_rima_chast_1_final"
        assert all(ch.isascii() and (ch.isalnum() or ch in "_-") for ch in slug)
        assert " " not in slug
        assert safe_ascii_pack_slug("   ") == "project"

    def test_camera_motion_and_transitions_match_presets(self):
        assert camera_motion_for_scene("ken_burns_alternating", 0, scene_number=1) == "slow_zoom_in"
        assert camera_motion_for_scene("ken_burns_alternating", 1, scene_number=2) == "slow_zoom_out"
        assert camera_motion_for_scene("dynamic_alternating", 0) == "slow_zoom_in"
        assert camera_motion_for_scene("dynamic_alternating", 2) == "pan_right"
        assert camera_motion_for_scene("dynamic_alternating", 3) == "pan_left"
        assert camera_motion_for_scene("cinematic_tight", 2) == "slow_zoom_out"

        assert transition_out_for_scene("xfade", 0.25, is_last=False) == "crossfade"
        assert transition_out_for_scene("fade", 0.25, is_last=False) == "fade_black"
        assert transition_out_for_scene("xfade", 0.25, is_last=True) == "none"
        assert transition_out_for_scene("xfade", 0.0, is_last=False) == "none"

    def test_extract_scene_overlay_text(self):
        assert extract_scene_overlay_text("Титры: 1453 год — Константинополь\nIMAGE PROMPT: Walls at dawn.") == "1453 год — Константинополь"
        assert extract_scene_overlay_text("Overlay: «Падение стен»\nVisual only.") == "Падение стен"
        assert extract_scene_overlay_text("Visual only without overlay header.") == ""


class TestClaudeExportPackageBuilder:
    def test_export_builds_ascii_images_aligned_audio_manifest_prompt_and_zip(self, tmp_path):
        project_dir = tmp_path / "Мой проект История"
        raw_assets = project_dir / "raw_inputs"
        # Deliberately give source images Cyrillic & space-filled names and mixed JPEG/PNG formats
        img1 = _make_image(raw_assets / "Кадр 01 Начало.jpg", fmt="JPEG", color=(180, 50, 50))
        img2 = _make_image(raw_assets / "Сцена 02 — Кульминация.webp", fmt="WEBP", color=(50, 160, 70))
        img3 = _make_image(raw_assets / "003 финал.png", fmt="PNG", color=(40, 80, 200))

        wav1 = _make_wav(raw_assets / "озвучка 01.wav", duration_sec=1.50)
        wav2 = _make_wav(raw_assets / "озвучка 02.wav", duration_sec=2.00)
        wav3 = _make_wav(raw_assets / "озвучка 03.wav", duration_sec=1.20)

        scenes = [
            SceneSpec(
                number=1,
                prompt="Overlay: Глава I. Рассвет\nWide establishing shot.",
                narration="First spoken narration (*whisper*).",
                start_sec=0.0,
                end_sec=4.0,
                duration_sec=4.0,
                image_path=img1,
            ),
            SceneSpec(
                number=2,
                prompt="Close-up portrait.",
                narration="Second spoken narration.",
                start_sec=4.0,
                end_sec=8.0,
                duration_sec=4.0,
                image_path=img2,
            ),
            SceneSpec(
                number=3,
                prompt="Титры: Эпилог\nSunset horizon.",
                narration="Final spoken narration.",
                start_sec=8.0,
                end_sec=12.0,
                duration_sec=4.0,
                image_path=img3,
            ),
        ]

        ffmpeg_bin = find_ffmpeg()
        result = export_claude_package(
            project_name="История: Рассвет Империи",
            project_dir=project_dir,
            scenes=scenes,
            audio_by_scene={1: wav1, 2: wav2, 3: wav3},
            width=1920,
            height=1080,
            aspect_ratio="16:9",
            fps=30,
            framing_preset="ken_burns_alternating",
            transition_mode="xfade",
            transition_sec=0.25,
            audio_pad_tail_sec=0.10,
            pack_zip=True,
            ffmpeg=ffmpeg_bin,
        )

        export_dir = project_dir / "claude_export"
        assert export_dir.is_dir()
        assert result["scene_count"] == 3

        # 1. Verify sequential ASCII-only PNG image filenames & valid PNG headers
        images = sorted((export_dir / "assets" / "images").iterdir())
        assert [p.name for p in images] == ["scene_001.png", "scene_002.png", "scene_003.png"]
        for p in images:
            assert p.name.isascii() and " " not in p.name
            assert p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"

        # 2. Verify manifest.json exact schema & timings
        manifest = json.loads((export_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["project_name"] == "История: Рассвет Империи"
        assert manifest["fps"] == 30
        assert manifest["resolution"] == {"width": 1920, "height": 1080}
        assert manifest["audio_file"] in {"assets/audio/voiceover.mp3", "assets/audio/voiceover.wav"}
        assert (export_dir / manifest["audio_file"]).is_file()
        assert (export_dir / manifest["audio_file"]).stat().st_size > 1000

        m_scenes = manifest["scenes"]
        assert len(m_scenes) == 3
        assert [s["index"] for s in m_scenes] == [1, 2, 3]
        assert [s["image"] for s in m_scenes] == [
            "assets/images/scene_001.png",
            "assets/images/scene_002.png",
            "assets/images/scene_003.png",
        ]
        # Audio-driven duration: ~1.50 + 0.10 = 1.60s, ~2.00 + 0.10 = 2.10s, ~1.20 + 0.10 = 1.30s
        assert m_scenes[0]["start_sec"] == 0.0
        assert abs(m_scenes[0]["duration_sec"] - 1.6) <= 0.1
        assert m_scenes[1]["start_sec"] == m_scenes[0]["end_sec"]
        assert abs(m_scenes[1]["duration_sec"] - 2.1) <= 0.1
        assert m_scenes[2]["start_sec"] == m_scenes[1]["end_sec"]
        assert manifest["total_duration_sec"] == m_scenes[-1]["end_sec"]

        # Technical stage cues stripped from voiceover_text
        assert m_scenes[0]["voiceover_text"] == "First spoken narration."
        assert m_scenes[0]["camera_motion"] == "slow_zoom_in"
        assert m_scenes[1]["camera_motion"] == "slow_zoom_out"
        assert m_scenes[2]["camera_motion"] == "slow_zoom_in"
        assert m_scenes[0]["overlay_text"] == "Глава I. Рассвет"
        assert m_scenes[1]["overlay_text"] == ""
        assert m_scenes[2]["overlay_text"] == "Эпилог"
        assert m_scenes[0]["transition_out"] == "crossfade"
        assert m_scenes[1]["transition_out"] == "crossfade"
        assert m_scenes[2]["transition_out"] == "none"

        # Per-scene audio files also exported with clean ASCII names
        for s in m_scenes:
            assert s["audio"].startswith("assets/audio/scene_00")
            assert (export_dir / s["audio"]).is_file()

        # 3. Verify CLAUDE_PROMPT.txt
        prompt_txt = (export_dir / "CLAUDE_PROMPT.txt").read_text(encoding="utf-8")
        assert "manifest.json" in prompt_txt
        assert "Remotion" in prompt_txt
        assert "1920x1080" in prompt_txt
        assert manifest["audio_file"] in prompt_txt

        # 4. Verify optional .zip archive has only forward-slash ASCII internal paths
        zip_path = Path(result["zip_path"])
        assert zip_path.is_file()
        assert zip_path.name == "istoriya_rassvet_imperii_claude_pack.zip"
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            assert "claude_export/manifest.json" in names
            assert "claude_export/CLAUDE_PROMPT.txt" in names
            assert "claude_export/assets/images/scene_001.png" in names
            assert f"claude_export/{manifest['audio_file']}" in names
            for entry in names:
                assert entry.isascii() and " " not in entry

        status = claude_export_status(project_dir, "История: Рассвет Империи")
        assert status["ready"] is True
        assert status["zip_ready"] is True
        assert status["scene_count"] == 3

    def test_pure_python_fallback_when_ffmpeg_unavailable(self, tmp_path):
        project_dir = tmp_path / "proj"
        img1 = _make_image(project_dir / "in" / "1.jpg", fmt="JPEG")
        wav1 = _make_wav(project_dir / "in" / "1.wav", duration_sec=1.0)
        scenes = [
            SceneSpec(
                number=1,
                prompt="Visual.",
                narration="Hello world.",
                start_sec=0.0,
                end_sec=2.0,
                duration_sec=2.0,
                image_path=img1,
            )
        ]
        res = export_claude_package(
            project_name="NoFFmpegTest",
            project_dir=project_dir,
            scenes=scenes,
            audio_by_scene={1: wav1},
            pack_zip=False,
            ffmpeg=None,
        )
        export_dir = project_dir / "claude_export"
        assert res["audio_file"] == "assets/audio/voiceover.wav"
        assert (export_dir / "assets" / "audio" / "voiceover.wav").is_file()
        assert (export_dir / "assets" / "images" / "scene_001.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


class TestClaudeExportHttpEndpoints:
    def test_http_endpoints_serve_prompt_manifest_and_zip(self, tmp_path):
        state = WebState(tmp_path / "workspace")
        state.select_project(name="Византия 1453")
        master = (
            "СЦЕНА 01: 00:00–00:04 (4 сек.)\n"
            "Озвучка (RU): Первый залп орудий потряс древние стены.\n"
            "IMAGE PROMPT — ENGLISH:\n"
            "Cannons firing at ancient walls at dawn.\n"
        )
        state.save_upload("master", "master.txt", master.encode("utf-8"))
        img_buf = io.BytesIO()
        Image.new("RGB", (160, 90), color=(90, 60, 40)).save(img_buf, format="JPEG")
        state.save_upload("asset", "images_flow/001_кадр.jpg", img_buf.getvalue())

        wav_file = tmp_path / "001.wav"
        _make_wav(wav_file, duration_sec=1.2)
        state.save_upload("asset", "audio_ai_studio/ru/001.wav", wav_file.read_bytes())

        state.start_task("claude_export", {"pack_zip": True, "languages": ["ru"], "use_ready_text": True})
        for _ in range(100):
            snap = state.jobs.snapshot()["job"]
            if not snap["running"]:
                break
            threading.Event().wait(0.05)
        assert state.jobs.snapshot()["job"]["status"] == "done"

        snap = state.state_snapshot()
        assert snap["claude_export"]["ready"] is True
        assert snap["claude_export"]["zip_ready"] is True

        class BoundHandler(FlowBatchHandler):
            pass

        BoundHandler.state = state
        BoundHandler.web_root = ROOT / "webui"
        server = ThreadingHTTPServer(("127.0.0.1", 0), BoundHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/claude-export/prompt", timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                assert payload["ok"] is True
                assert "Remotion" in payload["prompt"]

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/claude-export/file?kind=manifest", timeout=5) as resp:
                manifest = json.loads(resp.read().decode("utf-8"))
                assert manifest["project_name"] == "Византия 1453"
                assert manifest["scenes"][0]["voiceover_text"] == "Первый залп орудий потряс древние стены."

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/claude-export/file?kind=zip", timeout=5) as resp:
                zip_bytes = resp.read()
                with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                    assert "claude_export/manifest.json" in zf.namelist()
        finally:
            server.shutdown()
            server.server_close()
