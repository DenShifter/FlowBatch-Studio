"""Group audio without clear pauses must still split (approximately) instead of holding the queue."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is needed to run the extension's audio code")
def test_splitter_handles_pauseless_and_short_break_group_audio():
    completed = subprocess.run(
        ["node", str(ROOT / "tests" / "js" / "voice_split_check.js")],
        capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout


def test_extension_keeps_the_strict_clear_pause_tier_first():
    audio = (ROOT / "chrome_extension" / "voice_audio.js").read_text(encoding="utf-8")
    assert audio.index("minimumPause: CLEAR_PAUSE_SECONDS") < audio.index("valleyCandidates(decoded)")
    assert 'selected = { ...found, quality: "approximate" }' in audio
