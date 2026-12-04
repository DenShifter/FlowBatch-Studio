from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SPLITTER = PROJECT_ROOT / "chrome_extension" / "voice_audio.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const path = process.argv[1];

const SAMPLE_RATE = 24000;

function makeBuffer(pattern) {
  const totalSeconds = pattern.reduce((sum, item) => sum + item.seconds, 0);
  const length = Math.round(totalSeconds * SAMPLE_RATE);
  const data = new Float32Array(length);
  let cursor = 0;
  for (const item of pattern) {
    const frames = Math.round(item.seconds * SAMPLE_RATE);
    for (let index = 0; index < frames; index += 1) {
      data[cursor + index] = item.level === 0 ? 0 : Math.sin((cursor + index) / 12) * item.level;
    }
    cursor += frames;
  }
  return { sampleRate: SAMPLE_RATE, length, duration: totalSeconds, numberOfChannels: 1, getChannelData: () => data };
}

const context = {
  console,
  btoa,
  atob,
  DataView,
  Uint8Array,
  Float32Array,
  Math,
  Number,
  String,
  Array,
  Boolean,
  window: {},
  globalThis: {}
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(path, "utf8"), context);
const api = context.globalThis.FlowBatchVoiceAudio ?? context.window.FlowBatchVoiceAudio;

async function run(pattern, scenes) {
  const buffer = makeBuffer(pattern);
  context.window.AudioContext = function AudioContext() {
    return { decodeAudioData: async () => buffer, close: async () => {} };
  };
  return api.splitAudio({ audio_base64: btoa("placeholder") }, scenes);
}

(async () => {
  const scenes = [
    { number: 1, narration: "The first scene has a short opening narration line." },
    { number: 2, narration: "The second scene narration is a little longer than the opening line here." },
    { number: 3, narration: "A third closing line." }
  ];
  const pattern = [
    { seconds: 1.0, level: 0.05 },
    { seconds: 0.4, level: 0 },
    { seconds: 1.0, level: 0.05 },
    { seconds: 1.6, level: 0.05 },
    { seconds: 0.5, level: 0 },
    { seconds: 1.0, level: 0.05 },
    { seconds: 1.0, level: 0.05 },
    { seconds: 0.45, level: 0 },
    { seconds: 1.0, level: 0.05 }
  ];
  const result = await run(pattern, scenes);
  const flattened = await run([{ seconds: 12, level: 0.05 }], scenes).then(
    () => "resolved",
    error => error.message
  );
  process.stdout.write(JSON.stringify({
    quality: result.split_quality,
    source_duration: result.source_duration_sec,
    segments: result.segments.map(segment => ({
      number: segment.number,
      duration: segment.duration_sec,
      magic: atob(segment.audio_base64).slice(0, 4),
      bytes: atob(segment.audio_base64).length
    })),
    flat: flattened
  }));
})().catch(error => {
  process.stdout.write(JSON.stringify({ error: String(error && error.message || error) }));
  process.exitCode = 1;
});
"""


def _run_harness() -> dict:
    completed = subprocess.run(
        ["node", "-e", HARNESS, str(SPLITTER)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_splitter_outputs_one_numbered_wav_per_scene_at_detected_pauses():
    payload = _run_harness()
    assert "error" not in payload, payload
    assert payload["quality"] == "clear"
    assert [segment["number"] for segment in payload["segments"]] == [1, 2, 3]
    assert all(segment["magic"] == "RIFF" for segment in payload["segments"])
    assert all(segment["bytes"] > 44 for segment in payload["segments"])
    durations = [segment["duration"] for segment in payload["segments"]]
    assert all(duration > 0.5 for duration in durations)
    assert abs(sum(durations) - payload["source_duration"]) < 0.1
    # Every cut must land inside one of the injected silences (centres 1.2 s, 4.25 s, 6.725 s).
    cuts = [durations[0], durations[0] + durations[1]]
    injected_pause_centres = [1.2, 4.25, 6.725]
    for cut in cuts:
        assert min(abs(cut - centre) for centre in injected_pause_centres) < 0.1, cut


def test_splitter_refuses_audio_without_reliable_pauses():
    payload = _run_harness()
    assert "Не удалось надёжно найти" in payload["flat"]
