from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SPLITTER = PROJECT_ROOT / "chrome_extension" / "voice_audio.js"
CONTENT = PROJECT_ROOT / "chrome_extension" / "voice_content.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")

# Same harness idea as test_voice_audio_split.py, but the pattern comes from argv so each case can differ.
HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const path = process.argv[1];
const pattern = JSON.parse(process.argv[2]);
const SAMPLE_RATE = 24000;

function makeBuffer(items) {
  const totalSeconds = items.reduce((sum, item) => sum + item.seconds, 0);
  const length = Math.round(totalSeconds * SAMPLE_RATE);
  const data = new Float32Array(length);
  let cursor = 0;
  for (const item of items) {
    const frames = Math.round(item.seconds * SAMPLE_RATE);
    for (let index = 0; index < frames; index += 1) {
      data[cursor + index] = item.level === 0 ? 0 : Math.sin((cursor + index) / 12) * item.level;
    }
    cursor += frames;
  }
  return { sampleRate: SAMPLE_RATE, length, duration: totalSeconds, numberOfChannels: 1, getChannelData: () => data };
}

const context = { console, btoa, atob, DataView, Uint8Array, Float32Array, Math, Number, String, Array, Boolean, window: {}, globalThis: {} };
vm.createContext(context);
vm.runInContext(fs.readFileSync(path, "utf8"), context);
const api = context.globalThis.FlowBatchVoiceAudio ?? context.window.FlowBatchVoiceAudio;
const buffer = makeBuffer(pattern);
context.window.AudioContext = function AudioContext() {
  return { decodeAudioData: async () => buffer, close: async () => {} };
};
const scenes = [
  { number: 1, narration: "The first scene has a short opening narration line." },
  { number: 2, narration: "The second scene narration is a little longer than the opening line here." },
  { number: 3, narration: "A third closing line." }
];
api.splitAudio({ audio_base64: btoa("placeholder") }, scenes).then(
  result => process.stdout.write(JSON.stringify({
    quality: result.split_quality,
    durations: result.segments.map(segment => segment.duration_sec),
    total: result.source_duration_sec
  })),
  error => process.stdout.write(JSON.stringify({ error: String(error && error.message || error) }))
);
"""


def _split(pattern: list[dict]) -> dict:
    completed = subprocess.run(
        ["node", "-e", HARNESS, str(SPLITTER), json.dumps(pattern)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_short_but_real_scene_breaks_are_split_as_approximate_not_held():
    # Pauses of 0.18 s: below the clear 0.26 s rule, but real breaks. Used to hold the whole group.
    result = _split([
        {"seconds": 1.0, "level": 0.05}, {"seconds": 0.18, "level": 0}, {"seconds": 1.0, "level": 0.05},
        {"seconds": 1.6, "level": 0.05}, {"seconds": 0.18, "level": 0}, {"seconds": 1.0, "level": 0.05},
        {"seconds": 1.0, "level": 0.05}, {"seconds": 0.18, "level": 0}, {"seconds": 1.0, "level": 0.05},
    ])
    assert "error" not in result, result
    assert result["quality"] == "approximate"
    assert len(result["durations"]) == 3
    assert abs(sum(result["durations"]) - result["total"]) < 0.1


def test_audio_without_any_break_is_still_refused():
    result = _split([{"seconds": 12, "level": 0.05}])
    assert "Не удалось надёжно найти" in result.get("error", "")


def test_voice_content_waits_for_a_finished_file_before_taking_it():
    source = CONTENT.read_text(encoding="utf-8")
    assert "function generationActivityVisible(button)" in source
    assert "FlowBatchVoiceAudio.waitForFinished({" in source
    assert "isBusy: () => generationActivityVisible(button)," in source
    assert "const GROUP_WAIT_MS = 20 * 60 * 1000;" in source
    # the old behaviour (take the first media element) and the old short cap must be gone
    assert "AUDIO_STABLE_MAX_MS" not in source
    assert "7 * 60 * 1000" not in source
    assert "жду конца генерации" in source


WAIT_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const context = { console, Math, Number, String, Array, Boolean, Date, Map, Set, Promise, window: {}, globalThis: {} };
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
const api = context.globalThis.FlowBatchVoiceAudio;

// Virtual clock: sleep() moves time forward instantly, so a 3-minute generation runs in milliseconds.
async function scenario({ mediaAt, busyAt, stopAt = Infinity, timeoutMs = 20 * 60 * 1000 }) {
  let t = 0;
  let stopped = false;
  const now = () => t;
  const sleep = async ms => { t += ms; };
  const readTop = () => {
    const state = mediaAt(t / 1000);
    return state ? { src: state.src || "blob:x", duration: state.duration, readyState: 4, element: {} } : null;
  };
  const checkStep = async () => { if (t / 1000 >= stopAt) { stopped = true; throw new Error("STOPPED"); } };
  try {
    const top = await api.waitForFinished({
      readTop, isBusy: () => busyAt(t / 1000), checkStep, sleep, now, timeoutMs, pollMs: 700,
    });
    return { ok: true, at: t / 1000, duration: top.duration };
  } catch (error) {
    return { ok: false, at: t / 1000, error: String(error.message || error), stopped };
  }
}

(async () => {
  const out = {};
  // 1. Three-minute stream: the duration grows every 8 s until 180 s, the page is busy until 185 s.
  out.stream = await scenario({
    mediaAt: t => ({ duration: Math.min(180, Math.floor(t / 8) * 8) }),
    busyAt: t => t < 185,
  });
  // 2. Stream ends at 30 s, but the page stays busy until 150 s: must wait for the busy signal to clear.
  out.busyLong = await scenario({
    mediaAt: t => ({ duration: Math.min(30, Math.floor(t / 8) * 8) }),
    busyAt: t => t < 150,
  });
  // 3. Busy signal never clears, file is still: falls back after the stuck limit instead of hanging.
  out.stuck = await scenario({ mediaAt: () => ({ duration: 40 }), busyAt: () => true });
  // 4. No media at all: fails at the timeout with a clear message.
  out.nothing = await scenario({ mediaAt: () => null, busyAt: () => false, timeoutMs: 60000 });
  // 5. Stop pressed during the wait: propagates immediately.
  out.stop = await scenario({ mediaAt: t => ({ duration: t }), busyAt: () => true, stopAt: 10 });
  process.stdout.write(JSON.stringify(out));
})();
"""


def _wait_scenarios() -> dict:
    completed = subprocess.run(
        ["node", "-e", WAIT_HARNESS, str(SPLITTER)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_group_waits_for_a_three_minute_stream_to_finish():
    result = _wait_scenarios()
    stream = result["stream"]
    assert stream["ok"] is True, stream
    assert stream["duration"] == 180, "must not take the file while it is still growing"
    assert stream["at"] >= 180 + 20 - 1, stream  # quiet period (20 s) after the last change, in seconds


def test_busy_page_keeps_the_group_waiting_even_after_a_long_quiet_stretch():
    result = _wait_scenarios()
    busy_long = result["busyLong"]
    assert busy_long["ok"] is True, busy_long
    assert busy_long["at"] >= 150 - 1, busy_long  # not at 30 s + 20 s quiet, while the page still generates


def test_a_busy_signal_that_never_clears_does_not_hang_forever():
    result = _wait_scenarios()
    stuck = result["stuck"]
    assert stuck["ok"] is True, stuck
    assert 300 - 1 <= stuck["at"] <= 330, stuck  # seconds


def test_no_audio_at_all_fails_with_a_clear_message():
    result = _wait_scenarios()
    nothing = result["nothing"]
    assert nothing["ok"] is False
    assert "законченное групповое аудио" in nothing["error"]


def test_stop_during_the_wait_is_respected_at_once():
    result = _wait_scenarios()
    stop = result["stop"]
    assert stop["ok"] is False and stop["stopped"] is True
    assert stop["at"] <= 10 + 1
