(() => {
  "use strict";

  const FRAME_MS = 20;
  const OUTPUT_SAMPLE_RATE = 24000;
  const CLEAR_PAUSE_SECONDS = 0.26;
  const MIN_PAUSE_SECONDS = 0.08;
  // Fallback tiers for newer TTS models whose scene breaks are shorter or quieter than the clear ones.
  // Every tier still has to place each boundary near its expected position (see boundaryCost).
  const FALLBACK_PAUSE_SECONDS = 0.14;

  function sceneWeight(text) {
    const value = String(text || "");
    let words = [];
    try { words = value.match(/[\p{L}\p{N}]+/gu) || []; }
    catch (_) { words = value.match(/[A-Za-z0-9А-Яа-яЁё]+/g) || []; }
    const punctuation = (value.match(/[.!?…,:;]/g) || []).length;
    return Math.max(1, words.length + Math.min(4, punctuation) * 0.08);
  }

  function expectedBoundaryTimes(duration, sceneTexts) {
    const count = sceneTexts.length;
    if (count <= 1) return [];
    const weights = sceneTexts.map(sceneWeight);
    const total = weights.reduce((sum, value) => sum + value, 0) || count;
    const pauseBudget = Math.min((count - 1) * 0.45, duration * 0.08);
    const speechDuration = Math.max(duration * 0.72, duration - pauseBudget);
    const pausePerBoundary = (duration - speechDuration) / (count - 1);
    let cumulative = 0;
    return weights.slice(0, -1).map((weight, index) => {
      cumulative += weight;
      return speechDuration * cumulative / total + pausePerBoundary * (index + 1);
    });
  }

  function boundaryCost(candidate, target, expectedSceneDuration) {
    const deviation = Math.abs(candidate.center - target);
    const scale = Math.max(1.7, Math.min(8, expectedSceneDuration * 0.32));
    if (deviation > Math.max(8, scale * 2.8)) return Infinity;
    return (deviation / scale) ** 2 - Math.min(candidate.duration, 1.2) * 0.16;
  }

  function chooseBoundaryCandidates(duration, sceneTexts, candidates) {
    const boundaryTargets = expectedBoundaryTimes(duration, sceneTexts);
    if (!boundaryTargets.length) return { boundaries: [], quality: "single" };
    const usable = (candidates || []).filter(candidate =>
      Number.isFinite(candidate.center) && Number.isFinite(candidate.duration) &&
      candidate.center > 0.12 && candidate.center < duration - 0.12 && candidate.duration >= MIN_PAUSE_SECONDS
    ).sort((a, b) => a.center - b.center);
    const boundaryCount = boundaryTargets.length;
    if (usable.length < boundaryCount) return null;

    const weights = sceneTexts.map(sceneWeight);
    const weightTotal = weights.reduce((sum, value) => sum + value, 0) || weights.length;
    const sceneDurations = weights.map(value => duration * value / weightTotal);
    let previous = usable.map((candidate, index) => {
      const cost = boundaryCost(candidate, boundaryTargets[0], sceneDurations[0]);
      return Number.isFinite(cost) ? { cost, path: [index] } : null;
    });

    for (let boundaryIndex = 1; boundaryIndex < boundaryCount; boundaryIndex += 1) {
      const next = Array(usable.length).fill(null);
      const minimumSeparation = Math.max(0.38, Math.min(1.4, sceneDurations[boundaryIndex] * 0.24));
      for (let candidateIndex = 0; candidateIndex < usable.length; candidateIndex += 1) {
        const localCost = boundaryCost(usable[candidateIndex], boundaryTargets[boundaryIndex], sceneDurations[boundaryIndex]);
        if (!Number.isFinite(localCost)) continue;
        let best = null;
        for (let previousIndex = 0; previousIndex < candidateIndex; previousIndex += 1) {
          const state = previous[previousIndex];
          if (!state || usable[candidateIndex].center - usable[previousIndex].center < minimumSeparation) continue;
          const cost = state.cost + localCost;
          if (!best || cost < best.cost) best = { cost, path: [...state.path, candidateIndex] };
        }
        next[candidateIndex] = best;
      }
      previous = next;
    }
    const best = previous.filter(Boolean).sort((a, b) => a.cost - b.cost)[0];
    if (!best) return null;
    const chosen = best.path.map(index => usable[index]);
    return {
      boundaries: chosen.map(candidate => candidate.center),
      pauses: chosen.map(candidate => candidate.duration),
      quality: chosen.every(candidate => candidate.duration >= CLEAR_PAUSE_SECONDS) ? "clear" : "approximate"
    };
  }

  // Last resort for voices that speak without clear pauses: the quietest moments of the group audio.
  // They are only used where chooseBoundaryCandidates puts them near the expected scene boundaries,
  // and the result is marked approximate. The score is stored in `duration` so deeper dips are preferred.
  function valleyCandidates(audioBuffer) {
    const sampleRate = audioBuffer.sampleRate;
    const frameSize = Math.max(1, Math.round(sampleRate * FRAME_MS / 1000));
    const channels = [];
    for (let channel = 0; channel < audioBuffer.numberOfChannels; channel += 1) channels.push(audioBuffer.getChannelData(channel));
    const frameCount = Math.ceil(audioBuffer.length / frameSize);
    const raw = new Float32Array(frameCount);
    for (let frame = 0; frame < frameCount; frame += 1) {
      const start = frame * frameSize;
      const end = Math.min(audioBuffer.length, start + frameSize);
      let energy = 0;
      let sampleCount = 0;
      for (const channel of channels) {
        for (let index = start; index < end; index += 1) {
          energy += channel[index] * channel[index];
          sampleCount += 1;
        }
      }
      raw[frame] = sampleCount ? Math.sqrt(energy / sampleCount) : 0;
    }
    // Smooth over three frames (60 ms) so a single click does not look like a pause.
    const levels = new Float32Array(frameCount);
    for (let frame = 0; frame < frameCount; frame += 1) {
      let sum = 0;
      let count = 0;
      for (let k = frame - 1; k <= frame + 1; k += 1) {
        if (k >= 0 && k < frameCount) { sum += raw[k]; count += 1; }
      }
      levels[frame] = sum / count;
    }
    const typical = percentile(Array.from(levels).sort((a, b) => a - b), 0.5);
    if (!(typical > 0)) return [];
    const result = [];
    for (let frame = 2; frame < frameCount - 2; frame += 1) {
      const value = levels[frame];
      if (value > 0.45 * typical) continue;
      if (!(value <= levels[frame - 1] && value <= levels[frame + 1] && value <= levels[frame - 2] && value <= levels[frame + 2])) continue;
      const depth = Math.max(0, Math.min(1, 1 - value / typical));
      const center = frame * FRAME_MS / 1000;
      result.push({ start: center - 0.03, end: center + 0.03, center, duration: 0.08 + depth * 0.17 });
    }
    return result;
  }

  function percentile(sorted, fraction) {
    if (!sorted.length) return 0;
    return sorted[Math.max(0, Math.min(sorted.length - 1, Math.floor((sorted.length - 1) * fraction)))];
  }

  function silenceCandidates(audioBuffer, minimumPause, thresholdScale = 1) {
    const sampleRate = audioBuffer.sampleRate;
    const frameSize = Math.max(1, Math.round(sampleRate * FRAME_MS / 1000));
    const channels = [];
    for (let channel = 0; channel < audioBuffer.numberOfChannels; channel += 1) channels.push(audioBuffer.getChannelData(channel));
    const frameCount = Math.ceil(audioBuffer.length / frameSize);
    const levels = new Float32Array(frameCount);
    for (let frame = 0; frame < frameCount; frame += 1) {
      const start = frame * frameSize;
      const end = Math.min(audioBuffer.length, start + frameSize);
      let energy = 0;
      let sampleCount = 0;
      for (const channel of channels) {
        for (let index = start; index < end; index += 1) {
          const value = channel[index];
          energy += value * value;
          sampleCount += 1;
        }
      }
      levels[frame] = sampleCount ? Math.sqrt(energy / sampleCount) : 0;
    }
    const sorted = Array.from(levels).sort((a, b) => a - b);
    const p10 = percentile(sorted, 0.10);
    const p95 = percentile(sorted, 0.95);
    const threshold = Math.max(0.0008, Math.min(0.012, Math.max(p10 * 2.2, p95 * 0.006))) * thresholdScale;
    const result = [];
    let startFrame = -1;
    for (let frame = 0; frame <= levels.length; frame += 1) {
      const silent = frame < levels.length && levels[frame] <= threshold;
      if (silent && startFrame < 0) startFrame = frame;
      if ((!silent || frame === levels.length) && startFrame >= 0) {
        const start = startFrame * FRAME_MS / 1000;
        const end = Math.min(audioBuffer.duration, frame * FRAME_MS / 1000);
        const pause = end - start;
        if (pause >= minimumPause && start > 0.08 && end < audioBuffer.duration - 0.08) {
          result.push({ start, end, center: (start + end) / 2, duration: pause });
        }
        startFrame = -1;
      }
    }
    return result;
  }

  function encodePcmWav(audioBuffer, startSeconds, endSeconds) {
    const inputRate = audioBuffer.sampleRate;
    const startFrame = Math.max(0, Math.min(audioBuffer.length, Math.floor(startSeconds * inputRate)));
    const endFrame = Math.max(startFrame + 1, Math.min(audioBuffer.length, Math.ceil(endSeconds * inputRate)));
    const outputLength = Math.max(1, Math.round((endFrame - startFrame) * OUTPUT_SAMPLE_RATE / inputRate));
    const channelData = [];
    for (let channel = 0; channel < audioBuffer.numberOfChannels; channel += 1) channelData.push(audioBuffer.getChannelData(channel));
    const dataBytes = outputLength * 2;
    const bytes = new Uint8Array(44 + dataBytes);
    const view = new DataView(bytes.buffer);
    const writeText = (offset, text) => { for (let index = 0; index < text.length; index += 1) view.setUint8(offset + index, text.charCodeAt(index)); };
    writeText(0, "RIFF"); view.setUint32(4, 36 + dataBytes, true); writeText(8, "WAVE");
    writeText(12, "fmt "); view.setUint32(16, 16, true); view.setUint16(20, 1, true);
    view.setUint16(22, 1, true); view.setUint32(24, OUTPUT_SAMPLE_RATE, true); view.setUint32(28, OUTPUT_SAMPLE_RATE * 2, true);
    view.setUint16(32, 2, true); view.setUint16(34, 16, true); writeText(36, "data"); view.setUint32(40, dataBytes, true);
    for (let outputIndex = 0; outputIndex < outputLength; outputIndex += 1) {
      const sourcePosition = startFrame + outputIndex * inputRate / OUTPUT_SAMPLE_RATE;
      const leftIndex = Math.min(endFrame - 1, Math.floor(sourcePosition));
      const rightIndex = Math.min(endFrame - 1, leftIndex + 1);
      const fraction = sourcePosition - leftIndex;
      let sample = 0;
      for (const channel of channelData) {
        sample += channel[leftIndex] * (1 - fraction) + channel[rightIndex] * fraction;
      }
      sample /= channelData.length || 1;
      sample = Math.max(-1, Math.min(1, sample));
      const pcm = sample < 0 ? Math.round(sample * 32768) : Math.round(sample * 32767);
      view.setInt16(44 + outputIndex * 2, pcm, true);
    }
    return bytes;
  }

  function base64FromBytes(bytes) {
    let binary = "";
    const chunk = 0x8000;
    for (let offset = 0; offset < bytes.length; offset += chunk) {
      binary += String.fromCharCode(...bytes.subarray(offset, offset + chunk));
    }
    return btoa(binary);
  }

  function bytesFromBase64(value) {
    const binary = atob(String(value || ""));
    const bytes = new Uint8Array(binary.length);
    const chunk = 0x8000;
    for (let offset = 0; offset < binary.length; offset += chunk) {
      const end = Math.min(binary.length, offset + chunk);
      for (let index = offset; index < end; index += 1) bytes[index] = binary.charCodeAt(index);
    }
    return bytes;
  }

  async function splitAudio(audio, scenes) {
    if (!audio?.audio_base64 || !Array.isArray(scenes) || !scenes.length) throw new Error("Нет сгруппированного аудио или списка сцен для разделения.");
    const bytes = bytesFromBase64(audio.audio_base64);
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (!AudioContextClass) throw new Error("Браузер не поддерживает безопасное декодирование аудио для разделения по сценам.");
    const context = new AudioContextClass();
    let decoded;
    try { decoded = await context.decodeAudioData(bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength)); }
    finally { try { await context.close(); } catch (_) {} }
    if (!decoded || !Number.isFinite(decoded.duration) || decoded.duration <= 0) throw new Error("Не удалось определить длительность сгруппированного TTS-аудио.");

    let boundaries = [];
    let quality = "single";
    if (scenes.length > 1) {
      const sceneTexts = scenes.map(scene => String(scene.narration || ""));
      // Only clear pauses are trusted. Shorter or ambiguous gaps are not used because a
      // wrong cut would attach one scene's speech to another scene's file.
      const tiers = [
        { minimumPause: CLEAR_PAUSE_SECONDS, thresholdScale: 1 },
        { minimumPause: FALLBACK_PAUSE_SECONDS, thresholdScale: 1 },
        { minimumPause: FALLBACK_PAUSE_SECONDS, thresholdScale: 3 }
      ];
      let selected = null;
      for (const tier of tiers) {
        const found = chooseBoundaryCandidates(
          decoded.duration, sceneTexts, silenceCandidates(decoded, tier.minimumPause, tier.thresholdScale)
        );
        if (found && found.boundaries.length === scenes.length - 1) { selected = found; break; }
      }
      if (!selected) {
        // No clear pauses anywhere: try the quietest moments near the expected boundaries, marked approximate.
        const found = chooseBoundaryCandidates(decoded.duration, sceneTexts, valleyCandidates(decoded));
        if (found && found.boundaries.length === scenes.length - 1) selected = { ...found, quality: "approximate" };
      }
      if (!selected) {
        throw new Error(`Не удалось надёжно найти ${scenes.length - 1} пауз для разделения группы из ${scenes.length} сцен. Ничего не сохранено; группа удержана для проверки.`);
      }
      quality = selected.quality === "clear" ? "clear" : "approximate";
      boundaries = selected.boundaries;
    }

    const cutPoints = [0, ...boundaries, decoded.duration];
    const output = [];
    for (let index = 0; index < scenes.length; index += 1) {
      const start = cutPoints[index];
      const end = cutPoints[index + 1];
      const minimumScene = quality === "clear" ? 0.28 : Math.max(0.5, 0.3 * decoded.duration / scenes.length);
      if (end - start < minimumScene) throw new Error(`Автоматическая граница сцены ${String(scenes[index].number).padStart(3, "0")} слишком короткая; ничего не сохранено.`);
      const wav = encodePcmWav(decoded, start, end);
      output.push({
        number: Number(scenes[index].number),
        start_sec: Number(start.toFixed(3)),
        end_sec: Number(end.toFixed(3)),
        duration_sec: Number((end - start).toFixed(3)),
        audio_base64: base64FromBytes(wav),
        mime: "audio/wav",
        ext: "wav"
      });
    }
    return { segments: output, split_quality: quality, source_duration_sec: Number(decoded.duration.toFixed(3)) };
  }

  // A group can take minutes to generate, and newer models stream the audio while they write it.
  // The file is final only when the media has stopped changing AND the page shows no generation activity.
  // The page's own "busy" signal decides, not a fixed timer: a gap of several seconds in the stream is normal.
  // Fallbacks keep the wait from hanging: a quiet file with no busy signal is taken after FINISH_QUIET_MS,
  // and a busy signal that never clears is ignored after BUSY_STUCK_MS of an unchanged file.
  const FINISH_QUIET_MS = 20000;
  const BUSY_STUCK_MS = 300000;

  async function waitForFinished({
    readTop, isBusy, checkStep, sleep, now = Date.now, timeoutMs, pollMs = 700, onWaiting = () => {},
    quietMs = FINISH_QUIET_MS, busyStuckMs = BUSY_STUCK_MS
  }) {
    const deadline = now() + timeoutMs;
    let watched = null;
    while (now() < deadline) {
      await checkStep();
      await sleep(pollMs);
      const top = readTop();
      if (!top) { watched = null; continue; }
      // While the model writes, the source, duration or readiness keeps changing: restart the quiet timer.
      const key = `${top.src}|${top.duration}|${top.readyState}`;
      if (!watched || watched.key !== key) {
        watched = { key, since: now() };
        onWaiting();
        continue;
      }
      const quiet = now() - watched.since;
      const busy = Boolean(isBusy());
      if (quiet < quietMs) continue;
      if (busy && quiet < busyStuckMs) continue;
      return top;
    }
    throw new Error("AI Studio не показала законченное групповое аудио за отведённое время. Запрос не отмечен готовым.");
  }

  globalThis.FlowBatchVoiceAudio = {
    splitAudio,
    chooseBoundaryCandidates,
    expectedBoundaryTimes,
    sceneWeight,
    _silenceCandidates: silenceCandidates,
    _encodePcmWav: encodePcmWav,
    waitForFinished,
    FINISH_QUIET_MS,
    BUSY_STUCK_MS
  };
})();
