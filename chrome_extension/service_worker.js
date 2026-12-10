importScripts("account_switch_worker.js");

const SERVER_PORTS = [8765, 8766, 8767, 8768, 8769, 8770, 8080];
const SERVER_URL_KEY = "flowbatchServerBaseUrl";
const ACCOUNT_GATE_KEY = "flowbatchAccountStartGate";
let cachedServerBaseUrl = "";

function supportedServerBaseUrl(value) {
  try {
    const url = new URL(String(value || ""));
    if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || !SERVER_PORTS.includes(Number(url.port))) return "";
    return url.origin;
  } catch (_) {
    return "";
  }
}

function dashboardBaseUrl(sender) {
  const value = String(sender?.url || sender?.tab?.url || "");
  try {
    return supportedServerBaseUrl(new URL(value).origin);
  } catch (_) {
    return "";
  }
}

async function probeServer(baseUrl) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 1400);
  try {
    const response = await fetch(`${baseUrl}/api/extension/health`, {
      cache: "no-store",
      credentials: "omit",
      signal: controller.signal
    });
    if (!response.ok) return false;
    const payload = await response.json();
    return payload?.ok === true && payload?.service === "FlowBatch Studio";
  } catch (_) {
    return false;
  } finally {
    clearTimeout(timeout);
  }
}

async function findServerBaseUrl() {
  for (const port of SERVER_PORTS) {
    const candidate = `http://127.0.0.1:${port}`;
    if (await probeServer(candidate)) {
      cachedServerBaseUrl = candidate;
      await chrome.storage.local.set({ [SERVER_URL_KEY]: candidate });
      return candidate;
    }
  }
  throw new Error("Не найдено запущенное FlowBatch Studio на 127.0.0.1 (порты 8765–8770 или 8080). Запустите FlowBatchStudio.exe и оставьте его открытым.");
}

async function getServerBaseUrl() {
  if (cachedServerBaseUrl) return cachedServerBaseUrl;
  const stored = await chrome.storage.local.get(SERVER_URL_KEY);
  cachedServerBaseUrl = supportedServerBaseUrl(stored?.[SERVER_URL_KEY]);
  return cachedServerBaseUrl || findServerBaseUrl();
}

async function requestLocalApi(baseUrl, path, options = {}) {
  const response = await fetch(`${baseUrl}${path}`, {
    cache: "no-store",
    credentials: "omit",
    ...options
  });
  let payload = {};
  try {
    payload = await response.json();
  } catch (_) {
    payload = {};
  }
  if (!response.ok || payload.ok === false) {
    throw new Error(payload.error || `FlowBatch replied with HTTP ${response.status}`);
  }
  return payload;
}

async function localApi(path, options = {}) {
  let baseUrl = await getServerBaseUrl();
  try {
    return await requestLocalApi(baseUrl, path, options);
  } catch (error) {
    if (!(error instanceof TypeError) && error?.name !== "AbortError") throw error;
    cachedServerBaseUrl = "";
    await chrome.storage.local.remove(SERVER_URL_KEY);
    if (String(options.method || "GET").toUpperCase() !== "GET") {
      try { await findServerBaseUrl(); } catch (_) {}
      throw new Error(`Связь с FlowBatch прервалась во время команды; запрос автоматически не повторялся. Проверьте статус очереди перед новой попыткой. ${error?.message || ""}`.trim());
    }
    baseUrl = await findServerBaseUrl();
    return requestLocalApi(baseUrl, path, options);
  }
}

const MAX_FLOW_IMAGE_BYTES = 24 * 1024 * 1024;

function isFlowTabUrl(value) {
  return /^https:\/\/(?:labs\.google\/fx\/tools\/flow|flow\.google\.com)(?:[/?#]|$)/i.test(String(value || ""));
}

function isAiStudioTabUrl(value) {
  return /^https:\/\/aistudio\.google\.com\//i.test(String(value || ""));
}

const VOICE_SETTINGS_KEY = "flowbatchVoiceSettings";
const ALLOWED_TTS_MODELS = new Set([
  "gemini-3.8-flash-tts",
  "gemini-3.8-flash-lite-tts",
  "gemini-3.1-flash-tts-preview",
  "gemini-2.5-pro-preview-tts",
  "gemini-2.5-flash-preview-tts"
]);
const ALLOWED_TTS_VOICES = new Set([
  "Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede",
  "Callirrhoe", "Autonoe", "Enceladus", "Iapetus", "Umbriel", "Algieba",
  "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar",
  "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi",
  "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat"
]);

function sanitizeVoiceSettings(value) {
  const voice_name = String(value?.voice_name || "").trim();
  const model = String(value?.model || "").trim();
  const direction = String(value?.direction ?? "");
  if (!ALLOWED_TTS_VOICES.has(voice_name)) throw new Error("Нет корректно синхронизированного голоса Gemini TTS.");
  if (!ALLOWED_TTS_MODELS.has(model)) throw new Error("Нет корректно синхронизированной модели Gemini TTS.");
  if (direction.length > 1200) throw new Error("Инструкция для голоса превышает лимит 1200 символов.");
  // Languages come from the FlowBatch voice tab: EN always, plus any language whose package is installed.
  const languages = Array.isArray(value?.languages) && value.languages.length
    ? value.languages.map((code) => String(code).toLowerCase())
    : (value?.translate_to_russian === true ? ["en", "ru"] : ["en"]);
  return { voice_name, model, direction, languages, translate_to_russian: languages.includes("ru") };
}

function sanitizeAccountGate(value) {
  const serviceGate = item => ({ required: item?.required === true, ready: item?.ready === true });
  return { flow: serviceGate(value?.flow), aistudio: serviceGate(value?.aistudio) };
}

async function ensureAccountGate(service) {
  const stored = await chrome.storage.session.get(ACCOUNT_GATE_KEY);
  const gate = sanitizeAccountGate(stored?.[ACCOUNT_GATE_KEY])[service];
  if (gate.required && !gate.ready) {
    throw new Error("В FlowBatch задан email, но видимое переключение этого аккаунта ещё не подтверждено. Очередь не запущена; откройте FlowBatch и выполните явное переключение.");
  }
  const pending = await flowbatchReadPendingAccountSwitch();
  if (pending && !pending.done && pending.service === service) {
    throw new Error("Выполняется видимое переключение аккаунта. Дождитесь результата; генерация не запущена.");
  }
}

function isAllowedFlowMediaUrl(value) {
  let url;
  try { url = new URL(String(value || "")); } catch (_) { return false; }
  if (url.protocol !== "https:" || url.username || url.password) return false;
  const hostname = url.hostname.toLowerCase();
  return hostname === "flow-content.google" || hostname.endsWith(".flow-content.google") ||
    hostname === "googleusercontent.com" || hostname.endsWith(".googleusercontent.com") ||
    hostname === "storage.googleapis.com";
}

function decodeInlineImage(dataUrl) {
  const match = /^data:(image\/[a-z0-9.+-]+);base64,([a-z0-9+/=\r\n]+)$/i.exec(String(dataUrl || ""));
  if (!match) throw new Error("Встроенный результат Flow имеет неподдерживаемый data URL.");
  const encoded = match[2].replace(/[\r\n]/g, "");
  if (!encoded || encoded.length > Math.ceil(MAX_FLOW_IMAGE_BYTES * 4 / 3) + 8) {
    throw new Error("Размер Flow-изображения должен быть больше нуля и не превышать 24 МиБ.");
  }
  let binary;
  try { binary = atob(encoded); } catch (_) { throw new Error("Не удалось декодировать изображение Flow."); }
  if (!binary.length || binary.length > MAX_FLOW_IMAGE_BYTES) {
    throw new Error("Размер Flow-изображения должен быть больше нуля и не превышать 24 МиБ.");
  }
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return { bytes, mime: match[1].toLowerCase() };
}

async function readBoundedImageResponse(response) {
  const declaredLength = Number(response.headers.get("Content-Length") || 0);
  if (declaredLength > MAX_FLOW_IMAGE_BYTES) throw new Error("Flow-изображение больше лимита 24 МиБ.");
  const headerMime = String(response.headers.get("Content-Type") || "").split(";", 1)[0].trim().toLowerCase();
  if (headerMime && !headerMime.startsWith("image/") && headerMime !== "application/octet-stream" && headerMime !== "binary/octet-stream") {
    throw new Error("Flow вернул медиа, которое не является изображением.");
  }
  if (!response.body?.getReader) {
    const buffer = await response.arrayBuffer();
    if (!buffer.byteLength || buffer.byteLength > MAX_FLOW_IMAGE_BYTES) throw new Error("Размер Flow-изображения должен быть больше нуля и не превышать 24 МиБ.");
    return { bytes: new Uint8Array(buffer), mime: headerMime || "application/octet-stream" };
  }
  const reader = response.body.getReader();
  const chunks = [];
  let size = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > MAX_FLOW_IMAGE_BYTES) {
        await reader.cancel();
        throw new Error("Размер Flow-изображения превышает лимит 24 МиБ.");
      }
      chunks.push(value);
    }
  } finally {
    try { reader.releaseLock(); } catch (_) {}
  }
  if (!size) throw new Error("Flow вернул пустое изображение.");
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { bytes, mime: headerMime || "application/octet-stream" };
}

async function captureFlowImage(result, sender) {
  const senderUrl = sender?.url || sender?.tab?.url || "";
  if (!isFlowTabUrl(senderUrl)) throw new Error("Захват изображения разрешён только из видимой вкладки Google Flow.");
  const number = Number(result?.number);
  const width = Number(result?.width);
  const height = Number(result?.height);
  if (!Number.isInteger(number) || number < 0 || number > 999999 || width < 256 || height < 256) {
    throw new Error("Не найдено новое видимое полноразмерное изображение сцены Flow.");
  }

  let image;
  if (typeof result?.data_url === "string") {
    image = decodeInlineImage(result.data_url);
  } else {
    const mediaUrl = String(result?.url || "");
    if (!isAllowedFlowMediaUrl(mediaUrl)) {
      let host = "не распознан";
      try { host = new URL(mediaUrl).hostname || host; } catch (_) { /* keep the placeholder */ }
      throw new Error(`URL Flow-изображения не принадлежит разрешённому Google media-хосту (${host}).`);
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 30000);
    try {
      const response = await fetch(mediaUrl, {
        method: "GET",
        cache: "no-store",
        credentials: "omit",
        redirect: "error",
        referrerPolicy: "no-referrer",
        signal: controller.signal
      });
      if (!response.ok) throw new Error(`Не удалось получить Flow-изображение (HTTP ${response.status}).`);
      if (response.url && !isAllowedFlowMediaUrl(response.url)) throw new Error("Flow перенаправил загрузку за пределы разрешённого Google media-хоста.");
      image = await readBoundedImageResponse(response);
    } finally {
      clearTimeout(timeout);
    }
  }

  const leaseId = String(result?.lease_id || "");
  const query = `number=${number}` + (leaseId ? `&lease_id=${encodeURIComponent(leaseId)}` : "");
  return localApi(`/api/flow/image?${query}`, {
    method: "POST",
    headers: { "Content-Type": image.mime || "application/octet-stream" },
    body: image.bytes
  });
}

async function sendTrustedClick(message, sender, target) {
  const tabId = sender?.tab?.id;
  if (!Number.isInteger(tabId)) throw new Error(`Не удалось определить вкладку ${target === "flow" ? "Flow" : "AI Studio"}.`);
  const senderUrl = sender?.url || sender?.tab?.url || "";
  const allowed = target === "flow"
    ? /^https:\/\/(?:labs\.google\/fx\/tools\/flow|flow\.google\.com)(?:[/?#]|$)/i.test(senderUrl)
    : /^https:\/\/aistudio\.google\.com\//i.test(senderUrl);
  if (!allowed) {
    throw new Error(target === "flow"
      ? "Отладочный клик разрешён только из активной вкладки Google Flow."
      : "Отладочный клик разрешён только из активной вкладки Google AI Studio.");
  }
  if (!Number.isFinite(message.x) || !Number.isFinite(message.y) || message.x < 0 || message.y < 0) {
    throw new Error("Не заданы корректные координаты проверенного элемента.");
  }

  let attached = false;
  let mousePressed = false;
  let mouseReleased = false;
  try {
    await chrome.debugger.attach({ tabId }, "1.3");
    attached = true;
    await chrome.debugger.sendCommand({ tabId }, "Input.dispatchMouseEvent", {
      type: "mouseMoved", x: message.x, y: message.y, button: "none"
    });
    // Keep the AI Studio hover window short so its Run tooltip cannot cover the click target.
    await new Promise(resolve => setTimeout(resolve, target === "aistudio" ? 8 : 80));
    await chrome.debugger.sendCommand({ tabId }, "Input.dispatchMouseEvent", {
      type: "mousePressed", x: message.x, y: message.y, button: "left", buttons: 1, clickCount: 1
    });
    mousePressed = true;
    await chrome.debugger.sendCommand({ tabId }, "Input.dispatchMouseEvent", {
      type: "mouseReleased", x: message.x, y: message.y, button: "left", buttons: 0, clickCount: 1
    });
    mouseReleased = true;
    return {
      ok: true,
      dispatched: true,
      method: "chrome.debugger/Input.dispatchMouseEvent",
      x: message.x,
      y: message.y
    };
  } catch (error) {
    return {
      ok: false,
      dispatched: mousePressed || mouseReleased,
      error: error?.message || String(error),
      hint: "Закройте DevTools для этой вкладки, перезагрузите расширение и подтвердите разрешение «Отладка»."
    };
  } finally {
    if (attached) {
      try { await chrome.debugger.detach({ tabId }); } catch (_) {}
    }
  }
}

// ----- automatic mode: the server says which tab must be in front, the extension switches to it -----
const NAVIGATION_APPLIED_KEY = "flowbatchNavigationApplied";
const NAVIGATION_ALARM = "flowbatch-pipeline-navigation";
const NAVIGATION_TAB_PATTERNS = {
  flow: ["https://flow.google.com/*", "https://labs.google/fx/tools/flow*"],
  aistudio: ["https://aistudio.google.com/*"]
};
let navigationQueue = Promise.resolve();

// A tab already on the wanted AI Studio model page is kept; another model (or another page) is opened.
function aiStudioModelOf(value) {
  try {
    const parsed = new URL(String(value || ""));
    return parsed.pathname.includes("/generate-speech") ? (parsed.searchParams.get("model") || "") : null;
  } catch (_) {
    return null;
  }
}

function sameAiStudioModelPage(currentUrl, wantedUrl) {
  const wanted = aiStudioModelOf(wantedUrl);
  return wanted !== null && aiStudioModelOf(currentUrl) === wanted;
}

async function focusPipelineTarget(navigation) {
  const target = navigation.target;
  const url = String(navigation.url || "");
  let patterns;
  let fallbackUrl;
  if (target === "program") {
    const base = await getServerBaseUrl();
    patterns = [`${base}/*`];
    fallbackUrl = `${base}/`;
  } else if (target === "flow" || target === "aistudio") {
    patterns = NAVIGATION_TAB_PATTERNS[target];
    fallbackUrl = url || "https://flow.google.com/";
  } else {
    throw new Error(`Неизвестная вкладка автоматического режима: ${target}`);
  }
  const tabs = await chrome.tabs.query({ url: patterns });
  let tab = tabs.find(item => item.active) || tabs[0];
  if (!tab) {
    tab = await chrome.tabs.create({ url: fallbackUrl, active: true });
  } else if (target === "aistudio" && url && !sameAiStudioModelPage(tab.url, url)) {
    tab = await chrome.tabs.update(tab.id, { url, active: true });
  }
  await chrome.tabs.update(tab.id, { active: true });
  await chrome.windows.update(tab.windowId, { focused: true });
}

async function applyPipelineNavigation() {
  const payload = await localApi("/api/pipeline/navigation");
  const navigation = payload.navigation || {};
  const seq = Number(navigation.seq || 0);
  if (!navigation.target || !seq) return;
  const stored = (await chrome.storage.session.get(NAVIGATION_APPLIED_KEY))[NAVIGATION_APPLIED_KEY] || 0;
  if (seq > Number(stored)) {
    await focusPipelineTarget(navigation);
    await chrome.storage.session.set({ [NAVIGATION_APPLIED_KEY]: seq });
  }
  // Acknowledge every time: the server starts the next queue only after this confirmation.
  await localApi("/api/pipeline/ack", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ seq })
  });
}

// Calls are chained, so a burst of triggers never runs two tab switches at once.
function kickPipelineNavigation() {
  navigationQueue = navigationQueue
    .then(() => applyPipelineNavigation())
    .catch(error => console.warn("FlowBatch automatic mode: tab switch failed.", error));
  return navigationQueue;
}

const SCREENSHOT_TAB_PATTERNS = ["https://flow.google.com/*", "https://labs.google/fx/tools/flow*", "https://aistudio.google.com/*"];
let lastScreenshotPoll = 0;
let screenshotBusy = false;

function isScreenshotTabUrl(value) {
  try {
    const url = new URL(String(value || ""));
    if (url.protocol !== "https:") return false;
    return url.hostname === "flow.google.com" || url.hostname === "aistudio.google.com" ||
      (url.hostname === "labs.google" && url.pathname.startsWith("/fx/tools/flow"));
  } catch (_) {
    return false;
  }
}

// captureVisibleTab captures whichever tab is in front of the window, so the wanted tab is brought forward first.
async function captureScreenshotTab(tab) {
  if (!tab || tab.id === undefined || tab.windowId === undefined) throw new Error("Не найдена вкладка для снимка.");
  if (!isScreenshotTabUrl(tab.url)) throw new Error("Снимок делается только с вкладок Flow и AI Studio.");
  await chrome.tabs.update(tab.id, { active: true });
  return chrome.tabs.captureVisibleTab(tab.windowId, { format: "jpeg", quality: 70 });
}

async function serveScreenshotRequest() {
  if (screenshotBusy) return;
  screenshotBusy = true;
  try {
    const pending = await localApi("/api/extension/screenshot/pending");
    const id = Number(pending?.id || 0);
    if (!id) return;
    try {
      const tabs = await chrome.tabs.query({ url: SCREENSHOT_TAB_PATTERNS });
      const tab = tabs.find(item => item.active) || tabs[0];
      if (!tab) throw new Error("Откройте Flow или AI Studio в Chrome: снимок делается с этих вкладок.");
      const image = await captureScreenshotTab(tab);
      await localApi("/api/extension/screenshot", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ image, source: /aistudio/i.test(tab.url) ? "AI Studio" : "Flow", url: tab.url, request_id: id })
      });
    } catch (error) {
      await localApi("/api/extension/screenshot/failed", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ request_id: id, message: String(error?.message || error) })
      });
    }
  } finally {
    screenshotBusy = false;
  }
}

function maybeServeScreenshot() {
  const now = Date.now();
  if (now - lastScreenshotPoll < 2000) return;
  lastScreenshotPoll = now;
  serveScreenshotRequest().catch(error => console.warn("FlowBatch screenshot request failed.", error));
}

chrome.alarms.create(NAVIGATION_ALARM, { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === NAVIGATION_ALARM) {
    kickPipelineNavigation();
    maybeServeScreenshot();
  }
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  // Queue messages from Flow and AI Studio tabs arrive every few seconds; use them to notice a new command quickly.
  if (/^(FLOW_|VOICE_)/.test(String(message?.type || ""))) {
    kickPipelineNavigation();
    maybeServeScreenshot();
  }

  if (message?.type === "FLOWBATCH_PIPELINE_KICK") {
    if (!dashboardBaseUrl(sender)) {
      sendResponse({ ok: false, error: "Автоматический режим доступен только из локального интерфейса FlowBatch Studio." });
      return false;
    }
    kickPipelineNavigation().then(() => sendResponse({ ok: true }), error => sendResponse({ ok: false, error: String(error?.message || error) }));
    return true;
  }

  if (message?.type === "FLOWBATCH_SET_SERVER_URL") {
    const baseUrl = dashboardBaseUrl(sender);
    if (!baseUrl) {
      sendResponse({ ok: false, error: "Сервер FlowBatch разрешён только на 127.0.0.1 (порты 8765–8770 или 8080)." });
      return false;
    }
    cachedServerBaseUrl = baseUrl;
    chrome.storage.local.set({ [SERVER_URL_KEY]: baseUrl })
      .then(() => chrome.storage.session.set({ [ACCOUNT_GATE_KEY]: { flow: { required: false, ready: false }, aistudio: { required: false, ready: false } } }))
      .then(() => sendResponse({ ok: true, baseUrl }),
        error => sendResponse({ ok: false, error: String(error?.message || error) }));
    return true;
  }

  if (message?.type === "FLOWBATCH_ACCOUNT_GATE_SET") {
    if (!dashboardBaseUrl(sender)) {
      sendResponse({ ok: false, error: "Gate аккаунта доступен только из локального интерфейса FlowBatch Studio." });
      return false;
    }
    const gate = sanitizeAccountGate(message.gate);
    chrome.storage.session.set({ [ACCOUNT_GATE_KEY]: gate }).then(
      () => sendResponse({ ok: true, saved: true }),
      error => sendResponse({ ok: false, error: String(error?.message || error) })
    );
    return true;
  }

  if (message?.type === "FLOWBATCH_VOICE_SETTINGS_SET") {
    if (!dashboardBaseUrl(sender)) {
      sendResponse({ ok: false, error: "TTS-настройки принимаются только из локального интерфейса FlowBatch Studio." });
      return false;
    }
    let settings;
    try {
      settings = sanitizeVoiceSettings(message.settings);
    } catch (error) {
      sendResponse({ ok: false, error: String(error?.message || error) });
      return false;
    }
    chrome.storage.local.set({ [VOICE_SETTINGS_KEY]: settings }).then(
      () => sendResponse({ ok: true, saved: true }),
      error => sendResponse({ ok: false, error: String(error?.message || error) })
    );
    return true;
  }

  if (message?.type === "FLOWBATCH_TRUSTED_CLICK" || message?.type === "FLOWBATCH_TTS_TRUSTED_CLICK") {
    const target = message.type === "FLOWBATCH_TRUSTED_CLICK" ? "flow" : "aistudio";
    sendTrustedClick(message, sender, target).then(
      result => sendResponse(result),
      error => sendResponse({ ok: false, dispatched: false, error: String(error?.message || error) })
    );
    return true;
  }

  const queueTypes = [
    "FLOW_START", "FLOW_STOP", "FLOW_NEXT", "FLOW_STATUS", "FLOW_CAPTURE_IMAGE", "FLOW_REPORT", "FLOW_RETRY", "FLOW_REQUEUE", "FLOW_LOG", "FLOW_DIAGNOSTIC",
    "VOICE_PLAN", "VOICE_START", "VOICE_SETTINGS_GET", "VOICE_NEXT", "VOICE_STATUS", "VOICE_REPORT", "VOICE_REPORT_BATCH", "VOICE_REQUEUE", "VOICE_STOP", "VOICE_RETRY", "VOICE_CONTINUE"
  ];
  if (!message || !queueTypes.includes(message.type)) {
    return false;
  }

  const senderUrl = sender?.url || sender?.tab?.url || "";
  if (message.type.startsWith("FLOW_") && !isFlowTabUrl(senderUrl)) {
    sendResponse({ ok: false, error: "Управление очередью Flow разрешено только из видимой вкладки Google Flow." });
    return false;
  }
  if (message.type.startsWith("VOICE_") && !isAiStudioTabUrl(senderUrl)) {
    sendResponse({ ok: false, error: "Управление очередью AI Studio разрешено только из видимой вкладки Google AI Studio." });
    return false;
  }

  const task = async () => {
    if (message.type === "FLOW_START") {
      await ensureAccountGate("flow");
      return localApi("/api/flow/queue", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(message.result || {})
      });
    }
    if (message.type === "FLOW_LOG") {
      return localApi("/api/flow/log", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(message.result || {})
      });
    }
    if (message.type === "FLOW_DIAGNOSTIC") {
      const payload = { ...(message.result || {}), url: senderUrl };
      if (!payload.screenshot && sender?.tab) {
        try {
          payload.screenshot = await captureScreenshotTab(sender.tab);
        } catch (_) {}
      }
      return localApi("/api/flow/diagnostic", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
    }
    if (message.type === "FLOW_STOP") {
      return localApi("/api/flow/stop", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    }
    if (message.type === "FLOW_CAPTURE_IMAGE") {
      return captureFlowImage(message.result || {}, sender);
    }
    if (message.type === "FLOW_NEXT") {
      return localApi("/api/flow/next");
    }
    if (message.type === "FLOW_GET_REFERENCE") {
      return localApi("/api/flow/reference");
    }
    if (message.type === "FLOW_STATUS") {
      return localApi("/api/flow/status");
    }
    if (message.type === "FLOW_REQUEUE") {
      return localApi("/api/flow/requeue", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(message.result || {})
      });
    }
    if (message.type === "FLOW_REPORT") {
      return localApi("/api/flow/report", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(message.result || {})
      });
    }
    if (message.type === "VOICE_SETTINGS_GET") {
      const stored = await chrome.storage.local.get(VOICE_SETTINGS_KEY);
      let settings = null;
      if (stored?.[VOICE_SETTINGS_KEY]) settings = sanitizeVoiceSettings(stored[VOICE_SETTINGS_KEY]);
      return { settings };
    }
    if (message.type === "VOICE_PLAN") {
      const stored = await chrome.storage.local.get(VOICE_SETTINGS_KEY);
      if (!stored?.[VOICE_SETTINGS_KEY]) throw new Error("Сначала синхронизируйте TTS-настройки в локальном интерфейсе FlowBatch Studio.");
      const settings = sanitizeVoiceSettings(stored[VOICE_SETTINGS_KEY]);
      return localApi("/api/voice/plan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(settings)
      });
    }
    if (message.type === "VOICE_START") {
      await ensureAccountGate("aistudio");
      const stored = await chrome.storage.local.get(VOICE_SETTINGS_KEY);
      if (!stored?.[VOICE_SETTINGS_KEY]) throw new Error("Сначала синхронизируйте TTS-настройки в локальном интерфейсе FlowBatch Studio.");
      const settings = sanitizeVoiceSettings(stored[VOICE_SETTINGS_KEY]);
      const planToken = String(message.result?.plan_token || "");
      if (!planToken) throw new Error("Сначала просмотрите количество TTS-запросов и диапазоны сцен.");
      return localApi("/api/voice/queue", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...settings, plan_token: planToken })
      });
    }
    if (message.type === "VOICE_NEXT") return localApi("/api/voice/next");
    if (message.type === "VOICE_STATUS") return localApi("/api/voice/status");
    if (message.type === "VOICE_REPORT") {
      return localApi("/api/voice/report", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(message.result || {})
      });
    }
    if (message.type === "VOICE_REQUEUE") {
      return localApi("/api/voice/requeue", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(message.result || {})
      });
    }
    if (message.type === "VOICE_REPORT_BATCH") {
      return localApi("/api/voice/report-batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(message.result || {})
      });
    }
    if (message.type === "VOICE_STOP") {
      return localApi("/api/voice/stop", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    }
    if (message.type === "VOICE_RETRY") {
      await ensureAccountGate("aistudio");
      return localApi("/api/voice/retry", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    }
    if (message.type === "VOICE_CONTINUE") {
      await ensureAccountGate("aistudio");
      return localApi("/api/voice/continue", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    }
    if (message.type === "FLOW_RETRY") {
      await ensureAccountGate("flow");
      return localApi("/api/flow/retry", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}"
      });
    }
    throw new Error("Неизвестное сообщение очереди FlowBatch.");
  };

  task().then(
    data => sendResponse({ ok: true, data }),
    error => sendResponse({ ok: false, error: String(error?.message || error) })
  );
  return true;
});
