// Runs the extension's splitAudio on synthetic group audio. Exit code 1 when a case fails.
const fs = require("fs");
const path = require("path");
const file = path.resolve(__dirname, "..", "..", "chrome_extension", "voice_audio.js");
const SR = 24000;

function wordCount(text) {
  return (text.match(/[\p{L}\p{N}]+/gu) || []).length;
}

function makeBuffer(speeches, gap) {
  const parts = [];
  let seed = 7;
  const rnd = () => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return (seed / 0x7fffffff) * 2 - 1; };
  speeches.forEach((seconds, index) => {
    const n = Math.round(seconds * SR);
    const arr = new Float32Array(n);
    for (let i = 0; i < n; i += 1) {
      const env = 0.5 + 0.5 * Math.sin(2 * Math.PI * 3.5 * i / SR) * Math.sin(2 * Math.PI * 0.4 * i / SR);
      arr[i] = 0.25 * env * (0.6 * rnd() + 0.4 * Math.sin(2 * Math.PI * 180 * i / SR));
    }
    parts.push(arr);
    if (index < speeches.length - 1 && gap > 0) {
      const g = Math.round(gap * SR);
      const silent = new Float32Array(g);
      for (let i = 0; i < g; i += 1) silent[i] = 0.0004 * rnd();
      parts.push(silent);
    }
  });
  const total = parts.reduce((sum, part) => sum + part.length, 0);
  const data = new Float32Array(total);
  let offset = 0;
  for (const part of parts) { data.set(part, offset); offset += part.length; }
  return { sampleRate: SR, numberOfChannels: 1, length: total, duration: total / SR, getChannelData: () => data };
}

function loadModule(buffer) {
  global.window = { AudioContext: class { async decodeAudioData() { return buffer; } async close() {} } };
  delete global.FlowBatchVoiceAudio;
  (0, eval)(fs.readFileSync(file, "utf8"));
  return global.FlowBatchVoiceAudio;
}

async function split(speeches, gap, texts) {
  const mod = loadModule(makeBuffer(speeches, gap));
  const scenes = texts.map((text, index) => ({ number: index + 1, narration: text }));
  return mod.splitAudio({ audio_base64: Buffer.from("RIFF0000WAVE").toString("base64") }, scenes);
}

const texts = [
  "Дом стоит на берегу реки, и каждое утро туман поднимается над водой.",
  "Старый мост соединяет два берега, и люди переходят его пешком.",
  "Вечером в окнах зажигается свет, и город становится тихим.",
  "Лодки возвращаются к причалу, когда солнце садится за холмы.",
  "Ночью слышно только шум воды, и звёзды отражаются в реке."
];
const speeches = texts.map(text => wordCount(text) * 0.42);
const trueBoundaries = speeches.slice(0, -1).reduce((acc, value, index) => [...acc, (acc[index - 1] || 0) + value], []);
const failures = [];

function expectClose(label, result, boundaryGapSec, tolerance) {
  const cuts = result.segments.slice(0, -1).reduce((acc, segment, index) => [...acc, (acc[index - 1] || 0) + segment.duration_sec], []);
  const extra = boundaryGapSec;  // each gap is centred on its boundary in the synthetic audio
  cuts.forEach((cut, index) => {
    const truth = trueBoundaries[index] + extra * (index + 0.5);
    if (Math.abs(cut - truth) > tolerance) failures.push(`${label}: граница ${index + 1} в ${cut.toFixed(2)} с, ожидалось ${truth.toFixed(2)} с`);
  });
}

(async () => {
  const clear = await split(speeches, 0.5, texts);
  if (clear.split_quality !== "clear") failures.push(`clear pauses: quality ${clear.split_quality}, expected clear`);
  expectClose("clear pauses", clear, 0.5, 0.15);

  for (const [label, gap] of [["no pauses", 0.01], ["short breaths", 0.12]]) {
    try {
      const result = await split(speeches, gap, texts);
      if (result.split_quality !== "approximate") failures.push(`${label}: quality ${result.split_quality}, expected approximate`);
      expectClose(label, result, gap, 0.6);
    } catch (error) {
      failures.push(`${label}: ${error.message.slice(0, 160)}`);
    }
  }
  if (failures.length) { console.error(failures.join("\n")); process.exit(1); }
  console.log("voice split checks passed");
})();
