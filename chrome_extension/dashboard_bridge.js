(() => {
  "use strict";
  if (location.protocol !== "http:" || location.hostname !== "127.0.0.1" || !["8765", "8766", "8767", "8768", "8769", "8770", "8080"].includes(location.port)) return;

  const REQUEST_SOURCE = "flowbatch-dashboard-account-switch";
  const RESPONSE_SOURCE = "flowbatch-extension-account-switch";
  const VOICE_SETTINGS_SOURCE = "flowbatch-dashboard-voice-settings";
  const ACCOUNT_GATE_SOURCE = "flowbatch-dashboard-account-gate";
  const BRIDGE_READY_SOURCE = "flowbatch-extension-bridge";
  const PIPELINE_SOURCE = "flowbatch-dashboard-pipeline";

  chrome.runtime.sendMessage({ type: "FLOWBATCH_SET_SERVER_URL" }, response => {
    if (chrome.runtime.lastError || !response?.ok) console.warn("FlowBatch extension could not register the local server port.");
    window.postMessage({ source: BRIDGE_READY_SOURCE, action: "ready" }, location.origin);
  });
  const ACTIONS = new Map([
    ["start", "FLOWBATCH_ACCOUNT_SWITCH_START"],
    ["status", "FLOWBATCH_ACCOUNT_SWITCH_STATUS"]
  ]);

  window.addEventListener("message", event => {
    if (event.source !== window || event.origin !== location.origin) return;
    const request = event.data;
    if (request?.source === VOICE_SETTINGS_SOURCE && request.action === "set") {
      chrome.runtime.sendMessage({ type: "FLOWBATCH_VOICE_SETTINGS_SET", settings: request.settings }, response => {
        if (chrome.runtime.lastError || !response?.ok) console.warn("FlowBatch TTS settings could not be synchronized with the extension.");
      });
      return;
    }
    if (request?.source === PIPELINE_SOURCE && request.action === "kick") {
      chrome.runtime.sendMessage({ type: "FLOWBATCH_PIPELINE_KICK" }, () => void chrome.runtime.lastError);
      return;
    }
    if (request?.source === ACCOUNT_GATE_SOURCE && request.action === "set") {
      chrome.runtime.sendMessage({ type: "FLOWBATCH_ACCOUNT_GATE_SET", gate: request.gate }, response => {
        if (chrome.runtime.lastError || !response?.ok) console.warn("FlowBatch account-switch gate could not be synchronized with the extension.");
      });
      return;
    }
    if (!request || request.source !== REQUEST_SOURCE || !ACTIONS.has(request.action)) return;

    const message = {
      type: ACTIONS.get(request.action),
      requestId: String(request.requestId || "").slice(0, 120)
    };
    if (request.action === "start") {
      message.service = request.service;
      message.email = request.email;
      message.pageUrl = request.pageUrl;
    }

    chrome.runtime.sendMessage(message, response => {
      const runtimeError = chrome.runtime.lastError;
      window.postMessage({
        source: RESPONSE_SOURCE,
        correlationId: String(request.correlationId || ""),
        response: runtimeError
          ? { ok: false, error: runtimeError.message || "Chrome extension message failed." }
          : (response || { ok: false, error: "Chrome extension returned no response." })
      }, location.origin);
    });
  });
})();
