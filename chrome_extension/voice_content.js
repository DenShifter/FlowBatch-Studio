(() => {
  if (window.__flowBatchVoiceLoaded) return;
  window.__flowBatchVoiceLoaded = true;

  const DEFAULT_MODEL_ID = "gemini-2.5-pro-preview-tts";
  // Newer models (3.x, 3.8) stream the audio while they write it; the helper in voice_audio.js waits for the final file.
  const GROUP_WAIT_MS = 20 * 60 * 1000;
  const MODEL_LABELS = {
    "gemini-3.8-flash-tts": "Gemini 3.8 Flash TTS",
    "gemini-3.8-flash-lite-tts": "Gemini 3.8 Flash-Lite TTS",
    "gemini-3.1-flash-tts-preview": "Gemini 3.1 Flash TTS Preview",
    "gemini-2.5-pro-preview-tts": "Gemini 2.5 Pro Preview TTS",
    "gemini-2.5-flash-preview-tts": "Gemini 2.5 Flash Preview TTS"
  };
  const MODEL_LABEL_PATTERNS = {
    "gemini-3.8-flash-tts": /gemini\s*3\.8\s*flash\s*tts/i,
    "gemini-3.8-flash-lite-tts": /gemini\s*3\.8\s*flash[-\s]*lite\s*tts/i,
    "gemini-3.1-flash-tts-preview": /gemini\s*3\.1\s*flash\s*tts/i,
    "gemini-2.5-pro-preview-tts": /gemini\s*2\.5\s*pro.*tts/i,
    "gemini-2.5-flash-preview-tts": /gemini\s*2\.5\s*flash.*tts/i
  };
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const host = document.createElement("div");
  host.id = "flowbatch-ai-studio-voice";
  host.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:2147483647";
  const root = host.attachShadow({ mode: "open" });
  root.innerHTML = `
    <style>
      *{box-sizing:border-box;font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
      .card{width:310px;max-width:calc(100vw - 24px);border:1px solid #303944;border-radius:15px;background:#10141bef;color:#eef2f7;box-shadow:0 18px 60px #0009;overflow:hidden;backdrop-filter:blur(14px)}
      .head{display:flex;align-items:center;gap:9px;padding:11px 13px;background:linear-gradient(120deg,#211a2c,#141920);border-bottom:1px solid #28313c;cursor:move;user-select:none;touch-action:none}
      .mark{width:24px;height:24px;display:grid;place-items:center;border-radius:8px;background:#c0f66a;color:#17210e;font-size:14px;font-weight:900}
      .title{font-size:11px;font-weight:760;flex:1}.led{width:7px;height:7px;border-radius:50%;background:#687383}.led.on{background:#94e583;box-shadow:0 0 9px #94e58380}
      .fold{border:0;background:transparent;color:#99a4b1;font-size:16px;cursor:pointer}
      .body{padding:12px 13px}.status{font-size:12px;font-weight:700;line-height:1.45;color:#e9f1dd}.detail{font-size:10px;line-height:1.5;color:#929eac;margin-top:5px;overflow-wrap:anywhere}
      .meter{display:flex;gap:11px;margin-top:10px;padding:8px 9px;border:1px solid #242d38;border-radius:9px;background:#151a22;color:#aeb8c5;font-size:10px}.meter b{color:#dce7c8}.meter.timer{margin-top:7px;color:#9aa6b4}.meter.timer b{color:#c0f66a}
      .scene{margin-top:8px;font-size:10px;color:#b8c6a6;min-height:13px}.buttons{display:flex;gap:7px;flex-wrap:wrap;margin-top:10px}button.action{border:1px solid #3b4652;background:#1b222b;color:#d7e7be;border-radius:8px;padding:7px 9px;font-size:10px;font-weight:720;cursor:pointer}button.action.primary{background:#293719;border-color:#4e6736}button.action.warn{color:#f3c39a}button.action:disabled{opacity:.45;cursor:not-allowed}.foot{margin-top:9px;padding-top:8px;border-top:1px solid #252d37;color:#687483;font-size:9px;line-height:1.4}
      .card.collapsed .body{display:none}.card.collapsed{width:auto;min-width:205px}
    </style>
    <div class="card" id="card"><div class="head" id="head"><span class="mark">V</span><span class="title">FlowBatch · AI Studio</span><span class="led" id="led"></span><button class="fold" id="fold" title="Свернуть">−</button></div>
    <div class="body"><div class="status" id="status">Подключаюсь к очереди озвучки…</div><div class="detail" id="detail">Настройки TTS берутся из FlowBatch; Start и Stop доступны здесь.</div>
    <div class="meter"><span>Готово: <b id="done">0</b></span><span>В очереди: <b id="pending">0</b></span></div><div class="meter timer" id="timerRow"><span>Время: <b id="timerClock">00:00:00</b></span><span>Среднее: <b id="timerAvg">—</b></span><span>≈ осталось: <b id="timerEta">—</b></span></div><div class="scene" id="scene"></div>
    <div class="buttons"><button class="action primary" id="voiceStart">Показать план и запустить</button><button class="action warn" id="voiceStop" hidden>Остановить очередь</button><button class="action primary" id="voiceContinue" hidden>Продолжить</button><button class="action warn" id="voiceRetry" hidden>Повторить группу</button></div>
    <div class="foot">Один видимый запрос на группу сцен. Аудио автоматически разделяется по паузам и сохраняется отдельным WAV для каждой сцены; сомнительное разделение удерживается для проверки.</div></div></div>`;
  document.documentElement.appendChild(host);
  const $ = id => root.getElementById(id);
  const startButton = $("voiceStart");
  const stopButton = $("voiceStop");
  const retryHeldButton = $("voiceRetry");
  const continueHeldButton = $("voiceContinue");
  let processing = false;
  let polling = false;
  let held = null;
  let latestStatus = null;
  let syncedSettings = null;

  $("fold").addEventListener("click", () => {
    const card = $("card");
    card.classList.toggle("collapsed");
    $("fold").textContent = card.classList.contains("collapsed") ? "+" : "−";
  });

  const POSITION_KEY = "flowbatchVoicePanelPosition";
  try {
    chrome.storage.local.get(POSITION_KEY, stored => {
      const pos = stored?.[POSITION_KEY];
      if (Number.isFinite(pos?.left) && Number.isFinite(pos?.top)) {
        host.style.left = `${Math.max(4, Math.min(window.innerWidth - 210, pos.left))}px`;
        host.style.top = `${Math.max(4, Math.min(window.innerHeight - 100, pos.top))}px`;
        host.style.right = "auto";
        host.style.bottom = "auto";
      }
    });
  } catch (_) {}
  let drag = null;
  $("head").addEventListener("pointerdown", event => {
    if (event.target.closest("button") || event.button !== 0) return;
    const rect = host.getBoundingClientRect();
    drag = { id: event.pointerId, dx: event.clientX - rect.left, dy: event.clientY - rect.top };
    host.style.left = `${rect.left}px`; host.style.top = `${rect.top}px`; host.style.right = "auto"; host.style.bottom = "auto";
    try { event.currentTarget.setPointerCapture(event.pointerId); } catch (_) {}
    event.preventDefault();
  });
  window.addEventListener("pointermove", event => {
    if (!drag || event.pointerId !== drag.id) return;
    const rect = host.getBoundingClientRect();
    const left = Math.max(4, Math.min(window.innerWidth - rect.width - 4, event.clientX - drag.dx));
    const top = Math.max(4, Math.min(window.innerHeight - rect.height - 4, event.clientY - drag.dy));
    host.style.left = `${left}px`; host.style.top = `${top}px`;
  }, true);
  window.addEventListener("pointerup", event => {
    if (!drag || event.pointerId !== drag.id) return;
    drag = null;
    try { chrome.storage.local.set({ [POSITION_KEY]: { left: host.getBoundingClientRect().left, top: host.getBoundingClientRect().top } }); } catch (_) {}
  }, true);

  function show(text, detail = "") {
    $("status").textContent = text;
    if (detail) $("detail").textContent = detail;
  }

  function send(type, result) {
    return new Promise((resolve, reject) => {
      chrome.runtime.sendMessage({ type, result }, response => {
        const error = chrome.runtime.lastError;
        if (error) return reject(new Error(error.message));
        if (!response?.ok) return reject(new Error(response?.error || "Не удалось связаться с FlowBatch."));
        resolve(response.data);
      });
    });
  }

  function isVisible(element) {
    if (!element || !element.isConnected) return false;
    const style = getComputedStyle(element);
    const rect = element.getBoundingClientRect();
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity) !== 0 && rect.width > 0 && rect.height > 0;
  }

  function deepAll(selector, scope = document, out = []) {
    try { out.push(...scope.querySelectorAll(selector)); } catch (_) {}
    let nodes = [];
    try { nodes = [...scope.querySelectorAll("*")]; } catch (_) {}
    for (const node of nodes) if (node.shadowRoot) deepAll(selector, node.shadowRoot, out);
    return [...new Set(out)];
  }

  function label(element) {
    return [element?.getAttribute?.("aria-label"), element?.getAttribute?.("placeholder"), element?.getAttribute?.("title"), element?.getAttribute?.("data-testid"), element?.innerText, element?.textContent]
      .filter(Boolean).join(" ").replace(/\s+/g, " ").trim().toLowerCase();
  }

  function rectsOverlap(a, b, gap = 0) {
    return a.left < b.right + gap && a.right + gap > b.left && a.top < b.bottom + gap && a.bottom + gap > b.top;
  }

  function movePanelAwayFrom(element) {
    const panel = host.getBoundingClientRect();
    const target = element.getBoundingClientRect();
    if (!rectsOverlap(panel, target, 4)) return false;
    const blockers = [target, ...editableFields().map(field => field.getBoundingClientRect())];
    const width = panel.width;
    const height = panel.height;
    const right = Math.max(4, window.innerWidth - width - 8);
    const bottom = Math.max(4, window.innerHeight - height - 8);
    const spots = [
      { left: 8, top: bottom },
      { left: 8, top: 8 },
      { left: right, top: 8 },
      { left: right, top: bottom }
    ];
    const spot = spots.find(candidate => {
      const rect = { left: candidate.left, top: candidate.top, right: candidate.left + width, bottom: candidate.top + height };
      return blockers.every(blocker => !rectsOverlap(rect, blocker, 8));
    });
    if (!spot) return false;
    host.style.left = `${spot.left}px`;
    host.style.top = `${spot.top}px`;
    host.style.right = "auto";
    host.style.bottom = "auto";
    try { chrome.storage.local.set({ [POSITION_KEY]: spot }); } catch (_) {}
    return true;
  }

  async function clickAiStudioElement(element) {
    if (!element?.isConnected || !isVisible(element)) throw new Error("Элемент AI Studio обновился или не виден.");
    element.scrollIntoView({ block: "center", inline: "center" });
    await sleep(80);
    movePanelAwayFrom(element);
    await sleep(30);
    const rect = element.getBoundingClientRect();
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    const hit = document.elementFromPoint(x, y);
    if (!hit || (hit !== element && !element.contains(hit))) throw new Error("Центр элемента AI Studio перекрыт; клик отменён.");
    const response = await new Promise((resolve, reject) => {
      chrome.runtime.sendMessage({ type: "FLOWBATCH_TTS_TRUSTED_CLICK", x, y }, result => {
        const error = chrome.runtime.lastError;
        if (error) return reject(new Error(error.message));
        resolve(result || { ok: false, dispatched: false, error: "Фоновый обработчик расширения не ответил." });
      });
    });
    if (response?.ok) return response;
    if (response?.dispatched) throw new Error(`Клик мог дойти до AI Studio, но ответ неоднозначен: ${response.error || "неизвестная ошибка"}. Повторный клик не отправлен.`);
    // A DOM click is safe only when Chrome confirms it sent no mouse press.
    element.click();
    return { ok: true, method: "DOM click fallback", fallbackReason: response?.error || "debugger unavailable" };
  }

  function editableFields() {
    const selector = 'textarea,input:not([type]),input[type="text"],[contenteditable="true"],[role="textbox"]';
    return deepAll(selector).filter(element => isVisible(element) && !element.disabled && !element.readOnly && !host.contains(element));
  }

  function ownFieldMeta(element) {
    const attrs = ["placeholder", "aria-label", "data-placeholder", "data-testid", "name", "id", "title"]
      .map(name => element.getAttribute(name)).filter(Boolean);
    try { attrs.push(...[...(element.labels || [])].map(label => label.innerText || label.textContent || "")); } catch (_) {}
    const id = element.id;
    if (id) {
      const linked = deepAll("label").find(node => node.htmlFor === id);
      if (linked) attrs.push(linked.innerText || linked.textContent || "");
    }
    const containing = element.closest("label");
    if (containing) attrs.push(containing.innerText || containing.textContent || "");
    return attrs.join(" ").replace(/\s+/g, " ").trim().toLowerCase();
  }

  let fieldCaptionsCacheAt = 0;
  let fieldCaptionsCache = [];

  function fieldCaptionCandidates() {
    const cacheAge = Date.now() - fieldCaptionsCacheAt;
    if (cacheAge < (fieldCaptionsCache.length ? 5000 : 500) && fieldCaptionsCache.every(node => node.isConnected)) return fieldCaptionsCache;
    fieldCaptionsCache = deepAll("label,[role=label],span,p,div").filter(node => {
      if (node.tagName === "DIV" && node.children.length) return false;
      const text = (node.textContent || "").replace(/\s+/g, " ").trim().toLowerCase();
      return (text === "scene" || text === "sample context") && isVisible(node);
    });
    fieldCaptionsCacheAt = Date.now();
    return fieldCaptionsCache;
  }

  function nearestFieldCaption(element, captions = fieldCaptionCandidates()) {
    const rect = element.getBoundingClientRect();
    // Other editable fields: a caption above another field labels that field, not this one.
    const otherBoxes = editableFields().filter(other => other !== element).map(other => other.getBoundingClientRect());
    const candidates = captions.map(node => ({ node, text: (node.textContent || "").replace(/\s+/g, " ").trim().toLowerCase(), rect: node.getBoundingClientRect() }))
      .filter(item => item.rect.bottom <= rect.top + 8 && rect.top - item.rect.bottom < 72 && Math.abs(item.rect.left - rect.left) < 100)
      .filter(item => !otherBoxes.some(box => box.top >= item.rect.bottom - 2 && box.top < rect.top - 2))
      .sort((a, b) => (rect.top - a.rect.bottom) - (rect.top - b.rect.bottom) || a.rect.width * a.rect.height - b.rect.width * b.rect.height);
    return candidates[0]?.text || "";
  }

  function findSceneInput() {
    const fields = editableFields().filter(element => element.matches('textarea,input:not([type]),input[type="text"]'));
    const captions = fieldCaptionCandidates();
    const ranked = fields.map(element => {
      const meta = ownFieldMeta(element);
      const caption = nearestFieldCaption(element, captions);
      const rect = element.getBoundingClientRect();
      let score = 0;
      if (/sample context/.test(meta) || caption === "sample context") score -= 200;
      if (/^scene$|\bscene\b/.test(meta)) score += 100;
      if (caption === "scene") score += 120;
      if (/bustling street|describe (?:the )?scene|scene description/i.test(meta)) score += 60;
      if (element.matches("input")) score += 8;
      score += Math.min(rect.width / 120, 8);
      return { element, score };
    }).sort((a, b) => b.score - a.score);
    return ranked[0]?.score >= 30 ? ranked[0].element : null;
  }

  function findSpeechInput() {
    const sceneField = findSceneInput();
    const fields = editableFields().filter(element => element !== sceneField);
    const captions = fieldCaptionCandidates();
    const ranked = fields.map(element => {
      const meta = ownFieldMeta(element);
      const caption = nearestFieldCaption(element, captions);
      const rect = element.getBoundingClientRect();
      let score = 0;
      if (/scene|sample context/.test(meta) || caption === "scene" || caption === "sample context") score -= 200;
      if (/text to (?:speak|speech)|speech text|transcript|narration|script|dialogue|enter (?:your )?text|type (?:your )?text|текст.*(?:реч|озвуч)|озвуч/i.test(meta)) score += 35;
      if (/voice|speaker|search|filter|chat|message|style instructions|context/i.test(meta) && !/speech|narration|script|dialogue/i.test(meta)) score -= 30;
      const currentText = readText(element).toLowerCase();
      if (/^narration\s*:/m.test(currentText) || /speaker\s*\d/.test(currentText)) score += 20;
      if (element.matches("textarea")) score += 8;
      if (element.isContentEditable || element.getAttribute("role") === "textbox") score += 15;
      score += Math.min(rect.width / 100, 10) + Math.min(rect.height / 30, 8);
      return { element, score };
    }).sort((a, b) => b.score - a.score);
    return ranked[0]?.score >= 18 ? ranked[0].element : null;
  }

  function readText(element) {
    return element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement
      ? element.value || ""
      : element.innerText || element.textContent || "";
  }

  function setText(element, text) {
    element.focus({ preventScroll: true });
    if (element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement) {
      const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(prototype, "value")?.set;
      if (setter) setter.call(element, text); else element.value = text;
      element.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
      element.dispatchEvent(new Event("change", { bubbles: true }));
      return;
    }
    try {
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(element);
      selection.removeAllRanges();
      selection.addRange(range);
      document.execCommand("insertText", false, text);
    } catch (_) {}
    if (readText(element).trim() !== text.trim()) {
      element.textContent = text;
      element.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
    }
  }

  async function findSceneInputReady() {
    const deadline = Date.now() + 25000;
    while (Date.now() < deadline) {
      const input = findSceneInput();
      if (input) return input;
      await sleep(400);
    }
    throw new Error("Не найдено поле «Scene» в Generate Speech в AI Studio.");
  }

  async function findOrCreateSpeechInput() {
    const deadline = Date.now() + 45000;
    let createDialogClickAttempted = false;
    while (Date.now() < deadline) {
      const input = findSpeechInput();
      if (input) return input;
      if (!createDialogClickAttempted) {
        const create = deepAll('button,[role="button"],[tabindex="0"]').filter(isVisible)
          .find(element => /create new dialog|new dialog|создать новый диалог|новый диалог/i.test(label(element)));
        if (create) {
          // Send one visible click only. If the response is uncertain, never click the CTA again automatically.
          createDialogClickAttempted = true;
          show("Открываю Generate Speech…", "Нажимаю видимую кнопку «Create new dialog» один раз и жду поле narration.");
          await clickAiStudioElement(create);
          await sleep(900);
        }
      }
      await sleep(500);
    }
    throw new Error(
      createDialogClickAttempted
        ? "Кнопка «Create new dialog» нажата один раз, но поле Generate Speech не появилось за 45 секунд. Повторный клик не отправлялся; проверьте страницу AI Studio."
        : "Не найдено поле текста или видимая кнопка «Create new dialog» в AI Studio. Откройте Generate Media → Speech generation."
    );
  }

  function speakerSettingsOpen() {
    return deepAll("input,textarea,[role=\"searchbox\"]").filter(isVisible)
      .some(field => /search voices|describe the voice persona|поиск голос/i.test(label(field)));
  }

  function speakerSettingsCloseButton() {
    return deepAll("button,[role=\"button\"]").filter(isVisible).filter(element => !host.contains(element))
      .find(element => {
        const rect = element.getBoundingClientRect();
        const text = label(element);
        return rect.top < 160 && rect.left > window.innerWidth * 0.55 && (/\bclose\b|закрыть/.test(text) || /^(x|×|✕)$/i.test(text));
      }) || null;
  }

  // The "Speaker settings" side panel covers Scene and narration fields and makes clicks there fail.
  // Close it after every voice step (and before the next group) so the speech fields stay reachable.
  async function closeSpeakerSettingsPanel() {
    for (let attempt = 0; attempt < 3 && speakerSettingsOpen(); attempt++) {
      const closeButton = speakerSettingsCloseButton();
      if (closeButton) {
        await clickAiStudioElement(closeButton);
      } else {
        const target = document.activeElement && document.activeElement !== document.body ? document.activeElement : document.body;
        for (const type of ["keydown", "keyup"]) {
          target.dispatchEvent(new KeyboardEvent(type, { key: "Escape", code: "Escape", keyCode: 27, which: 27, bubbles: true, cancelable: true }));
        }
      }
      await sleep(500);
    }
    if (speakerSettingsOpen()) {
      throw new Error("Панель «Speaker settings» в AI Studio не закрылась. Клик по Run не отправлялся; закройте панель крестиком и повторите группу.");
    }
  }

  // The voice row inside the open panel carries a "Current" marker once AI Studio has applied it.
  function voiceRowMarkedCurrent(voiceName) {
    const wanted = voiceName.toLowerCase();
    return deepAll("button,[role=\"button\"],[role=\"option\"],[role=\"radio\"],li").filter(isVisible).some(element => {
      const text = label(element);
      return text.startsWith(wanted) && /\bcurrent\b|текущ/.test(text);
    });
  }

  async function selectVoice(voiceName) {
    await closeSpeakerSettingsPanel();
    const controls = deepAll('button,[role="button"],[role="combobox"],[aria-haspopup="listbox"]').filter(isVisible);
    const picker = controls.find(element => /voice|speaker|голос|charon|kore|aoede|puck|zephyr|fenrir|leda/i.test(label(element)));
    if (!picker) throw new Error("Не найден селектор голоса Gemini TTS в AI Studio.");
    if (label(picker).toLowerCase().includes(voiceName.toLowerCase())) return;
    await clickAiStudioElement(picker);
    await sleep(250);
    const options = deepAll('[role="option"],[role="menuitem"],[role="radio"],button,[role="button"],li').filter(isVisible);
    const option = options.find(element => {
      const text = (element.innerText || element.textContent || "").replace(/\s+/g, " ").trim();
      return text.toLowerCase() === voiceName.toLowerCase() || text.toLowerCase().startsWith(`${voiceName.toLowerCase()} `);
    });
    if (!option) {
      await closeSpeakerSettingsPanel();
      throw new Error(`AI Studio не показала голос «${voiceName}» в списке.`);
    }
    await clickAiStudioElement(option);
    await sleep(300);
    const markedInPanel = voiceRowMarkedCurrent(voiceName);
    await closeSpeakerSettingsPanel();
    await sleep(200);
    const selected = markedInPanel || deepAll('button,[role="button"],[role="combobox"]').filter(isVisible)
      .some(element => label(element).toLowerCase().includes(voiceName.toLowerCase()));
    if (!selected) throw new Error(`Не удалось подтвердить выбор голоса «${voiceName}».`);
  }

  function findGenerateButton(input) {
    const candidates = deepAll('button,[role="button"],input[type="submit"]').filter(isVisible).filter(element => !host.contains(element));
    const ranked = candidates.map(element => {
      const text = label(element).replace(/\s+/g, " ").trim();
      if (/regenerate|stop|cancel|download|copy|скачать|отменить|остановить|повторно|run settings/i.test(text)) return { element, score: -100 };
      let score = 0;
      if (/generate speech|generate audio|создать речь|сгенерировать речь/i.test(text)) score += 40;
      else if (/^run(?:\s|$)/i.test(text) && /ctrl|enter/i.test(text)) score += 48;
      else if (/^run(?:\s|$)/i.test(text)) score += 34;
      else if (/\bgenerate\b|\bcreate\b|сгенерировать|генерировать|создать/i.test(text)) score += 14;
      if (element.closest("form")) score += 4;
      const rect = element.getBoundingClientRect();
      const inputRect = input.getBoundingClientRect();
      if (rect.bottom >= inputRect.bottom - 100 && rect.left >= inputRect.left + inputRect.width * 0.55) score += 8;
      if (rect.right > window.innerWidth * 0.72 && rect.bottom > window.innerHeight * 0.72) score += 8;
      return { element, score };
    }).sort((a, b) => b.score - a.score);
    return ranked[0]?.score >= 14 ? ranked[0].element : null;
  }

  function modelDisplayName(modelId) { return MODEL_LABELS[modelId] || modelId || "выбранная TTS-модель"; }

  function currentModelVerified(modelId = DEFAULT_MODEL_ID) {
    const expectedPattern = MODEL_LABEL_PATTERNS[modelId];
    if (!expectedPattern) return false;
    const queryModel = new URL(location.href).searchParams.get("model") || "";
    if (queryModel) return queryModel === modelId;
    const selectedLabels = deepAll('[role="combobox"],[aria-selected="true"],[aria-checked="true"],[aria-current="true"],button[aria-expanded="false"]')
      .filter(isVisible).map(label);
    return selectedLabels.some(text => expectedPattern.test(text));
  }

  // Russian, user-facing text for an AI Studio refusal. A quota modal gets the concrete fix.
  function aiStudioRefusalMessage(apiError, modelId) {
    if (/quota|лимит квоты|квота/i.test(apiError)) {
      return `AI Studio показала лимит квоты для модели ${modelDisplayName(modelId)} (${modelId}). Это лимит Google для аккаунта или проекта, а не ошибка расширения. Группа удержана без автоматического повтора. Выберите в программе в «Модель речи» модель, которая работает в ручном режиме, или дождитесь сброса лимита (обычно в полночь по Тихоокеанскому времени), либо подключите API-биллинг.`;
    }
    return `AI Studio отклонила TTS-запрос: ${apiError}. Это отказ Google; группа удержана без автоматического повтора.`;
  }

  // The same Russian text as before, plus a flag so the queue can switch model instead of holding the group.
  function refusalError(apiError, modelId) {
    const error = new Error(aiStudioRefusalMessage(apiError, modelId));
    error.quota = isQuotaText(apiError);
    return error;
  }

  function isQuotaText(text) {
    return /quota|лимит квоты|квота|resource_exhausted|\b429\b|rate limit/i.test(String(text || ""));
  }

  // The queue names the model it needs. If this AI Studio tab shows another one, open that model's page;
  // the queue continues there by itself. Once per model per 10 minutes, so a page that ignores the link cannot loop.
  function openQueuedModel(modelId) {
    const key = `flowbatchModelOpened:${modelId}`;
    const last = Number(sessionStorage.getItem(key) || 0);
    if (Date.now() - last < 10 * 60 * 1000) return false;
    sessionStorage.setItem(key, String(Date.now()));
    show(`Открываю ${modelDisplayName(modelId)}`, "AI Studio откроет выбранную модель; очередь продолжится на этой странице автоматически.");
    location.href = `https://aistudio.google.com/generate-speech?model=${encodeURIComponent(modelId)}`;
    return true;
  }

  function findAiStudioGenerationError() {
    const candidates = deepAll('[role="alert"],[role="status"],[aria-live],[data-testid*="toast"],[class*="toast"],[class*="snackbar"]')
      .filter(isVisible).map(element => (element.innerText || element.textContent || "").replace(/\s+/g, " ").trim()).filter(Boolean);
    const body = (document.body?.innerText || "").replace(/\s+/g, " ").trim();
    const texts = [...candidates, body];
    // "Quota limit reached" is the AI Studio modal shown when the model's free-tier daily limit is used up.
    const pattern = /quota limit reached|quota exceeded|exceeded (?:your )?(?:current )?quota|rate limit reached|resource_exhausted|http response at 400 or 500 level.{0,180}?status code:\s*(?:400|401|402|403|404|429|5\d\d)|\b403\s+(?:access restricted|permission denied)\b|permission_denied|your project has been denied access|insufficient permissions?/i;
    for (const text of texts) {
      const match = text.match(pattern);
      if (match) return match[0].slice(0, 360);
    }
    return "";
  }

  function getMediaSnapshot() {
    const nodes = deepAll('audio,source,a[download],a[href],[data-download-url]');
    return nodes.map((element, index) => ({
      element,
      index,
      src: element.currentSrc || element.src || element.href || element.getAttribute("data-download-url") || element.getAttribute("src") || "",
      duration: Number(element.duration || 0),
      readyState: Number(element.readyState || 0),
      tag: element.tagName.toLowerCase()
    })).filter(item => item.src);
  }

  function hasNewMedia(beforeElements, beforeSources, beforeByElement) {
    return getMediaSnapshot().some(entry => {
      const old = beforeByElement.get(entry.element);
      return !beforeElements.has(entry.element) || !beforeSources.has(entry.src) || !old || old.src !== entry.src || (entry.duration > 0 && old.duration !== entry.duration) || (entry.readyState >= 2 && old.readyState < 2);
    });
  }

  function visibleTtsGenerationStarted(button, beforeElements, beforeSources, beforeByElement) {
    if (hasNewMedia(beforeElements, beforeSources, beforeByElement)) return true;
    if (button?.isConnected && (button.disabled || button.getAttribute("aria-disabled") === "true")) return true;
    const activityPattern = /\b(?:stop|cancel|generating|processing|working|running)\b|остановить|отменить|генерир|обработк|выполняется/i;
    if (button && activityPattern.test(label(button))) return true;
    const statusText = (document.body?.innerText || "").slice(-5000);
    if (/generating (?:speech|audio)|audio generation in progress|synthesizing|обработка речи|генерация речи|создание аудио/i.test(statusText)) return true;
    return deepAll('[role="progressbar"],[aria-busy="true"],[class*="spinner"],[data-testid*="loading"]')
      .some(node => isVisible(node) && !host.contains(node));
  }

  // Generation is still running: the Run button is busy or shows a stop/generating label.
  // Unlike visibleTtsGenerationStarted, new media does not count here, so it can tell "still writing" from "finished".
  function generationActivityVisible(button) {
    if (button?.isConnected && (button.disabled || button.getAttribute("aria-disabled") === "true")) return true;
    const activityPattern = /\b(?:stop|cancel|generating|processing|working)\b|остановить|отменить|генерир|обработк/i;
    if (button?.isConnected && activityPattern.test(label(button))) return true;
    const statusText = (document.body?.innerText || "").slice(-5000);
    return /generating (?:speech|audio)|audio generation in progress|synthesizing|обработка речи|генерация речи|создание аудио/i.test(statusText);
  }

  function base64FromBytes(bytes) {
    let binary = "";
    const chunk = 0x8000;
    for (let offset = 0; offset < bytes.length; offset += chunk) {
      binary += String.fromCharCode(...bytes.subarray(offset, offset + chunk));
    }
    return btoa(binary);
  }

  async function captureAudio(src) {
    const attempts = [
      () => fetch(src),
      () => fetch(src, { credentials: "include" })
    ];
    let lastError = "не удалось получить аудио";
    for (const attempt of attempts) {
      try {
        const response = await attempt();
        if (!response.ok) { lastError = `HTTP ${response.status}`; continue; }
        const blob = await response.blob();
        if (!blob.size) { lastError = "пустой файл"; continue; }
        const bytes = new Uint8Array(await blob.arrayBuffer());
        let mime = (blob.type || "").split(";", 1)[0].toLowerCase();
        const wav = bytes.length >= 12 && String.fromCharCode(...bytes.subarray(0, 4)) === "RIFF" && String.fromCharCode(...bytes.subarray(8, 12)) === "WAVE";
        const mp3 = bytes.length >= 3 && (String.fromCharCode(...bytes.subarray(0, 3)) === "ID3" || (bytes[0] === 0xff && (bytes[1] & 0xe0) === 0xe0));
        const ogg = bytes.length >= 4 && String.fromCharCode(...bytes.subarray(0, 4)) === "OggS";
        const flac = bytes.length >= 4 && String.fromCharCode(...bytes.subarray(0, 4)) === "fLaC";
        const webm = bytes.length >= 4 && bytes[0] === 0x1a && bytes[1] === 0x45 && bytes[2] === 0xdf && bytes[3] === 0xa3;
        if (!(mime.startsWith("audio/") || mime === "video/webm" || wav || mp3 || ogg || flac || webm)) {
          lastError = `ответ не аудио (${mime || "unknown"})`;
          continue;
        }
        if (!mime || mime === "application/octet-stream") mime = wav ? "audio/wav" : mp3 ? "audio/mpeg" : ogg ? "audio/ogg" : flac ? "audio/flac" : "audio/webm";
        const ext = mime.includes("wav") || wav ? "wav" : mime.includes("mpeg") || mime.includes("mp3") || mp3 ? "mp3" : mime.includes("ogg") || ogg ? "ogg" : mime.includes("flac") || flac ? "flac" : mime.includes("aac") ? "aac" : mime.includes("mp4") ? "m4a" : "webm";
        return { audio_base64: base64FromBytes(bytes), mime, ext };
      } catch (error) {
        lastError = error?.message || String(error);
      }
    }
    throw new Error(`Не удалось получить файл TTS: ${lastError}`);
  }

  // The server answers "stopped" as soon as the user presses Stop. Checked at every step of a group,
  // so the stop takes effect within about half a second instead of after the next audio.
  let stopCheck = { at: 0, stopped: false };
  async function stopRequested(maxAgeMs = 400) {
    if (Date.now() - stopCheck.at < maxAgeMs) return stopCheck.stopped;
    let stopped = false;
    try {
      const status = await send("VOICE_STATUS");
      stopped = status?.status === "stopped";
    } catch (_) { stopped = false; }
    stopCheck = { at: Date.now(), stopped };
    return stopped;
  }

  function findAiStudioStopButton() {
    return deepAll('button,[role="button"]').filter(isVisible).filter(element => !host.contains(element)).find(element => {
      const text = label(element).replace(/\s+/g, " ").trim();
      const aria = (element.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
      return /^(stop|stop generating|cancel|остановить|отменить)$/i.test(text) || /^(stop|stop generating|cancel|остановить|отменить)$/i.test(aria);
    }) || null;
  }

  // Best effort: AI Studio shows a stop control while it generates. Pressed only after the user asked to stop.
  async function pressAiStudioStop() {
    const button = findAiStudioStopButton();
    if (!button) {
      show("Остановка в AI Studio", "Кнопка остановки не найдена; если генерация ещё идёт, остановите её в AI Studio вручную.");
      return false;
    }
    try {
      await clickAiStudioElement(button);
      show("Остановка в AI Studio", "Нажала остановку генерации в AI Studio.");
      return true;
    } catch (_) {
      show("Остановка в AI Studio", "Не удалось нажать остановку; проверьте AI Studio вручную.");
      return false;
    }
  }

  async function throwIfStopped({ generationStarted = false, maxAgeMs = 400 } = {}) {
    if (!(await stopRequested(maxAgeMs))) return;
    if (generationStarted) await pressAiStudioStop();
    throw new Error("Очередь озвучки остановлена пользователем.");
  }

  function voiceItemFields(item) {
    let direction = String(item.direction || "").trim();
    let speechText = String(item.speech_text || "").trim();
    const legacyPrompt = String(item.prompt || "");
    const divider = "\n\nNarration:\n";
    if ((!direction || !speechText) && legacyPrompt.includes(divider)) {
      const [legacyDirection, legacySpeech] = legacyPrompt.split(divider, 2);
      direction ||= legacyDirection.trim();
      speechText ||= legacySpeech.trim();
    }
    direction ||= "Read naturally as a clear, warm documentary narrator. Use subtle short pauses at natural sentence boundaries.";
    speechText ||= String(item.narration || "").trim();
    if (!speechText) throw new Error("В очереди отсутствует текст narration после метки Narration:.");
    return { direction, speechText };
  }

  async function generateBatch(item) {
    const model = String(item.model || DEFAULT_MODEL_ID);
    const language = String(item.language_label || item.language || "EN").toUpperCase();
    const range = String(item.range_label || `${String(item.start_number ?? item.number).padStart(3, "0")}`);
    const sceneCount = Math.max(1, Number(item.scene_count || item.scene_numbers?.length || 1));
    if (!currentModelVerified(model)) {
      throw new Error(`Вкладка открыта не на ${modelDisplayName(model)} (${model}). Запустите очередь из FlowBatch, чтобы открыть выбранную модель AI Studio.`);
    }
    const transcriptOnlyModel = model.startsWith("gemini-3.8-");
    const queuedFields = voiceItemFields(item);
    const direction = queuedFields.direction;
    const speechText = transcriptOnlyModel ? String(item.narration || queuedFields.speechText).trim() : queuedFields.speechText;
    const batchDirection = sceneCount > 1
      ? `${direction}

The narration contains one scene per paragraph. Read every paragraph in order without announcing scene numbers or adding words. Leave a clear, natural pause of about one second between paragraphs.`
      : direction;
    const placementNote = transcriptOnlyModel
      ? `Gemini 3.8: только narration ${language}; границы абзацев сохраняются, Scene/Sample Context не меняются.`
      : `стиль и пауза между сценами — в Scene; narration ${language} — в speech block.`;
    show(`Группа ${range} · ${language}: ${transcriptOnlyModel ? "вставляю narration" : "заполняю Scene и narration"}`, `${item.voice_name} · ${modelDisplayName(model)} · ${sceneCount} сцен · ${placementNote}`);
    let speechInput = await findOrCreateSpeechInput();
    let sceneInput = transcriptOnlyModel ? null : await findSceneInputReady();
    await selectVoice(item.voice_name);
    if (!transcriptOnlyModel) sceneInput = findSceneInput() || sceneInput;
    speechInput = findSpeechInput() || speechInput;
    if ((!transcriptOnlyModel && !sceneInput?.isConnected) || !speechInput?.isConnected) throw new Error("Поле Scene или narration AI Studio изменилось после выбора голоса.");
    const before = getMediaSnapshot();
    const beforeByElement = new Map(before.map(entry => [entry.element, { src: entry.src, duration: entry.duration, readyState: entry.readyState }]));
    const beforeElements = new Set(before.map(entry => entry.element));
    const beforeSources = new Set(before.map(entry => entry.src));
    if (!transcriptOnlyModel) {
      setText(sceneInput, batchDirection);
      await sleep(250);
      if (readText(sceneInput).trim() !== batchDirection.trim()) throw new Error("AI Studio не подтвердила стиль и паузу между сценами в поле «Scene».");
    }
    speechInput = findSpeechInput() || speechInput;
    setText(speechInput, speechText);
    await sleep(500);
    if (readText(speechInput).trim() !== speechText.trim()) throw new Error("AI Studio не подтвердила текст narration после метки Narration:.");
    let button = null;
    const buttonDeadline = Date.now() + 30000;
    let lastButtonWaitStatus = 0;
    while (Date.now() < buttonDeadline) {
      await throwIfStopped();
      const candidate = findGenerateButton(speechInput);
      if (candidate && !candidate.disabled && candidate.getAttribute("aria-disabled") !== "true") { button = candidate; break; }
      if (Date.now() - lastButtonWaitStatus >= 6000) {
        show(
          `Группа ${range} · ${language}: жду Run / Generate Speech`,
          `AI Studio подготавливает кнопку модели. Жду видимый активный элемент до 30 секунд; повторный клик не выполняется.`
        );
        lastButtonWaitStatus = Date.now();
      }
      await sleep(300);
    }
    if (!button) throw new Error("За 30 секунд не появилась видимая активная кнопка Run / Generate Speech в AI Studio. Клик не отправлялся; проверьте поля Scene и speech block.");
    const buttonName = (button.innerText || button.textContent || button.getAttribute("aria-label") || "Run")
      .replace(/keyboard_return/gi, "↵").replace(/\s+/g, " ").trim() || "Run";
    const existingError = findAiStudioGenerationError();
    if (existingError && isQuotaText(existingError)) throw refusalError(existingError, model);
    if (existingError) throw new Error(`На странице уже показана ошибка AI Studio: ${existingError}. Группа удержана; проверьте доступ перед повтором.`);
    show(`Группа ${range} · ${language}: нажимаю ${buttonName}`, `${item.voice_name} · ${placementNote} · ожидаю подтверждение запуска.`);
    await throwIfStopped();
    const clickReceipt = await clickAiStudioElement(button);
    show(`Группа ${range} · ${language}: клик отправлен`, `${clickReceipt.method || "клик"}${Number.isFinite(clickReceipt.x) ? ` · ${Math.round(clickReceipt.x)}, ${Math.round(clickReceipt.y)}` : ""} · проверяю видимый запуск AI Studio.`);
    const launchDeadline = Date.now() + 20000;
    let launchConfirmed = false;
    while (Date.now() < launchDeadline) {
      await throwIfStopped({ generationStarted: true });
      const apiError = findAiStudioGenerationError();
      if (apiError) throw refusalError(apiError, model);
      if (visibleTtsGenerationStarted(button, beforeElements, beforeSources, beforeByElement)) {
        launchConfirmed = true;
        break;
      }
      await sleep(350);
    }
    if (!launchConfirmed) throw new Error("Chrome отправила один клик по видимой кнопке Run, но AI Studio не показала подтверждаемый признак запуска за 20 секунд. Сцена удержана; проверьте вкладку, не нажимайте Run повторно, пока не выясните, что запрос не выполняется.");
    show(`Группа ${range} · ${language}: запуск подтверждён`, "AI Studio показала признак генерации; ожидаю новое стабильное аудио.");

    if (!globalThis.FlowBatchVoiceAudio?.waitForFinished) throw new Error("Не загружен модуль ожидания TTS-аудио. Проверьте, что установлено обновлённое расширение.");
    const readTop = () => {
      const candidates = getMediaSnapshot().filter(entry => {
        const old = beforeByElement.get(entry.element);
        return !beforeElements.has(entry.element) || !beforeSources.has(entry.src) || !old || old.src !== entry.src || (entry.duration > 0 && old.duration !== entry.duration) || (entry.readyState >= 2 && old.readyState < 2);
      }).sort((x, y) => Number(y.duration > 0 || y.readyState >= 2) - Number(x.duration > 0 || x.readyState >= 2));
      return candidates.find(entry => !(entry.tag === "audio" && entry.readyState < 2 && entry.duration <= 0)) || null;
    };
    const checkStep = async () => {
      await throwIfStopped({ generationStarted: true, maxAgeMs: 400 });
      const apiError = findAiStudioGenerationError();
      if (apiError) throw refusalError(apiError, model);
    };
    const sceneRows = Array.isArray(item.scenes) && item.scenes.length
      ? item.scenes
      : [{ number: item.number, narration: String(item.narration || "") }];
    let lastCaptureError = null;
    for (let attempt = 1; attempt <= 3; attempt += 1) {
      const top = await FlowBatchVoiceAudio.waitForFinished({
        readTop,
        isBusy: () => generationActivityVisible(button),
        checkStep,
        sleep,
        timeoutMs: GROUP_WAIT_MS,
        onWaiting: () => show(`Группа ${range} · ${language}: AI Studio ещё пишет аудио`, "жду конца генерации; неполный файл не сохраняю."),
      });
      let captured;
      try { captured = await captureAudio(top.src); }
      catch (error) { lastCaptureError = error; await sleep(2000); continue; }
      if (!globalThis.FlowBatchVoiceAudio?.splitAudio) throw new Error("Не загружен модуль безопасного разделения TTS-аудио. Проверьте, что установлено обновлённое расширение.");
      show(`Группа ${range} · ${language}: разделяю аудио`, `Захват завершён · ${sceneCount} сцен · ищу паузы и сохраняю отдельные WAV-файлы.`);
      return FlowBatchVoiceAudio.splitAudio(captured, sceneRows);
    }
    throw new Error(`Не удалось забрать готовое TTS-аудио после 3 попыток: ${lastCaptureError?.message || "неизвестная ошибка"}. Группа удержана.`);
  }

  // «Продолжить»: take the audio AI Studio already made for this group, without sending a new request.
  async function captureHeldAudio(item) {
    if (!globalThis.FlowBatchVoiceAudio?.splitAudio) throw new Error("Не загружен модуль разделения TTS-аудио. Обновите расширение.");
    const range = String(item.range_label || item.number);
    const language = String(item.language_label || item.language || "EN").toUpperCase();
    show(`Группа ${range} · ${language}: беру готовое аудио`, "Новый запрос не отправляю; ищу последнюю готовую запись на странице.");
    const ready = getMediaSnapshot().filter(entry => entry.duration > 0 && entry.readyState >= 2);
    const top = ready[ready.length - 1];
    if (!top) throw new Error("На странице AI Studio не найдено готовое аудио этой группы. Группа удержана: если звука нет, нажмите «Повторить группу».");
    const captured = await captureAudio(top.src);
    const sceneRows = Array.isArray(item.scenes) && item.scenes.length
      ? item.scenes
      : [{ number: item.number, narration: String(item.narration || "") }];
    show(`Группа ${range} · ${language}: разделяю аудио`, `Захват завершён · ${sceneRows.length} сцен.`);
    return FlowBatchVoiceAudio.splitAudio(captured, sceneRows);
  }

  async function report(item, result, payload = {}) {
    const language = String(item.language || "en").toLowerCase();
    if (result === "quota" && !item.batch_id) result = "error";
    if (item.batch_id) {
      return send("VOICE_REPORT_BATCH", {
        batch_id: item.batch_id,
        language,
        result,
        segments: result === "done" ? payload.segments : undefined,
        split_quality: payload.split_quality || "",
        message: payload.message || ""
      });
    }
    return send("VOICE_REPORT", { number: item.number, language, result, ...payload });
  }

  // 1.15.54: a failed group gets one automatic retry 60 s later. If that fails too, the queue moves the group
  // to the end (up to 3 passes, counted on the server). A quota refusal is not retried here: the queue handles it.
  const VOICE_RETRY_MS = 60000;

  async function requeueOrHold(item, range, language, error) {
    try {
      const moved = await send("VOICE_REQUEUE", {
        batch_id: item.batch_id,
        language: String(item.language || "en").toLowerCase(),
        message: String(error.message || "").slice(0, 300)
      });
      if (moved?.requeued) {
        show(`Группа ${range} · ${language}: перенесена в конец очереди`, `Перенос ${moved.requeue_count} из 3; очередь продолжается с остальными группами.`);
      } else {
        show(`Группа ${range} · ${language} удержана`, "Три переноса в конец очереди не помогли. Нажмите «Продолжить» или «Повторить» либо проверьте AI Studio.");
      }
    } catch (requeueError) {
      show("Не удалось перенести группу в конец очереди", `${error.message} · ${requeueError.message}`);
    }
  }

  async function runItem(item) {
    if (!item || processing) return;
    processing = true;
    held = item;
    const language = String(item.language_label || item.language || "EN").toUpperCase();
    const range = String(item.range_label || `${String(item.start_number ?? item.number).padStart(3, "0")}`);
    $("scene").textContent = `Текущий запрос: ${range} · ${language}`;
    try {
      const attempt = () => (item.continue_only ? captureHeldAudio(item) : generateBatch(item));
      let split;
      try {
        split = await attempt();
      } catch (error) {
        if (/остановлена пользователем/i.test(error.message) || error.quota || !item.batch_id) throw error;
        show(`Группа ${range} · ${language}: ошибка, повтор через 60 с`, `${error.message} Будет один автоматический повтор.`);
        await sleep(VOICE_RETRY_MS);
        if (await stopRequested()) throw new Error("Очередь озвучки остановлена пользователем.");
        show(`Группа ${range} · ${language}: повторяю`, "Автоматический повтор после паузы.");
        split = await attempt();
      }
      const result = await report(item, "done", split);
      const savedCount = Array.isArray(result.saved) ? result.saved.length : 0;
      show(`Группа ${range} · ${language}: сохранено`, `${savedCount} сценовых WAV · разделение ${split.split_quality || "—"} · следующая группа отправится автоматически.`);
    } catch (error) {
      const stopped = /остановлена пользователем/i.test(error.message);
      show(stopped ? "Очередь озвучки остановлена" : `Ошибка группы ${range} · ${language}`, error.message);
      const outcome = stopped ? "stopped" : (error.quota ? "quota" : "error");
      if (error.quota) show(`Лимит модели · группа ${range} · ${language}`, "переставляю группу на следующую модель из списка; очередь продолжится автоматически.");
      try {
        if (!stopped && !error.quota && item.batch_id) await requeueOrHold(item, range, language, error);
        else await report(item, outcome, { message: error.message });
      } catch (reportError) {
        show("Не удалось обновить очередь озвучки", `${error.message} · ${reportError.message}`);
      }
    } finally {
      held = null;
      processing = false;
      await sleep(1200);
      poll();
    }
  }

  function updateControls(status = latestStatus) {
    const queueActive = Boolean(status && ["queued", "running"].includes(status.status));
    const heldForCheck = Boolean(status?.current && ["error_hold", "stopped"].includes(status.status));
    startButton.disabled = !syncedSettings || queueActive || Boolean(status?.current) || processing;
    stopButton.hidden = !queueActive;
    stopButton.disabled = false;
    retryHeldButton.hidden = !heldForCheck;
    retryHeldButton.disabled = processing;
    continueHeldButton.hidden = !heldForCheck;
    continueHeldButton.disabled = processing;
  }

  let latestTimer = null;
  let latestTimerAt = 0;
  function fmtTimerClock(ms) {
    const s = Math.floor(Math.max(0, ms) / 1000);
    return [Math.floor(s / 3600), Math.floor((s % 3600) / 60), s % 60].map(value => String(value).padStart(2, "0")).join(":");
  }
  function fmtTimerShort(ms) {
    if (ms == null) return "—";
    const s = Math.round(ms / 1000);
    if (s <= 0) return "0с";
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return h ? `${h}ч ${String(m).padStart(2, "0")}м` : m ? `${m}м ${String(r).padStart(2, "0")}с` : `${r}с`;
  }
  // Same timer as in the FlowBatch Studio web page: counts only running work; ticks locally between polls.
  function renderTimer(timer) {
    if (timer) { latestTimer = timer; latestTimerAt = Date.now(); }
    const t = latestTimer;
    if (!t || !$("timerClock")) return;
    const live = t.active ? Math.max(0, Date.now() - latestTimerAt) : 0;
    $("timerClock").textContent = fmtTimerClock(t.elapsed_ms + live);
    $("timerAvg").textContent = fmtTimerShort(t.average_ms);
    const eta = t.eta_ms == null ? null : Math.max(0, t.eta_ms - live);
    $("timerEta").textContent = eta == null ? "—" : (eta === 0 ? "0с" : fmtTimerShort(eta));
  }
  setInterval(() => renderTimer(null), 1000);

  function renderQueue(status) {
    renderTimer(status && status.timer);
    latestStatus = status;
    updateControls(status);
    $("led").classList.toggle("on", true);
    $("done").textContent = String(status.completed?.length || 0);
    $("pending").textContent = String((status.pending || 0) + (status.current != null ? 1 : 0));
    if (status.current != null) {
      const start = Number(status.current_start ?? status.current);
      const end = Number(status.current_end ?? status.current);
      const range = start === end ? String(start).padStart(3, "0") : `${String(start).padStart(3, "0")}–${String(end).padStart(3, "0")}`;
      $("scene").textContent = `Текущая группа: ${range} · ${String(status.current_language || "en").toUpperCase()}`;
    } else $("scene").textContent = "";
    const settingsLine = syncedSettings
      ? `Настройки: ${syncedSettings.voice_name} · ${modelDisplayName(syncedSettings.model)}${" · " + (Array.isArray(syncedSettings.languages) && syncedSettings.languages.length ? syncedSettings.languages : (syncedSettings.translate_to_russian ? ["en", "ru"] : ["en"])).map((code) => String(code).toUpperCase()).join(" + ")}.`
      : "Сначала откройте FlowBatch Studio, чтобы синхронизировать выбранные голос, модель и язык.";
    if (status.status === "idle") show("Готов к очереди озвучки", settingsLine);
    else if (status.status === "queued") show("Очередь подготовлена", `${status.pending || 0} групповых TTS-запросов ожидают AI Studio · ${status.total_tracks || status.total || 0} сценовых дорожек · голос ${status.voice_name || "—"} · ${modelDisplayName(status.model || DEFAULT_MODEL_ID)}.`);
    else if (status.status === "running" && !processing) show("Ожидаю следующую группу…", `Осталось запросов: ${(status.pending || 0) + (status.current != null ? 1 : 0)} · голос ${status.voice_name || "—"} · ${modelDisplayName(status.model || DEFAULT_MODEL_ID)}.`);
    else if (status.status === "done") show("Очередь озвучки завершена", "Групповые аудиозапросы разделены и сохранены отдельными WAV-файлами сцен.");
    else if (status.status === "done_with_errors") show("Очередь завершена с ошибками", `Готово: ${status.completed?.length || 0} сценовых дорожек · ошибок групп: ${status.errors?.length || 0}. Проверьте AI Studio перед повтором.`);
    else if (status.status === "error_hold") {
      const start = Number(status.current_start ?? status.current ?? 0);
      const end = Number(status.current_end ?? status.current ?? start);
      const range = start === end ? String(start).padStart(3, "0") : `${String(start).padStart(3, "0")}–${String(end).padStart(3, "0")}`;
      show("Группа удерживается для проверки", `Сцены ${range} (${String(status.current_language || "en").toUpperCase()}) не подтверждены. Проверьте AI Studio; повторить всю группу можно только после вашей проверки.`);
    } else if (status.status === "stopped" && !processing) show("Очередь озвучки остановлена", status.current != null
      ? "Текущая групповая генерация может завершиться. Проверьте её в AI Studio; при необходимости подтвердите повтор кнопкой ниже."
      : "Новые групповые запросы больше не запускаются.");
  }

  function voicePlanMessage(plan) {
    const perLanguage = Object.entries(plan.per_language_requests || {})
      .filter(([, count]) => Number(count) > 0)
      .map(([language, count]) => `${language.toUpperCase()}: ${count}`)
      .join(" · ") || "EN: 0";
    const batchesByLanguage = {};
    for (const batch of plan.batches || []) (batchesByLanguage[batch.language] ||= []).push(batch.range_label || `${batch.start_number}–${batch.end_number}`);
    const ranges = Object.entries(batchesByLanguage).map(([language, values]) => {
      const visible = values.slice(0, 8).join(", ");
      return `${language.toUpperCase()} scenes: ${visible}${values.length > 8 ? ` … +${values.length - 8} groups` : ""}`;
    }).join("\n");
    return `FlowBatch planned ${plan.request_total} visible Google TTS requests (${perLanguage}) for ${plan.total_tracks} per-scene audio files.\n\n${ranges}\n\nEach batch is limited by scene count, text size and estimated speech duration. Its audio is split at detected pauses into numbered WAV files. If boundaries cannot be found safely, that batch is held and no combined file is saved.\n\nContinue with ${modelDisplayName(plan.model || DEFAULT_MODEL_ID)}?`;
  }

  async function loadVoiceSettings() {
    try {
      const response = await send("VOICE_SETTINGS_GET");
      syncedSettings = response?.settings || null;
      updateControls();
      if (latestStatus?.status === "idle") renderQueue(latestStatus);
    } catch (_) {
      syncedSettings = null;
      updateControls();
    }
  }

  try {
    chrome.storage.onChanged.addListener((changes, areaName) => {
      if (areaName !== "local" || !changes?.flowbatchVoiceSettings) return;
      syncedSettings = changes.flowbatchVoiceSettings.newValue || null;
      updateControls();
      if (latestStatus?.status === "idle") renderQueue(latestStatus);
    });
  } catch (_) {}

  startButton.addEventListener("click", async () => {
    startButton.disabled = true;
    try {
      const response = await send("VOICE_SETTINGS_GET");
      syncedSettings = response?.settings || null;
      if (!syncedSettings) throw new Error("Выбранные TTS-настройки ещё не синхронизированы. Откройте FlowBatch Studio один раз, проверьте голос/модель/язык и вернитесь сюда.");
      if (!currentModelVerified(syncedSettings.model)) {
        if (openQueuedModel(syncedSettings.model)) return;
        throw new Error(`В AI Studio открыта не выбранная модель «${modelDisplayName(syncedSettings.model)}». Переключитесь на неё через видимый интерфейс AI Studio; очередь не запущена.`);
      }
      show("Составляю план групп", "Считаю запросы по языкам, диапазоны сцен, длину текста и оценку времени речи. Запросы ещё не отправлены.");
      const plan = await send("VOICE_PLAN");
      if (!window.confirm(voicePlanMessage(plan))) {
        show("Запуск отменён", "План показан; AI Studio не получила ни одного TTS-запроса.");
        return;
      }
      const status = await send("VOICE_START", { plan_token: plan.plan_token });
      renderQueue(status);
      show("Очередь озвучки запущена из AI Studio", `${status.total_requests || plan.request_total} групповых запросов · ${status.total_tracks || plan.total_tracks} сценовых WAV · голос ${syncedSettings.voice_name} · ${modelDisplayName(syncedSettings.model)}.`);
      await poll();
    } catch (error) {
      show("Не удалось запустить очередь озвучки", error.message);
    } finally {
      updateControls();
    }
  });

  stopButton.addEventListener("click", async () => {
    if (stopButton.disabled) return;
    stopButton.disabled = true;
    try {
      const status = await send("VOICE_STOP");
      renderQueue(status);
      show("Останавливаю очередь озвучки", status.current != null
        ? "Текущий уже отправленный групповой запрос может завершиться, но новые запросы не запускаются."
        : "Очередь остановлена; новые групповые запросы не запускаются.");
      await poll();
    } catch (error) {
      show("Не удалось остановить очередь озвучки", error.message);
    } finally {
      stopButton.disabled = false;
    }
  });

  continueHeldButton.addEventListener("click", async () => {
    continueHeldButton.disabled = true;
    try {
      const queue = await send("VOICE_CONTINUE");
      renderQueue(queue);
      show("Беру готовое аудио", "Новый запрос в AI Studio не отправляется: забираю звук, который уже есть на странице.");
      await poll();
    } catch (error) {
      show("Не удалось забрать аудио", error.message);
    } finally {
      updateControls();
    }
  });

  retryHeldButton.addEventListener("click", async () => {
    const status = latestStatus;
    if (!status?.current || !["error_hold", "stopped"].includes(status.status)) return;
    const start = Number(status.current_start ?? status.current);
    const end = Number(status.current_end ?? status.current);
    const range = start === end ? String(start).padStart(3, "0") : `${String(start).padStart(3, "0")}–${String(end).padStart(3, "0")}`;
    const language = String(status.current_language || "en").toUpperCase();
    const confirmed = window.confirm(`Сцены ${range} (${language}) удерживаются для проверки. Вы уже проверили AI Studio и убедились, что предыдущая генерация завершилась и больше не идёт? Повторить один запрос для этой группы?`);
    if (!confirmed) return;
    retryHeldButton.disabled = true;
    try {
      const queue = await send("VOICE_RETRY");
      renderQueue(queue);
      show(`Группа ${range} · ${language} возвращена в очередь`, "Запускаю повтор только после вашей проверки; отдельные WAV сохранятся только после подтверждённого аудио и разделения.");
      await poll();
    } catch (error) {
      show("Не удалось вернуть сцену в очередь", error.message);
    } finally {
      updateControls();
    }
  });

  async function poll() {
    if (polling) return;
    polling = true;
    try {
      const status = await send("VOICE_STATUS");
      renderQueue(status);
      if (processing) return;
      if (!["queued", "running"].includes(status.status)) return;
      const expectedModel = String(status.model || DEFAULT_MODEL_ID);
      if (!currentModelVerified(expectedModel)) {
        if (!openQueuedModel(expectedModel)) {
          show("Открыта не та модель TTS", `Сцена не забирается из очереди. FlowBatch ожидает ${modelDisplayName(expectedModel)} (${expectedModel}); откройте эту модель в AI Studio вручную.`);
        }
        return;
      }
      const next = await send("VOICE_NEXT");
      if (next.state === "prompt") runItem(next);
      else if (next.state === "busy") show("Есть незавершённая группа", `Сцены ${next.start_number ?? next.number}–${next.end_number ?? next.number} уже выданы AI Studio. Не запускаю их повторно; проверьте страницу.`);
    } catch (error) {
      $("led").classList.remove("on");
      show("FlowBatch Studio недоступен", `${error.message} Запустите FlowBatchStudio.exe; расширение проверяет порты 8765–8770 и 8080.`);
    } finally {
      polling = false;
    }
  }

  setInterval(poll, 1800);
  loadVoiceSettings();
  poll();
})();
