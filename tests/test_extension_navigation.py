import json
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SERVICE_WORKER = PROJECT_ROOT / "chrome_extension" / "service_worker.js"
HARNESS = Path(__file__).with_name("extension_navigation_harness.js")
FLOW = {"target": "flow", "url": "https://flow.google.com/", "seq": 1000}
PROGRAM = {"target": "program", "url": "", "seq": 2000}
AISTUDIO = {"target": "aistudio", "url": "https://aistudio.google.com/generate-speech?model=m", "seq": 3000}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is needed to run the extension script")
def test_service_worker_switches_tabs_in_order_and_acknowledges_each_command():
    scenario = [
        {"server": FLOW},
        {"server": PROGRAM},
        {},  # the same command again: no new tab, the acknowledgement is repeated
        {"server": AISTUDIO},
        {"close": "flow.google.com", "server": {"target": "flow", "url": "https://flow.google.com/", "seq": 4000}, "failCreate": True},
        {"failCreate": False},  # the failed switch is retried on the next trigger
    ]
    completed = subprocess.run(
        ["node", str(HARNESS), str(SERVICE_WORKER), json.dumps(scenario)],
        capture_output=True, text=True, timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    results = json.loads(completed.stdout)

    assert results[0]["tabs"] == [{"url": "https://flow.google.com/", "active": True}]
    assert results[0]["newAcks"] == [1000]
    assert results[1]["created"] == 1
    assert results[1]["tabs"][-1] == {"url": "http://127.0.0.1:8765/", "active": True}
    assert results[1]["tabs"][0]["active"] is False  # the Flow tab stays open, just in the background
    assert results[1]["newAcks"] == [2000]
    assert results[2]["created"] == 0 and results[2]["newAcks"] == [2000]
    assert results[3]["tabs"][-1]["url"].startswith("https://aistudio.google.com/generate-speech")
    assert results[3]["tabs"][-1]["active"] is True
    assert results[3]["newAcks"] == [3000]
    assert results[4]["warnings"] and results[4]["newAcks"] == []  # no acknowledgement for a switch that failed
    assert results[5]["tabs"][-1] == {"url": "https://flow.google.com/", "active": True}
    assert results[5]["newAcks"] == [4000]
