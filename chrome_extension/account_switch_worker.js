const FLOWBATCH_ACCOUNT_SWITCH_KEY = "flowbatchAccountSwitchPending";
const FLOWBATCH_ACCOUNT_SWITCH_TERMINAL = new Set(["selected", "already_active", "not_found", "ambiguous", "error"]);

function flowbatchIsDashboardSender(sender) {
  const url = String(sender?.url || sender?.tab?.url || "");
  return /^http:\/\/127\.0\.0\.1:(?:8765|8766|8767|8768|8769|8770|8080)\//i.test(url);
}

function flowbatchIsGoogleAccountsUrl(value) {
  return /^https:\/\/accounts\.google\.com\//i.test(String(value || ""));
}

function flowbatchIsLinkedChooserSender(sender, record) {
  const tabId = sender?.tab?.id;
  return Number.isInteger(tabId) && (
    tabId === record.tabId || tabId === record.chooserTabId || sender?.tab?.openerTabId === record.tabId
  );
}

function flowbatchIsServiceUrl(value, service) {
  const url = String(value || "");
  if (service === "flow") return /^https:\/\/(?:labs\.google\/fx\/tools\/flow|flow\.google\.com)(?:[/?#]|$)/i.test(url);
  return /^https:\/\/aistudio\.google\.com\//i.test(url);
}

function flowbatchEmailIsValid(value) {
  const email = String(value || "").trim();
  return email.length <= 254 && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email);
}

function flowbatchAccountPageUrl(service, requestedUrl) {
  try {
    const url = new URL(String(requestedUrl || ""));
    if (service === "flow" && url.protocol === "https:" && (url.hostname === "flow.google.com" || (url.hostname === "labs.google" && url.pathname.startsWith("/fx/tools/flow")))) return url.href;
    if (service === "aistudio" && url.protocol === "https:" && url.hostname === "aistudio.google.com") return url.href;
  } catch (_) {}
  return service === "flow" ? "https://flow.google.com/" : "https://aistudio.google.com/generate-speech?model=gemini-2.5-pro-preview-tts";
}

async function flowbatchReadPendingAccountSwitch() {
  const values = await chrome.storage.session.get(FLOWBATCH_ACCOUNT_SWITCH_KEY);
  return values[FLOWBATCH_ACCOUNT_SWITCH_KEY] || null;
}

async function flowbatchWritePendingAccountSwitch(record) {
  await chrome.storage.session.set({ [FLOWBATCH_ACCOUNT_SWITCH_KEY]: record });
  return record;
}

async function flowbatchSendBeginWhenReady(tabId, message) {
  const deadline = Date.now() + 30000;
  let lastError = "Вкладка сервиса ещё загружается.";
  while (Date.now() < deadline) {
    try {
      const tab = await chrome.tabs.get(tabId);
      if (tab.status === "complete") {
        const response = await chrome.tabs.sendMessage(tabId, message);
        if (response?.ok && response?.started) return response;
        if (response?.error) throw new Error(response.error);
        if (response) return response;
      }
    } catch (error) {
      lastError = String(error?.message || error);
    }
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  throw new Error(`Не удалось подключиться к видимой вкладке сервиса: ${lastError}`);
}

async function flowbatchBeginAccountSwitch(message, sender) {
  if (!flowbatchIsDashboardSender(sender)) throw new Error("Переключение разрешено только из локального интерфейса FlowBatch Studio.");
  const service = message?.service === "flow" ? "flow" : message?.service === "aistudio" ? "aistudio" : "";
  const email = String(message?.email || "").trim();
  const requestId = String(message?.requestId || "").slice(0, 120);
  if (!service || !requestId || !flowbatchEmailIsValid(email)) throw new Error("Укажите корректный адрес email и сервис для переключения.");

  const previous = await flowbatchReadPendingAccountSwitch();
  if (previous && !previous.done && Date.now() - Number(previous.createdAt || 0) < 120000) {
    throw new Error("Переключение аккаунта уже выполняется. Дождитесь его результата перед новой попыткой.");
  }

  const patterns = service === "flow"
    ? ["https://flow.google.com/*", "https://labs.google/fx/tools/flow*"]
    : ["https://aistudio.google.com/*"];
  const existingTabs = await chrome.tabs.query({ url: patterns });
  existingTabs.sort((left, right) => Number(Boolean(right.active)) - Number(Boolean(left.active)) || Number(right.lastAccessed || 0) - Number(left.lastAccessed || 0));
  let tab = existingTabs[0] || null;
  const requestedPageUrl = flowbatchAccountPageUrl(service, message?.pageUrl);
  if (tab && Number.isInteger(tab.id)) {
    const tabUpdate = { active: true };
    if (service === "aistudio" && requestedPageUrl && tab.url !== requestedPageUrl) tabUpdate.url = requestedPageUrl;
    await chrome.tabs.update(tab.id, tabUpdate);
    if (tabUpdate.url) tab = await chrome.tabs.get(tab.id);
  } else {
    tab = await chrome.tabs.create({ url: requestedPageUrl, active: true });
  }
  if (!Number.isInteger(tab?.id)) throw new Error("Chrome не вернул вкладку для переключения аккаунта.");

  const record = {
    requestId,
    service,
    email,
    tabId: tab.id,
    chooserTabId: null,
    status: "opening_service",
    message: "Открываю видимую вкладку выбранного сервиса.",
    done: false,
    createdAt: Date.now(),
    updatedAt: Date.now()
  };
  await flowbatchWritePendingAccountSwitch(record);

  try {
    await flowbatchSendBeginWhenReady(tab.id, {
      type: "FLOWBATCH_ACCOUNT_SWITCH_BEGIN",
      requestId,
      service,
      email
    });
  } catch (error) {
    await flowbatchWritePendingAccountSwitch({
      ...record,
      status: "error",
      message: String(error?.message || error),
      done: true,
      updatedAt: Date.now()
    });
    throw error;
  }
  return { ok: true, requestId, service, email, tabId: tab.id };
}

async function flowbatchGetAccountSwitchStatus(message, sender) {
  if (!flowbatchIsDashboardSender(sender)) throw new Error("Статус доступен только локальному интерфейсу FlowBatch Studio.");
  const record = await flowbatchReadPendingAccountSwitch();
  if (!record || String(message?.requestId || "") !== String(record.requestId || "")) {
    throw new Error("Запрос переключения аккаунта не найден или уже заменён.");
  }
  const response = {
    ok: true,
    requestId: record.requestId,
    service: record.service,
    status: record.status,
    message: record.message,
    done: Boolean(record.done),
    updatedAt: record.updatedAt
  };
  if (record.done && record.email) await flowbatchWritePendingAccountSwitch({ ...record, email: "" });
  return response;
}

async function flowbatchGetChooserTarget(sender) {
  const senderUrl = sender?.url || sender?.tab?.url || "";
  const tabId = sender?.tab?.id;
  if (!flowbatchIsGoogleAccountsUrl(senderUrl) || !Number.isInteger(tabId)) return { ok: false, pending: false };
  const record = await flowbatchReadPendingAccountSwitch();
  if (!record || record.done || record.status !== "awaiting_chooser") return { ok: true, pending: false };
  if (!flowbatchIsLinkedChooserSender(sender, record)) return { ok: true, pending: false };
  if (tabId !== record.tabId && record.chooserTabId !== tabId) {
    if (record.chooserTabId !== null && record.chooserTabId !== undefined) return { ok: true, pending: false };
    record.chooserTabId = tabId;
    record.updatedAt = Date.now();
    await flowbatchWritePendingAccountSwitch(record);
  }
  return {
    ok: true,
    pending: true,
    requestId: record.requestId,
    service: record.service,
    email: record.email
  };
}

async function flowbatchUpdateAccountSwitch(message, sender) {
  const senderUrl = sender?.url || sender?.tab?.url || "";
  const tabId = sender?.tab?.id;
  const requestId = String(message?.requestId || "");
  const status = String(message?.status || "");
  const allowedStatuses = new Set([
    "opening_profile", "opening_chooser", "awaiting_chooser", "checking_chooser",
    "target_found", "selected", "already_active", "not_found", "ambiguous", "error"
  ]);
  if (!Number.isInteger(tabId) || !allowedStatuses.has(status)) throw new Error("Некорректное обновление статуса переключения аккаунта.");
  const record = await flowbatchReadPendingAccountSwitch();
  if (!record || requestId !== record.requestId || record.done) return { ok: false, error: "Запрос переключения не активен." };

  if (flowbatchIsGoogleAccountsUrl(senderUrl)) {
    if (!flowbatchIsLinkedChooserSender(sender, record)) throw new Error("Обновление пришло не из связанной вкладки Google account chooser.");
    if (tabId !== record.tabId && record.chooserTabId !== tabId) {
      if (record.chooserTabId !== null && record.chooserTabId !== undefined) throw new Error("Обновление пришло не из связанной вкладки Google account chooser.");
      record.chooserTabId = tabId;
    }
  } else if (!flowbatchIsServiceUrl(senderUrl, record.service) || tabId !== record.tabId) {
    throw new Error("Переключение разрешено только в исходной вкладке Flow или AI Studio и связанном Google account chooser.");
  }

  record.status = status;
  const rawMessage = String(message?.message || "").slice(0, 600);
  record.message = record.email ? rawMessage.replaceAll(record.email, "[указанный email]") : rawMessage;
  record.done = FLOWBATCH_ACCOUNT_SWITCH_TERMINAL.has(status);
  if (record.done) record.email = "";
  record.updatedAt = Date.now();
  await flowbatchWritePendingAccountSwitch(record);
  return { ok: true, status: record.status, done: record.done };
}

async function flowbatchSendAccountChooserClick(message, sender) {
  const tabId = sender?.tab?.id;
  const senderUrl = sender?.url || sender?.tab?.url || "";
  if (!Number.isInteger(tabId) || !flowbatchIsGoogleAccountsUrl(senderUrl)) {
    throw new Error("Отладочный клик разрешён только по видимой записи в accounts.google.com.");
  }
  const pending = await flowbatchReadPendingAccountSwitch();
  if (!pending || pending.done || String(message?.requestId || "") !== String(pending.requestId || "") || !flowbatchIsLinkedChooserSender(sender, pending) || !["awaiting_chooser", "checking_chooser", "target_found"].includes(pending.status)) {
    throw new Error("Нет активного операторского запроса для этой строки в Google account chooser.");
  }
  if (!Number.isFinite(message.x) || !Number.isFinite(message.y) || message.x < 0 || message.y < 0) {
    throw new Error("Не заданы корректные координаты точного email в Google account chooser.");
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
    await new Promise(resolve => setTimeout(resolve, 12));
    await chrome.debugger.sendCommand({ tabId }, "Input.dispatchMouseEvent", {
      type: "mousePressed", x: message.x, y: message.y, button: "left", buttons: 1, clickCount: 1
    });
    mousePressed = true;
    await chrome.debugger.sendCommand({ tabId }, "Input.dispatchMouseEvent", {
      type: "mouseReleased", x: message.x, y: message.y, button: "left", buttons: 0, clickCount: 1
    });
    mouseReleased = true;
    pending.status = "selected";
    pending.message = "Отправлен видимый клик только по точной строке с указанным email; очередь не запускалась.";
    pending.done = true;
    pending.email = "";
    pending.updatedAt = Date.now();
    await flowbatchWritePendingAccountSwitch(pending);
    return { ok: true, dispatched: true, method: "chrome.debugger/Input.dispatchMouseEvent", x: message.x, y: message.y };
  } catch (error) {
    return {
      ok: false,
      dispatched: mousePressed || mouseReleased,
      error: String(error?.message || error),
      hint: "Закройте DevTools для вкладки account chooser, перезагрузите расширение и подтвердите разрешение «Отладка»."
    };
  } finally {
    if (attached) {
      try { await chrome.debugger.detach({ tabId }); } catch (_) {}
    }
  }
}

async function flowbatchSendServiceAccountClick(message, sender) {
  const tabId = sender?.tab?.id;
  const senderUrl = sender?.url || sender?.tab?.url || "";
  const pending = await flowbatchReadPendingAccountSwitch();
  if (!Number.isInteger(tabId) || !pending || pending.done || String(message?.requestId || "") !== String(pending.requestId || "") || tabId !== pending.tabId || !flowbatchIsServiceUrl(senderUrl, pending.service) || pending.status !== "target_found") {
    throw new Error("Нет активного запроса выбора точной строки для этой вкладки сервиса.");
  }
  if (!Number.isFinite(message.x) || !Number.isFinite(message.y) || message.x < 0 || message.y < 0) {
    throw new Error("Не заданы корректные координаты точной email-строки.");
  }
  let attached = false;
  let mousePressed = false;
  let mouseReleased = false;
  try {
    await chrome.debugger.attach({ tabId }, "1.3");
    attached = true;
    await chrome.debugger.sendCommand({ tabId }, "Input.dispatchMouseEvent", { type: "mouseMoved", x: message.x, y: message.y, button: "none" });
    await new Promise(resolve => setTimeout(resolve, pending.service === "aistudio" ? 8 : 60));
    await chrome.debugger.sendCommand({ tabId }, "Input.dispatchMouseEvent", { type: "mousePressed", x: message.x, y: message.y, button: "left", buttons: 1, clickCount: 1 });
    mousePressed = true;
    await chrome.debugger.sendCommand({ tabId }, "Input.dispatchMouseEvent", { type: "mouseReleased", x: message.x, y: message.y, button: "left", buttons: 0, clickCount: 1 });
    mouseReleased = true;
    pending.status = "selected";
    pending.message = "Отправлен видимый клик только по точной строке с указанным email; очередь не запускалась.";
    pending.done = true;
    pending.email = "";
    pending.updatedAt = Date.now();
    await flowbatchWritePendingAccountSwitch(pending);
    return { ok: true, dispatched: true, method: "chrome.debugger/Input.dispatchMouseEvent", x: message.x, y: message.y };
  } catch (error) {
    return { ok: false, dispatched: mousePressed || mouseReleased, error: String(error?.message || error), hint: "Закройте DevTools, перезагрузите расширение и подтвердите разрешение «Отладка»." };
  } finally {
    if (attached) {
      try { await chrome.debugger.detach({ tabId }); } catch (_) {}
    }
  }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type === "FLOWBATCH_ACCOUNT_SWITCH_START") {
    flowbatchBeginAccountSwitch(message, sender).then(
      result => sendResponse(result),
      error => sendResponse({ ok: false, error: String(error?.message || error) })
    );
    return true;
  }
  if (message?.type === "FLOWBATCH_ACCOUNT_SWITCH_STATUS") {
    flowbatchGetAccountSwitchStatus(message, sender).then(
      result => sendResponse(result),
      error => sendResponse({ ok: false, error: String(error?.message || error) })
    );
    return true;
  }
  if (message?.type === "FLOWBATCH_ACCOUNT_SWITCH_GET_TARGET") {
    flowbatchGetChooserTarget(sender).then(
      result => sendResponse(result),
      error => sendResponse({ ok: false, error: String(error?.message || error), pending: false })
    );
    return true;
  }
  if (message?.type === "FLOWBATCH_ACCOUNT_SWITCH_UPDATE") {
    flowbatchUpdateAccountSwitch(message, sender).then(
      result => sendResponse(result),
      error => sendResponse({ ok: false, error: String(error?.message || error) })
    );
    return true;
  }
  if (message?.type === "FLOWBATCH_ACCOUNT_CHOOSER_TRUSTED_CLICK") {
    flowbatchSendAccountChooserClick(message, sender).then(
      result => sendResponse(result),
      error => sendResponse({ ok: false, dispatched: false, rejectFallback: true, error: String(error?.message || error) })
    );
    return true;
  }
  if (message?.type === "FLOWBATCH_ACCOUNT_SWITCH_SERVICE_SELECT_CLICK") {
    flowbatchSendServiceAccountClick(message, sender).then(
      result => sendResponse(result),
      error => sendResponse({ ok: false, dispatched: false, rejectFallback: true, error: String(error?.message || error) })
    );
    return true;
  }
  return false;
});
