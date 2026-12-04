"""The local voice-over shares the generation timer card with AI Studio."""

from flowbatch import local_tts
from flowbatch.timers import ActivityTimer


def test_local_job_states_map_to_timer_statuses():
    assert local_tts.local_voice_timer_status("idle") == "idle"
    assert local_tts.local_voice_timer_status("") == "idle"
    assert local_tts.local_voice_timer_status("preparing") == "running"
    assert local_tts.local_voice_timer_status("running") == "running"
    assert local_tts.local_voice_timer_status("stopping") == "running"
    assert local_tts.local_voice_timer_status("done") == "done"
    assert local_tts.local_voice_timer_status("stopped") == "stopped"
    assert local_tts.local_voice_timer_status("error") == "done_with_errors"


def test_only_running_time_is_counted_and_a_new_run_starts_from_zero():
    timer = ActivityTimer()
    # The page polls about every 2 s; gaps longer than 5 s are not counted as work (see timers.py).
    for second in range(0, 20, 2):
        timer.observe("running", second // 5, 4, run_key="first", now=float(second))
    done = timer.observe("done", 4, 4, run_key="first", now=20.0)
    # Time is credited up to the last poll that still saw the run working (18 s), not up to the stop.
    assert done["elapsed_ms"] == 18000
    assert done["done"] == 4 and done["total"] == 4

    # A new run (new run_id) starts a fresh clock, even though the previous run is finished.
    fresh = timer.observe("running", 0, 3, run_key="second", now=100.0)
    assert fresh["elapsed_ms"] == 0
    assert fresh["total"] == 3


def test_timer_card_ids_exist_in_the_page():
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "webui" / "index.html").read_text(encoding="utf-8")
    for element_id in ("timerLocal", "timerLocalState", "timerLocalClock", "timerLocalDone", "timerLocalAvg", "timerLocalEta"):
        assert f'id="{element_id}"' in html, element_id
    assert "['flow','voice','local','montage']" in html
