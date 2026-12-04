import threading
import time
from pathlib import Path

from flowbatch.web_server import WebState

ROOT = Path(__file__).resolve().parents[1]


def test_queue_snapshots_and_state_expose_timers(tmp_path):
    state = WebState(tmp_path / "workspace")
    flow = state.flow_queue_snapshot()
    voice = state.voice_queue_snapshot()
    assert set(flow["timer"]) >= {"status", "active", "elapsed_ms", "done", "total", "average_ms", "eta_ms"}
    assert set(voice["timer"]) >= {"status", "active", "elapsed_ms", "done", "total"}
    assert flow["timer"]["status"] == "idle" and flow["timer"]["elapsed_ms"] == 0
    timers = state.state_snapshot()["timers"]
    assert set(timers) == {"flow", "voice", "local", "montage"}
    assert timers["montage"]["elapsed_ms"] == 0


def test_montage_timer_follows_ffmpeg_job_progress(tmp_path):
    state = WebState(tmp_path / "workspace")
    gate = threading.Event()
    reached = threading.Event()

    def assemble(log, progress, cancel):
        progress("Сборка", 50)
        reached.set()
        gate.wait(5)

    state.jobs.start("FFmpeg · сборка видео", assemble)
    assert reached.wait(5)
    running = state.montage_timer_snapshot()
    assert running["status"] == "running"
    assert running["done"] == 50 and running["total"] == 100
    gate.set()
    for _ in range(100):
        if state.jobs.snapshot()["job"]["status"] == "done":
            break
        time.sleep(0.02)
    finished = state.montage_timer_snapshot()
    assert finished["status"] == "done"
    assert finished["eta_ms"] == 0 or finished["eta_ms"] is None


def test_web_page_has_three_timer_cards_and_tick():
    html = (ROOT / "webui" / "index.html").read_text(encoding="utf-8")
    for card in ("timerFlow", "timerVoice", "timerMontage"):
        assert f'id="{card}"' in html
    assert "setInterval(paintTimers,250)" in html
    assert "timers=data.timers" in html or "timerSnapshots=data.timers" in html


def test_extensions_duplicate_timer_row_from_status():
    content = (ROOT / "chrome_extension" / "content.js").read_text(encoding="utf-8")
    voice = (ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    for source in (content, voice):
        assert 'id="timerClock"' in source and 'id="timerEta"' in source
        assert "function renderTimer(" in source
    assert "renderTimer(queue && queue.timer)" in content
    assert "renderTimer(status && status.timer)" in voice
    # Montage is intentionally not shown in the extension.
    assert "timerMontage" not in content and "timerMontage" not in voice
