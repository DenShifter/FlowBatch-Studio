(() => {
  if (window.__flowBatchConnectorLoaded) return;
  window.__flowBatchConnectorLoaded = true;

  const host = document.createElement("div");
  host.id = "flowbatch-studio-connector";
  host.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:2147483647";
  const shadow = host.attachShadow({ mode: "open" });
  shadow.innerHTML = `
    <style>
      *{box-sizing:border-box;font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
      .card{width:318px;max-width:calc(100vw - 28px);border:1px solid #303944;border-radius:16px;background:#10141beF;color:#eef2f7;box-shadow:0 18px 60px #0009;overflow:hidden;backdrop-filter:blur(14px)}
      .head{display:flex;align-items:center;gap:10px;padding:12px 14px;background:linear-gradient(120deg,#1b241a,#141920);border-bottom:1px solid #28313c;cursor:move;touch-action:none;user-select:none}
      .move{border:0;background:transparent;color:#8995a3;font-size:15px;line-height:1;cursor:grab;padding:2px 3px;touch-action:none;user-select:none}
      .move:active{cursor:grabbing}
      .mark{width:25px;height:25px;display:grid;place-items:center;border-radius:8px;background:#c0f66a;color:#17210e;font-size:15px;font-weight:900}
      .title{font-size:12px;font-weight:760;letter-spacing:.1px;flex:1}
      .led{width:7px;height:7px;border-radius:50%;background:#687383;box-shadow:0 0 0 transparent;flex:0 0 auto}
      .led.on{background:#94e583;box-shadow:0 0 9px #94e58380}
      .fold{border:0;background:transparent;color:#99a4b1;font-size:16px;cursor:pointer;padding:0 2px}
      .body{padding:13px 14px 14px}
      .status{font-size:12px;font-weight:690;line-height:1.45;color:#e9f1dd}
      .detail{font-size:10px;line-height:1.55;color:#929eac;margin-top:5px;overflow-wrap:anywhere}
      .meter{display:flex;gap:12px;margin-top:11px;padding:9px 10px;border:1px solid #242d38;border-radius:9px;background:#151a22;color:#aeb8c5;font-size:10px}
      .meter b{color:#dce7c8;font-weight:750}
      .meter.timer{margin-top:7px;color:#9aa6b4}.meter.timer b{color:#c0f66a}
      .scene{margin-top:9px;font-size:10px;color:#b8c6a6;min-height:13px}
      .buttons{display:flex;gap:7px;flex-wrap:wrap;margin-top:11px}
      button.action{border:1px solid #3b4652;background:#1b222b;color:#d7e7be;border-radius:8px;padding:7px 9px;font-size:10px;font-weight:720;cursor:pointer}
      button.action:disabled{opacity:.45;cursor:not-allowed}
      button.action:hover{border-color:#9acb69;background:#202b20}
      button.action.primary{border-color:#a6d85e;background:#c0f66a;color:#18220f}
      button.action.warn{color:#f5bdad;border-color:#744b42}
      button[hidden]{display:none!important}
      .foot{margin-top:10px;padding-top:9px;border-top:1px solid #252d37;color:#687483;font-size:9px;line-height:1.45}
      .card.collapsed .body{display:none}
      .card.collapsed{width:auto;min-width:210px}
    </style>
    <div class="card" id="card">
      <div class="head"><span class="mark">F</span><button class="move" id="move" title="Переместить панель" aria-label="Перетащить панель">⠿</button><span class="title">FlowBatch · Google Flow</span><span class="led" id="led"></span><button class="fold" id="fold" title="Свернуть">−</button></div>
      <div class="body">
        <div class="status" id="status">Подключаюсь к FlowBatch…</div>
        <div class="detail" id="detail">Оставьте вкладку Flow открытой. После подтверждения нового результата расширение сохранит изображение в текущий проект.</div>
        <div class="meter"><span>Готово: <b id="done">0</b></span><span>В очереди: <b id="pending">0</b></span></div><div class="meter timer" id="timerRow"><span>Время: <b id="timerClock">00:00:00</b></span><span>Среднее: <b id="timerAvg">—</b></span><span>≈ осталось: <b id="timerEta">—</b></span></div>
        <div class="scene" id="scene"></div>
        <div class="buttons">
          <button class="action primary" id="startQueue">Запустить очередь</button>
          <button class="action warn" id="stopQueue" hidden title="Текущая уже отправленная генерация может завершиться; новые сцены не запускаются">Остановить очередь</button>
          <button class="action primary" id="retry" hidden>Повторить сцену</button>
          <button class="action" id="continue" hidden>Продолжить к следующей</button>
          <button class="action warn" id="requeue" hidden>Вернуть текущую в очередь</button>
        </div>
        <div class="foot">Перетащите панель за заголовок или значок ⠿ — позиция сохранится. Новые изображения сохраняются в текущий проект.</div>
      </div>
    </div>`;
  document.documentElement.appendChild(host);

  const $ = id => shadow.getElementById(id);
  const card = $("card");
  const statusNode = $("status");
  const detailNode = $("detail");
  const retryButton = $("retry");
  const startQueueButton = $("startQueue");
  const stopQueueButton = $("stopQueue");
  const moveButton = $("move");
  const head = shadow.querySelector(".head");
  const continueButton = $("continue");
  const requeueButton = $("requeue");
  let latestQueue = null;
  let heldPrompt = null;
  let processing = false;
  let polling = false;
  let stopRequested = false;
  let projectCreationAttempted = false;

  $("fold").addEventListener("click", () => {
    card.classList.toggle("collapsed");
    $("fold").textContent = card.classList.contains("collapsed") ? "+" : "−";
  });

  const PANEL_POSITION_KEY = "flowbatchPanelPosition";
  let panelDrag = null;

  function placePanel(left, top) {
    const rect = host.getBoundingClientRect();
    const maxLeft = Math.max(4, window.innerWidth - rect.width - 4);
    const maxTop = Math.max(4, window.innerHeight - rect.height - 4);
    host.style.left = `${Math.max(4, Math.min(maxLeft, left))}px`;
    host.style.top = `${Math.max(4, Math.min(maxTop, top))}px`;
    host.style.right = "auto";
    host.style.bottom = "auto";
  }

  function restorePanelPosition() {
    try {
      chrome.storage.local.get(PANEL_POSITION_KEY, stored => {
        if (chrome.runtime.lastError) return;
        const position = stored?.[PANEL_POSITION_KEY];
        if (Number.isFinite(position?.left) && Number.isFinite(position?.top)) {
          placePanel(position.left, position.top);
        }
      });
    } catch (_) {}
  }

  function savePanelPosition() {
    const rect = host.getBoundingClientRect();
    try {
      chrome.storage.local.set({ [PANEL_POSITION_KEY]: { left: rect.left, top: rect.top } });
    } catch (_) {}
  }

  function beginPanelDrag(event) {
    if (event.button !== 0) return;
    const rect = host.getBoundingClientRect();
    panelDrag = { pointerId: event.pointerId, offsetX: event.clientX - rect.left, offsetY: event.clientY - rect.top };
    placePanel(rect.left, rect.top);
    try { event.currentTarget.setPointerCapture(event.pointerId); } catch (_) {}
    event.preventDefault();
  }

  function movePanel(event) {
    if (!panelDrag || event.pointerId !== panelDrag.pointerId) return;
    placePanel(event.clientX - panelDrag.offsetX, event.clientY - panelDrag.offsetY);
  }

  function endPanelDrag(event) {
    if (!panelDrag || event.pointerId !== panelDrag.pointerId) return;
    panelDrag = null;
    savePanelPosition();
  }

  head.addEventListener("pointerdown", event => {
    if (event.target instanceof Element && event.target.closest("button")) return;
    beginPanelDrag(event);
  });
  moveButton.addEventListener("pointerdown", beginPanelDrag);
  window.addEventListener("pointermove", movePanel, true);
  window.addEventListener("pointerup", endPanelDrag, true);
  window.addEventListener("pointercancel", endPanelDrag, true);
  window.addEventListener("resize", () => {
    if (host.style.left && host.style.top) {
      const rect = host.getBoundingClientRect();
      placePanel(rect.left, rect.top);
      savePanelPosition();
    }
  });
  restorePanelPosition();

  function wait(ms) {
    return new Promise(resolve => setTimeout(resolve, ms));
  }

  function send(type, result) {
    return new Promise((resolve, reject) => {
      chrome.runtime.sendMessage({ type, result }, response => {
        const runtimeError = chrome.runtime.lastError;
        if (runtimeError) return reject(new Error(runtimeError.message));
        if (!response?.ok) return reject(new Error(response?.error || "Не удалось связаться с FlowBatch Studio."));
        resolve(response.data);
      });
    });
  }

  function showStatus(text, detail = "") {
    statusNode.textContent = text;
    if (detail) detailNode.textContent = detail;
  }

  function logFlowStep(number, stage, message = "") {
    send("FLOW_LOG", { number: number || null, stage: String(stage || "step"), message: String(message || "") })
      .catch(() => {});
  }

  async function saveFlowDiagnostic(number, stage, reason = "") {
    let htmlSnippet = "";
    try {
      const box = findPromptField() ? flowPromptBox(findPromptField()) : null;
      const bodyText = String(document.body?.innerText || "").slice(0, 6000);
      const boxHtml = box ? box.outerHTML.slice(0, 48000) : String(document.body?.innerHTML || "").slice(0, 48000);
      htmlSnippet = `<!-- visibleText:\n${bodyText.replace(/-->/g, "-- >")}\n-->\n${boxHtml}`;
    } catch (_) {}
    try {
      await send("FLOW_DIAGNOSTIC", {
        number: Number(number) || 0,
        stage: String(stage || "failure"),
        reason: String(reason || ""),
        html: htmlSnippet
      });
    } catch (_) {}
  }

  function blockingOverlayReason() {
    const modals = queryAllDeep("[role='dialog'][aria-modal='true'],[aria-modal='true'],.cdk-overlay-backdrop-showing")
      .filter(element => isVisible(element) && element.getRootNode() !== shadow && !host.contains(element));
    if (modals.length) {
      const text = String(modals[0].innerText || modals[0].textContent || "").replace(/\s+/g, " ").trim().slice(0, 90);
      return `открыто модальное окно/оверлей${text ? ` («${text}»)` : ""}`;
    }
    return "";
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

  function renderQueue(queue) {
    renderTimer(queue && queue.timer);
    // A run that starts from a stopped queue (automatic mode or the program) must not inherit a Stop press
    // from this tab, otherwise every new scene is reported as "stopped" right after the start.
    const wasActive = Boolean(latestQueue) && ["queued", "running"].includes(latestQueue.status);
    if (queue && ["queued", "running"].includes(queue.status) && !wasActive) stopRequested = false;
    latestQueue = queue;
    const queueActive = ["queued", "running"].includes(queue.status);
    startQueueButton.disabled = queueActive || Boolean(queue.current) || processing;
    stopQueueButton.hidden = !queueActive;
    stopQueueButton.disabled = false;
    if (["idle", "done", "done_with_errors"].includes(queue.status) && !processing) projectCreationAttempted = false;
    $("led").classList.toggle("on", true);
    $("done").textContent = String(queue.completed?.length || 0);
    $("pending").textContent = String(queue.pending || 0);
    if (queue.current) {
      $("scene").textContent = `Текущая сцена: ${String(queue.current).padStart(3, "0")}`;
    } else {
      $("scene").textContent = "";
    }
    if (!heldPrompt && queue.current && !processing) {
      requeueButton.hidden = false;
    } else {
      requeueButton.hidden = true;
    }
    if (queue.status === "stopped" && !processing) {
      showStatus("Очередь остановлена", queue.current
        ? "Уже отправленная генерация может завершиться. Перед повтором проверьте результат; новые сцены запускаться не будут."
        : "Новые сцены не запускаются. Чтобы начать очередь снова, используйте кнопку выше.");
    } else if (["done", "done_with_errors"].includes(queue.status)) {
      showStatus(
        queue.status === "done" ? "Очередь завершена" : "Очередь завершена с ошибками",
        queue.status === "done"
          ? "Новые изображения сохранены в assets/images_flow текущего проекта и связаны с номерами сцен."
          : "Проверьте ошибки FlowBatch; выполненные сцены сохранили изображения в проекте."
      );
    } else if (["queued", "running"].includes(queue.status) && !heldPrompt && !processing) {
      showStatus("Ожидаю следующую сцену…", "FlowBatch подготовит промпт и нажмёт кнопку генерации в image-композере. Успех засчитывается только после подтверждения Flow и нового результата.");
    } else if (queue.status === "idle" && !heldPrompt && !processing) {
      showStatus("Готов к очереди", "Запустите очередь сцен прямо здесь или в FlowBatch Studio.");
    }
  }

  function isVisible(element) {
    if (!element || !element.isConnected) return false;
    const style = getComputedStyle(element);
    if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) return false;
    const rect = element.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function queryAllDeep(selector, root = document) {
    const found = [...root.querySelectorAll(selector)];
    if (root.shadowRoot) found.push(...queryAllDeep(selector, root.shadowRoot));
    for (const element of [...root.querySelectorAll("*")]) {
      if (element.shadowRoot) found.push(...queryAllDeep(selector, element.shadowRoot));
    }
    return [...new Set(found)];
  }

  function labelText(element) {
    const values = [
      element.getAttribute("aria-label"),
      element.getAttribute("placeholder"),
      element.getAttribute("title"),
      element.getAttribute("data-testid"),
      element.getAttribute("name")
    ].filter(Boolean);
    if (element.id) {
      const root = element.getRootNode();
      const label = root.querySelector?.(`label[for="${CSS.escape(element.id)}"]`);
      if (label) values.push(label.innerText);
    }
    const parentLabel = element.closest("label");
    if (parentLabel) values.push(parentLabel.innerText);
    return values.join(" ").toLowerCase();
  }

  function flowPromptBox(element) {
    let node = element;
    while (node) {
      if (node.matches?.("flow-base-prompt-box")) return node;
      node = node.parentElement || node.getRootNode?.().host || null;
    }
    return null;
  }

  function withinFlowPromptBox(element) {
    return Boolean(flowPromptBox(element));
  }

  function hasImageGenerationModel(box) {
    let scope = box;
    for (let depth = 0; scope && depth < 3; depth++) {
      const text = queryAllDeep("*", scope)
        .filter(element => isVisible(element) && !element.matches("textarea,input,[contenteditable='true']"))
        .map(element => (element.innerText || element.textContent || "").trim())
        .filter(value => value && value.length <= 100)
        .join(" ");
      if (/nano\s*banana|\bimagen(?:\s*[0-9.]*)?\b|image\s*(?:model|generation)|модель\s+(?:изображений|картинок)/i.test(text)) return true;
      scope = scope.parentElement || scope.getRootNode?.().host || null;
      if (scope === document.body) break;
    }
    return false;
  }

  function withinAssistantSurface(element) {
    let node = element;
    while (node) {
      const signals = [
        node.tagName,
        node.getAttribute?.("aria-label"),
        node.getAttribute?.("data-testid"),
        node.getAttribute?.("data-test-id"),
        node.getAttribute?.("title"),
        node.getAttribute?.("class")
      ].filter(Boolean).join(" ").toLowerCase();
      if (/omni|assistant|chat|conversation|messag|помощник|сообщени|омни/i.test(signals)) return true;
      node = node.parentElement || node.getRootNode?.().host || null;
    }
    return false;
  }

  function findPromptField() {
    const selectors = "textarea,input:not([type]),input[type='text'],[contenteditable='true'],[role='textbox']";
    const candidates = queryAllDeep(selectors).filter(element => isVisible(element) && element.getRootNode() !== shadow && !host.contains(element) && !withinAssistantSurface(element));
    let best = null;
    let bestScore = 0;
    for (const element of candidates) {
      const label = labelText(element);
      let score = 0;
      if (/prompt|промпт|описани[ея]|опишите|введите текст|что вы хотите|what (?:do|would) you (?:like|want)|write (?:a|your)? ?(image|video|prompt)|enter (?:a|your)? ?(prompt|description)|text to (?:image|video)/i.test(label)) score += 12;
      if (/image|video|scene|idea|visual|create|изображ|картин|кадр|сцен/i.test(label)) score += 3;
      if (withinFlowPromptBox(element)) score += 8;
      if (element.matches("textarea")) score += 2;
      if (element.matches("[contenteditable='true'],[role='textbox']")) score += 1;
      if (/search|comment|caption|negative prompt|exclude|feedback|chat|omni|assistant|message|сообщен|помощник|поиск|коммент|подпись|исключ|обратная связь/i.test(label)) score -= 12;
      if (element.getAttribute("aria-disabled") === "true" || element.disabled) score = 0;
      if (score > bestScore) {
        best = element;
        bestScore = score;
      }
    }
    return bestScore >= 4 ? best : null;
  }

  function buttonLabel(button) {
    return [button.innerText, button.getAttribute("aria-label"), button.getAttribute("title"), button.getAttribute("data-testid")]
      .filter(Boolean).join(" ").replace(/\s+/g, " ").trim().toLowerCase();
  }

  function findNewFlowProjectButton() {
    const candidates = queryAllDeep("button,[role='button'],a[href]")
      .filter(element => isVisible(element) && element.getRootNode() !== shadow && !host.contains(element) && !withinAssistantSurface(element));
    for (const element of candidates) {
      const labels = [element.innerText, element.getAttribute("aria-label"), element.getAttribute("title"), element.getAttribute("data-testid")]
        .filter(Boolean).map(value => String(value).replace(/[+＋]/g, " ").replace(/\s+/g, " ").trim().toLowerCase());
      const exactNewProject = labels.some(value => /^(?:(?:add|create|создать|добавить)\s+)?(?:new project|новый проект)$/i.test(value));
      if (!exactNewProject) continue;
      // The home-screen CTA is centered in the project gallery. Ignore a possible sidebar action.
      const rect = element.getBoundingClientRect();
      if (rect.left < window.innerWidth * 0.18 || rect.top < window.innerHeight * 0.35) continue;
      if (element.disabled || element.getAttribute("aria-disabled") === "true") continue;
      return element;
    }
    return null;
  }

  async function clickVisibleFlowAction(button) {
    if (!button?.isConnected || !isVisible(button)) throw new Error("Кнопка запуска проекта Flow обновилась или не видна.");
    button.scrollIntoView({ block: "center", inline: "center" });
    await wait(120);
    const rect = button.getBoundingClientRect();
    if (!rect.width || !rect.height || !isVisible(button)) throw new Error("Кнопка создания проекта Flow не видна.");
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    const hit = document.elementFromPoint(x, y);
    if (!hit || (hit !== button && !button.contains(hit))) {
      throw new Error("Центр кнопки «Новый проект» перекрыт; безопасный клик отменён.");
    }
    const response = await new Promise((resolve, reject) => {
      chrome.runtime.sendMessage({ type: "FLOWBATCH_TRUSTED_CLICK", x, y }, result => {
        const error = chrome.runtime.lastError;
        if (error) return reject(new Error(error.message));
        resolve(result || { ok: false, dispatched: false, error: "Фоновый обработчик расширения не ответил." });
      });
    });
    if (response?.ok || response?.dispatched) return response;
    // The debugger explicitly confirms that it sent no mouse press, so a single visible DOM click is safe.
    button.click();
    return { ok: true, method: "DOM click fallback", fallbackReason: response?.error || "debugger unavailable" };
  }

  function findGenerateButton(allowDisabled = false, field = null) {
    const promptField = field || findPromptField();
    const promptBox = promptField ? flowPromptBox(promptField) : null;
    const imageModelSelected = hasImageGenerationModel(promptBox);
    const searchRoot = promptBox || document;
    const candidates = queryAllDeep("button,[role='button']", searchRoot)
      .filter(element => isVisible(element) && element.getRootNode() !== shadow && !host.contains(element) && !withinAssistantSurface(element));
    let best = null;
    let bestScore = 0;
    for (const button of candidates) {
      const label = buttonLabel(button);
      const inPromptBox = Boolean(promptBox && flowPromptBox(button) === promptBox);
      let score = 0;
      if (/\bgenerate\b|\bgeneration\b|iniciar.{0,24}generaci|generaci[oó]n|сгенерир|генерировать|начать генерац|запустить генерац|gerar/i.test(label)) score += 12;
      if (/\bcreate\s+(?:an?\s+)?(?:image|photo|picture)\b|создать\s+(?:изображение|фото|картин)/i.test(label)) score += 12;
      else if (/\bcreate\b|создать/i.test(label) && inPromptBox && imageModelSelected) score += 7;
      if (/image|изображ/i.test(label)) score += 4;
      if (inPromptBox) score += 4;

      const genericSend = /\b(?:send|submit)\b|send.{0,20}prompt|отправить|отправка|послать/i.test(label);
      const unrelatedAction = /chat|assistant|omni|message|сообщен|помощник|project|workspace|проект|folder|папк|account|аккаунт|edit|изменить|stop|cancel|отмен|download|скачать|settings|настройк|agent|агент/i.test(label);
      if (genericSend) score = inPromptBox && imageModelSelected ? Math.max(score, 12) : 0;
      if (!label && inPromptBox && imageModelSelected) {
        const buttonRect = button.getBoundingClientRect();
        const boxRect = promptBox.getBoundingClientRect();
        if (buttonRect.right >= boxRect.right - 72 && buttonRect.bottom >= boxRect.bottom - 72) score = Math.max(score, 12);
      }
      // Flow's send control is often a Material icon whose text is its ligature name, not "Generate".
      if (inPromptBox && /(?:^|\s)(?:arrow_forward|arrow_upward|send|north)(?:\s|$)/.test(label)) score = Math.max(score, 12);
      if (unrelatedAction || (/video|видео/i.test(label) && !/image|изображ/i.test(label))) score = 0;
      if (!allowDisabled && (button.disabled || button.getAttribute("aria-disabled") === "true")) score = 0;
      if (score > bestScore) {
        best = button;
        bestScore = score;
      }
    }
    return bestScore >= 7 ? best : null;
  }

  function setText(element, text) {
    element.focus();
    if (element instanceof HTMLTextAreaElement || element instanceof HTMLInputElement) {
      const prototype = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(prototype, "value")?.set;
      if (setter) setter.call(element, text);
      else element.value = text;
      element.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
      element.dispatchEvent(new Event("change", { bubbles: true }));
    } else {
      element.focus();
      try {
        document.execCommand("selectAll", false, null);
        document.execCommand("insertText", false, text);
      } catch (_) {}
      if ((element.innerText || element.textContent || "").trim() !== text.trim()) {
        element.textContent = text;
        element.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
      }
      element.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }

  function readText(element) {
    if (element instanceof HTMLTextAreaElement || element instanceof HTMLInputElement) return element.value || "";
    return element.innerText || element.textContent || "";
  }

  function normalizePromptText(value) {
    return String(value || "").normalize("NFC").replace(/\u00a0/g, " ").replace(/\s+/g, " ").trim();
  }

  function promptTextMatches(actual, expected) {
    return normalizePromptText(actual) === normalizePromptText(expected);
  }

  async function clickFlowGenerateButton(button, field, expectedPrompt) {
    // Flow can replace its composer nodes after a React state update. Re-query the live field
    // and button immediately before the click instead of trusting the element returned earlier.
    const liveField = findPromptField();
    const liveButton = findGenerateButton(true, liveField);
    if (!liveField?.isConnected || !promptTextMatches(readText(liveField), expectedPrompt)) {
      return { ok: false, dispatched: false, fallbackSafe: false, error: "Видимый текст поля Flow изменился при обновлении интерфейса; кнопка не нажата." };
    }
    if (liveButton?.isConnected) {
      field = liveField;
      button = liveButton;
    }
    if (!button?.isConnected || !field?.isConnected || button.disabled || button.getAttribute("aria-disabled") === "true") {
      return { ok: false, dispatched: false, fallbackSafe: false, error: "Актуальная кнопка отправки Flow не найдена или неактивна; кнопка не нажата." };
    }
    button.scrollIntoView({ block: "center", inline: "center" });
    await wait(120);
    const latestField = findPromptField();
    const latestButton = findGenerateButton(true, latestField);
    if (!latestField?.isConnected || !promptTextMatches(readText(latestField), expectedPrompt) || !latestButton?.isConnected || latestButton.disabled || latestButton.getAttribute("aria-disabled") === "true") {
      return { ok: false, dispatched: false, fallbackSafe: false, error: "Flow перестроил композер перед нажатием; актуальное поле или кнопка не подтверждены." };
    }
    field = latestField;
    button = latestButton;
    const rect = button.getBoundingClientRect();
    if (!rect.width || !rect.height || !isVisible(button)) {
      return { ok: false, dispatched: false, fallbackSafe: false, error: "Кнопка отправки не видна или имеет нулевой размер." };
    }
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    const hit = document.elementFromPoint(x, y);
    if (!hit || (hit !== button && !button.contains(hit))) {
      return { ok: false, dispatched: false, fallbackSafe: false, error: "Центр кнопки перекрыт другим элементом; безопасный клик отменён." };
    }
    return new Promise((resolve, reject) => {
      chrome.runtime.sendMessage({ type: "FLOWBATCH_TRUSTED_CLICK", x, y }, response => {
        const runtimeError = chrome.runtime.lastError;
        if (runtimeError) return reject(new Error(runtimeError.message));
        if (!response) return reject(new Error("Фоновый обработчик расширения не ответил; клик считается неоднозначным и не повторяется."));
        resolve(response);
      });
    });
  }

  async function waitForControls(item, timeoutMs = 90000) {
    if (item?.projectCreationAttempted) projectCreationAttempted = true;
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      if (latestQueue?.status === "stopped") throw new Error("Очередь остановлена пользователем.");
      const modalReason = blockingOverlayReason();
      if (modalReason) {
        showStatus("Ожидаю закрытия диалога на странице Flow…", `Причина ожидания: ${modalReason}.`);
        await wait(600);
        continue;
      }
      if (flowActivityVisible()) {
        showStatus("Ожидаю завершения предыдущей генерации Flow…", "Защита от параллельного запуска: жду разблокировки композера.");
        await wait(600);
        continue;
      }
      const field = findPromptField();
      const fieldEnabled = field && !field.disabled && field.getAttribute("aria-disabled") !== "true";
      // Flow often disables its submit control until a prompt is present.
      const button = findGenerateButton(true, field);
      if (field && fieldEnabled && button) return { field, button };
      if (!field && !projectCreationAttempted) {
        const newProjectButton = findNewFlowProjectButton();
        if (newProjectButton) {
          // Mark before dispatch: an uncertain reply must never cause an automatic second click.
          projectCreationAttempted = true;
          if (item) item.projectCreationAttempted = true;
          showStatus("Открываю новый проект Google Flow…", "Нажимаю видимую кнопку «Новый проект» один раз, затем жду экран генерации изображения.");
          await clickVisibleFlowAction(newProjectButton);
          await wait(1000);
          continue;
        }
      }
      showStatus(
        projectCreationAttempted
          ? "Жду экран проекта Flow…"
          : "Ищу поле генерации изображения…",
        projectCreationAttempted
          ? "Кнопка «Новый проект» уже нажата один раз. Жду, пока Flow откроет композер; повторно проект не создаю."
          : "Если открыт начальный экран Flow, приложение само нажмёт видимую кнопку «Новый проект». Поле чата Omni намеренно не используется."
      );
      await wait(1000);
    }
    throw new Error(
      projectCreationAttempted
        ? "Кнопка «Новый проект» нажата один раз, но Flow не открыл поле генерации за 90 секунд. Автоматически повторно проект не создавал; проверьте страницу и нажмите «Повторить сцену» только если новый проект не открылся."
        : "Не нашёл поле генерации изображения или кнопку создания. Откройте режим генерации изображений в Flow; поле чата Omni не подходит."
    );
  }

  async function waitForReadyToSubmit(prompt, timeoutMs = 15000) {
    const startedAt = Date.now();
    const expected = normalizePromptText(prompt);
    let lastReason = "кнопка отправки Flow не найдена в композере";
    let emptyRefillCount = 0;
    await wait(350); // Short React/SPA settle pause so button state updates after setText
    while (Date.now() - startedAt < timeoutMs) {
      if (latestQueue?.status === "stopped") throw new Error("Очередь остановлена пользователем.");
      const modalReason = blockingOverlayReason();
      if (modalReason) {
        lastReason = modalReason;
        await wait(300);
        continue;
      }
      const field = findPromptField();
      const button = findGenerateButton(true, field);
      const value = field ? normalizePromptText(readText(field)) : "";
      if (field && !value && emptyRefillCount < 2) {
        emptyRefillCount += 1;
        setText(field, prompt);
        await wait(350);
        continue;
      }
      if (field && value && value !== expected) {
        throw new Error("Поле Flow изменилось после ввода; промпт не отправлен, чтобы не создать не ту сцену.");
      }
      if (!field) lastReason = "поле промпта Flow не найдено";
      else if (field.disabled || field.getAttribute("aria-disabled") === "true") lastReason = "поле промпта Flow временно заблокировано";
      else if (value !== expected) lastReason = "текст в поле Flow ещё не совпал с промптом";
      else if (!button) lastReason = "кнопка отправки Flow не найдена в композере";
      else if (button.disabled || button.getAttribute("aria-disabled") === "true") lastReason = `кнопка «${buttonLabel(button) || "без названия"}» неактивна`;
      if (field && value === expected && button && !button.disabled && button.getAttribute("aria-disabled") !== "true") {
        // Confirm again against the current DOM; Flow may replace the composer during state updates.
        const liveField = findPromptField();
        const liveButton = findGenerateButton(true, liveField);
        if (liveField?.isConnected && promptTextMatches(readText(liveField), prompt) && liveButton?.isConnected && !liveButton.disabled && liveButton.getAttribute("aria-disabled") !== "true" && !blockingOverlayReason()) {
          return { field: liveField, button: liveButton };
        }
        lastReason = "Flow перестроил композер после ввода";
      }
      await wait(300);
    }
    throw new Error(`Промпт в поле Flow есть, но ${lastReason}. Генерацию не нажимал.`);
  }

  function visibleImageCandidates() {
    const values = [];
    for (const image of queryAllDeep("img").filter(element => element.getRootNode() !== shadow && !host.contains(element))) {
      // Ignore icons, avatars, and other small UI art; only count full-size visible image results.
      if (!isVisible(image) || image.naturalWidth < 256 || image.naturalHeight < 256) continue;
      const url = image.currentSrc || image.src || image.getAttribute("data-src");
      if (!url) continue;
      const signatureUrl = url.startsWith("data:") ? `${url.slice(0, 64)}:${url.length}` : url;
      values.push({
        signature: `img:${image.naturalWidth}x${image.naturalHeight}:${signatureUrl}`,
        url,
        width: image.naturalWidth,
        height: image.naturalHeight
      });
    }
    return values;
  }

  function mediaSignatures() {
    return new Set(visibleImageCandidates().map(candidate => candidate.signature));
  }

  function newMediaCandidates(baseline) {
    // Only images the program can actually save: inline/blob data or a Google media host.
    // Other visible pictures on the Flow page (other CDNs, previews) must not be taken as the scene result.
    return visibleImageCandidates()
      .filter(candidate => !baseline.has(candidate.signature))
      .filter(candidate => !/^https:\/\//i.test(candidate.url) || isTrustedFlowMediaUrl(candidate.url) || isSameOriginMediaUrl(candidate.url));
  }

  function rejectedMediaSuffix(baseline) {
    const hosts = rejectedMediaHosts(baseline);
    return hosts.length ? ` · пропущены чужие домены: ${hosts.join(", ")}` : "";
  }

  // Hosts of new https pictures that were skipped, so the status line can say where they come from.
  function rejectedMediaHosts(baseline) {
    const hosts = new Set();
    for (const candidate of visibleImageCandidates()) {
      if (baseline.has(candidate.signature) || !/^https:\/\//i.test(candidate.url) || isTrustedFlowMediaUrl(candidate.url) || isSameOriginMediaUrl(candidate.url)) continue;
      try { hosts.add(new URL(candidate.url).hostname); } catch (_) { hosts.add("?"); }
    }
    return [...hosts].slice(0, 3);
  }

  // The Flow page's own pictures: the page can read them itself, so no extra network permission is needed.
  function isSameOriginMediaUrl(value) {
    try {
      const url = new URL(String(value || ""), location.href);
      return url.protocol === "https:" && url.origin === location.origin;
    } catch (_) {
      return false;
    }
  }

  function isTrustedFlowMediaUrl(value) {
    try {
      const url = new URL(String(value || ""));
      const host = url.hostname.toLowerCase();
      return url.protocol === "https:" && !url.username && !url.password && (
        host === "flow-content.google" || host.endsWith(".flow-content.google") ||
        host === "googleusercontent.com" || host.endsWith(".googleusercontent.com") ||
        host === "storage.googleapis.com");
    } catch (_) {
      return false;
    }
  }

  function newMediaSignatures(baseline) {
    return newMediaCandidates(baseline).map(candidate => candidate.signature);
  }

  function newMediaExists(baseline) {
    return newMediaCandidates(baseline).length > 0;
  }

  function flowActivityVisible() {
    if (queryAllDeep("[role='progressbar'],[aria-busy='true']").some(element => isVisible(element) && element.getRootNode() !== shadow && !host.contains(element))) return true;
    const statusText = queryAllDeep("[role='status'],[aria-live='polite'],[aria-live='assertive']")
      .filter(node => isVisible(node) && node.getRootNode() !== shadow && !host.contains(node))
      .map(node => node.innerText || node.textContent || "").join(" ");
    return /generating|creating|processing|working|rendering|queued|сгенерир|созда[её]тся|обрабатыва|в очереди/i.test(statusText);
  }

  function flowErrorSnapshot() {
    const selector = "[role='alert'],[role='status'],[aria-live='assertive'],[aria-live='polite'],[data-testid*='error'],[data-test-id*='error'],[data-testid*='toast'],[data-test-id*='toast'],[class*='error'],[class*='Error'],[class*='toast'],[class*='Toast'],[class*='snackbar'],[class*='Snackbar']";
    const nodes = queryAllDeep(selector).filter(element =>
      isVisible(element) && element.getRootNode() !== shadow && !host.contains(element)
    );
    const snapshot = new Map();
    const explicitFailure = /(?:generation|generating|image|picture|photo|prompt|request|create|creation|render|output|imagen).{0,70}(?:failed|failure|error|couldn['’]?t|could not|unable|rejected|unsuccessful|stopped|blocked|declined|interrupted|cancelled|canceled|timed? out)|(?:failed|failure|error|couldn['’]?t|could not|unable|rejected|unsuccessful|stopped|blocked|declined|interrupted|cancelled|canceled|timed? out).{0,70}(?:generation|image|picture|photo|prompt|request|creat|render|output|imagen)/i;
    const russianFailure = /(?:генераци\w*|изображени\w*|фото|картин\w*|промпт|запрос).{0,70}(?:ошибк\w*|сбо\w*|не удалась|не удалось|не получилось|отказ|прерван)|(?:не удало[сь]|не получило[сь]|ошибк\w*|сбо\w*|отказ|прерван\w*).{0,70}(?:сгенерир|генерац|создат|изображен|картин|фото|промпт|запрос)/i;
    const genericFailure = /something went wrong|unexpected error|internal error|an error occurred|we encountered an error|произошла непредвиденная ошибка|что-то пошло не так/i;
    for (const node of nodes) {
      const text = String(node.innerText || node.textContent || "").replace(/\s+/g, " ").trim();
      if (text.length < 8 || text.length > 450) continue;
      const metadata = [
        node.getAttribute("role"), node.getAttribute("aria-live"), node.getAttribute("aria-label"),
        node.getAttribute("data-testid"), node.getAttribute("data-test-id"), node.getAttribute("class")
      ].filter(Boolean).join(" ");
      const alertLike = /alert|status|error|toast|notification|snackbar/i.test(metadata);
      if (!explicitFailure.test(text) && !russianFailure.test(text) && !(alertLike && genericFailure.test(text))) continue;
      snapshot.set(node, text);
    }
    return snapshot;
  }

  function newFlowErrorMessage(item) {
    const before = item.baselineFlowErrors || new Map();
    for (const [node, text] of flowErrorSnapshot()) {
      if (!before.has(node) || before.get(node) !== text) return text;
    }
    return "";
  }

  function explicitFlowFailure(message) {
    const error = new Error(`Google Flow явно сообщил об ошибке генерации: ${message}`);
    error.explicitFlowFailure = true;
    return error;
  }

  function flowBusy(button) {
    return Boolean(button && (button.disabled || button.getAttribute("aria-disabled") === "true")) || flowActivityVisible();
  }

  function submissionAcknowledged(item) {
    const field = findPromptField();
    const button = findGenerateButton(true, field);
    const busy = flowBusy(button);
    if (busy) item.busySeen = true;
    if (busy) return true;
    if (newMediaExists(item.baseline || new Set())) return true;
    if (field && readText(field).trim() !== item.prompt.trim()) {
      item.fieldChanged = true;
      return true;
    }
    return false;
  }

  async function waitForSubmission(item, timeoutMs = 15000) {
    const startedAt = Date.now();
    while (Date.now() - startedAt < timeoutMs) {
      const flowError = newFlowErrorMessage(item);
      if (flowError) throw explicitFlowFailure(flowError);
      if (submissionAcknowledged(item)) {
        item.acknowledged = true;
        logFlowStep(item.number, "start_confirmed", `старт генерации подтверждён (${item.activationMethod || "click"})`);
        return;
      }
      await wait(350);
    }
    // Report what is visible now, so we know whether Flow simply ignored the click without starting anything.
    const field = findPromptField();
    const promptStillInField = Boolean(field) && promptTextMatches(readText(field), item.prompt);
    const liveButton = findGenerateButton(true, field);
    const buttonEnabled = Boolean(liveButton) && !liveButton.disabled && liveButton.getAttribute("aria-disabled") !== "true";
    const buttonState = !liveButton ? "не найдена" : buttonEnabled ? "активна" : "неактивна";
    const err = new Error(
      `После ${item.activationMethod || "клика"} Flow не подтвердил запуск за ${Math.round(timeoutMs / 1000)} с: `
      + `индикатор генерации и новый результат не видны (кнопка «${item.buttonLabel || "неизвестная"}»). `
      + `Сейчас: промпт ${promptStillInField ? "всё ещё в поле" : "не в поле"}, кнопка ${buttonState}.`
    );
    err.clickIgnored = Boolean(
      !item.ambiguousClick && !item.busySeen && !item.fieldChanged && !flowActivityVisible() && !newMediaExists(item.baseline || new Set()) && buttonEnabled
    );
    throw err;
  }

  async function waitForResult(prompt) {
    const baseline = prompt.baseline || new Set();
    const startedAt = Date.now();
    let sawBusy = Boolean(prompt.busySeen);
    let candidateSignature = "";
    let mediaSeenAt = 0;
    let lastDetailAt = 0;
    showStatus(`Flow генерирует сцену ${String(prompt.number).padStart(3, "0")}…`, "Пока не увидим запуск Flow и новое полноразмерное изображение, сцену не отмечаем готовой.");
    while (Date.now() - startedAt < 180000) {
      const flowError = newFlowErrorMessage(prompt);
      if (flowError) throw explicitFlowFailure(flowError);
      const button = findGenerateButton(true);
      const buttonDisabled = Boolean(button && (button.disabled || button.getAttribute("aria-disabled") === "true"));
      const activity = flowActivityVisible();
      if (buttonDisabled || activity) sawBusy = true;
      const newMedia = newMediaCandidates(baseline).sort((left, right) => left.signature.localeCompare(right.signature));
      const candidate = newMedia[0] || null;
      const signature = candidate?.signature || "";
      prompt.captureCandidate = candidate;
      if (signature !== candidateSignature) {
        candidateSignature = signature;
        mediaSeenAt = candidate ? Date.now() : 0;
      }
      const submissionSignal = sawBusy || Boolean(prompt.fieldChanged);
      if (candidate && submissionSignal && !activity && Date.now() - mediaSeenAt >= 6000) return candidate;
      if (candidate && !submissionSignal && Date.now() - startedAt > 20000) {
        throw new Error("Появилось новое крупное изображение, но Flow не показал, что принял нажатие. Не отмечаю сцену автоматически; проверьте результат и подтвердите вручную, если это нужное изображение.");
      }
      if (!candidate && sawBusy && !activity && !buttonDisabled && Date.now() - startedAt > 20000) {
        throw new Error("Flow перестал показывать активность, но нового полноразмерного изображения нет. Сцена не отмечена готовой.");
      }
      if (Date.now() - lastDetailAt >= 12000) {
        const signalText = submissionSignal ? "получен" : "не распознан";
        showStatus(
          `Ожидаю результат сцены ${String(prompt.number).padStart(3, "0")}…`,
          `Сигнал запуска: ${signalText} · новых полноразмерных изображений: ${newMedia.length}${rejectedMediaSuffix(baseline)}. Не закрывайте вкладку Flow.`
        );
        lastDetailAt = Date.now();
      }
      await wait(1000);
    }
    const finalMediaCount = newMediaCandidates(baseline).length;
    throw new Error(`За 3 минуты Flow не показал подтверждённый результат. Сигнал запуска: ${sawBusy || prompt.fieldChanged ? "есть" : "не распознан"}; новых полноразмерных изображений: ${finalMediaCount}. Сцена не отмечена готовой. Если изображение действительно видно в Flow, подтвердите вручную; иначе верните сцену в очередь после проверки.`);
  }

  async function captureFlowImage(item) {
    const candidate = item?.captureCandidate;
    if (!candidate || candidate.width < 256 || candidate.height < 256) {
      throw new Error("Не найдено новое видимое полноразмерное изображение для сохранения.");
    }
    const payload = { number: item.number, width: candidate.width, height: candidate.height, lease_id: item.leaseId || "" };
    if (/^https:\/\//i.test(candidate.url) && !isSameOriginMediaUrl(candidate.url)) {
      payload.url = candidate.url;
    } else if (/^data:image\//i.test(candidate.url)) {
      if (candidate.url.length > Math.ceil(24 * 1024 * 1024 * 4 / 3) + 1024) {
        throw new Error("Встроенное Flow-изображение превышает лимит 24 МиБ.");
      }
      payload.data_url = candidate.url;
    } else if (/^blob:/i.test(candidate.url) || isSameOriginMediaUrl(candidate.url)) {
      // Same-origin pictures need the page's own session cookies, just like the <img> that shows them.
      const response = await fetch(candidate.url, { cache: "no-store", credentials: isSameOriginMediaUrl(candidate.url) ? "same-origin" : "omit" });
      if (!response.ok) throw new Error(`Не удалось прочитать новое Flow-изображение из вкладки (HTTP ${response.status}).`);
      const blob = await response.blob();
      if (!String(blob.type || "").startsWith("image/")) throw new Error("Адрес Flow не вернул изображение. Сцена не отмечена готовой.");
      if (!blob.size || blob.size > 24 * 1024 * 1024) throw new Error("Размер Flow-изображения должен быть больше нуля и не превышать 24 МиБ.");
      payload.data_url = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onerror = () => reject(new Error("Не удалось подготовить изображение Flow для локального сохранения."));
        reader.onload = () => resolve(String(reader.result || ""));
        reader.readAsDataURL(blob);
      });
    } else {
      throw new Error("Источник нового изображения Flow не является безопасным HTTPS-медиа URL.");
    }
    const saved = await send("FLOW_CAPTURE_IMAGE", payload);
    if (!saved?.saved) throw new Error("FlowBatch не подтвердил сохранение изображения в проект.");
    item.imageSaved = true;
    item.savedImage = saved.saved;
    return saved;
  }

  // 1.15.54: one automatic retry 60 s after a failed save; a second failure moves the scene to the end of the queue.
  const FLOW_RETRY_SECONDS = 60;
  const FLOW_RETRY_STATUS = `retrying_in_${FLOW_RETRY_SECONDS}s`;
  const pad3 = (value) => String(value).padStart(3, "0");

  function scheduleSaveRetry(item, result, message, retryable, reason) {
    $("scene").dataset.status = FLOW_RETRY_STATUS;
    showStatus(
      `Не удалось сохранить сцену ${pad3(item.number)} — повтор через ${FLOW_RETRY_SECONDS} с`,
      `${reason} Если повтор тоже не удастся, сцена будет перенесена в конец очереди.`
    );
    retryButton.textContent = "Повторить сейчас";
    retryButton.hidden = false;
    setTimeout(() => {
      if (heldPrompt === item && !item.requeueNeeded) completePrompt(result, message, retryable);
    }, FLOW_RETRY_SECONDS * 1000);
  }

  async function requeueAfterSaveFailure(item, reason) {
    item.requeueNeeded = reason;
    try {
      const response = await send("FLOW_REQUEUE", {
        number: item.number,
        lease_id: item.leaseId || "",
        message: `Не удалось сохранить результат: ${String(reason).slice(0, 200)}`
      });
      if (heldPrompt === item) heldPrompt = null;
      item.pendingReport = null;
      item.requeueNeeded = null;
      $("scene").dataset.status = "";
      retryButton.hidden = true;
      continueButton.hidden = true;
      requeueButton.hidden = true;
      if (response?.requeued) {
        showStatus(
          `Сцена ${pad3(item.number)} перенесена в конец очереди`,
          `Перенос ${response.requeue_count} из 3. Очередь продолжается с остальными сценами.`
        );
      } else {
        showStatus(
          `Сцена ${pad3(item.number)} не сохранена — отмечена ошибкой`,
          "Три переноса в конец очереди не помогли. Очередь продолжится без этой сцены."
        );
      }
    } catch (error) {
      showStatus("Не удалось перенести сцену в конец очереди", error.message);
      retryButton.textContent = "Повторить перенос";
      retryButton.hidden = false;
    }
  }

  async function completePrompt(result, message = "", retryable = false) {
    const item = heldPrompt;
    if (!item || item.saving) return;
    item.saving = true;
    // The payload is kept before the first attempt, so the Retry button repeats the same report.
    const reportPayload = item.pendingReport || {
      number: item.number,
      result,
      message,
      retryable: result === "error" && retryable === true,
      attempt: Math.max(0, Number(item.attempts) || 0),
      lease_id: item.leaseId || ""
    };
    item.pendingReport = reportPayload;
    try {
      if (result === "done" && !item.imageSaved) {
        showStatus(`Сохраняю изображение сцены ${String(item.number).padStart(3, "0")}…`, "Переношу проверенный результат из видимой вкладки Flow в текущий проект перед закрытием сцены.");
        await captureFlowImage(item);
      }
      const report = await send("FLOW_REPORT", reportPayload);
      item.pendingReport = null;
      heldPrompt = null;
      retryButton.hidden = true;
      continueButton.hidden = true;
      requeueButton.hidden = true;
      if (result === "done") {
        const status = message.includes("Пользователь подтвердил")
          ? `Результат сцены ${String(item.number).padStart(3, "0")} подтверждён пользователем`
          : `Результат сцены ${String(item.number).padStart(3, "0")} замечен в Flow`;
        showStatus(status, `Файл ${item.savedImage || "изображения"} сохранён в assets/images_flow; очередь продолжится только после сохранения результата.`);
      } else if (result === "error" && report?.retry_scheduled) {
        const delay = Number(report.retry_after_seconds) || FLOW_RETRY_SECONDS;
        $("scene").dataset.status = FLOW_RETRY_STATUS;
        showStatus(
          `Flow сообщил об ошибке — сцена ${pad3(item.number)} перенесена в конец (${FLOW_RETRY_STATUS})`,
          `Продолжаю остальные сцены. Повтор этой сцены примерно через ${delay} с; если он тоже не удастся, она уйдёт в конец очереди ещё раз.`
        );
      } else if (result === "error") {
        const exhausted = retryable && Number(item.attempts) >= 1;
        showStatus(
          exhausted ? `Повтор сцены ${String(item.number).padStart(3, "0")} завершился ошибкой` : `Flow не создал сцену ${String(item.number).padStart(3, "0")}`,
          exhausted
            ? "Единственная автоматическая повторная попытка исчерпана; сцена отмечена финальной ошибкой. Очередь продолжится, если остались другие сцены."
            : "FlowBatch сохранил ошибку сцены; неоднозначные запуски автоматически не повторяются."
        );
      } else showStatus("Очередь остановлена", message || "Текущая сцена завершена.");
    } catch (error) {
      item.saveFailures = (Number(item.saveFailures) || 0) + 1;
      if (item.saveFailures <= 1) {
        scheduleSaveRetry(item, result, message, retryable, error.message);
      } else {
        // The second failure in a row: release the lease and move the scene to the end of the queue.
        continueButton.hidden = true;
        await requeueAfterSaveFailure(item, error.message);
      }
    } finally {
      item.saving = false;
    }
  }

  // ---- Google Flow Character Reference Lock (v1.16.6) ----
  let cachedReferencePayload = null;

  async function fetchReferenceFile(expectedSha) {
    if (cachedReferencePayload && expectedSha && cachedReferencePayload.sha256 === expectedSha && cachedReferencePayload.file) {
      return cachedReferencePayload;
    }
    const payload = await send("FLOW_GET_REFERENCE");
    if (!payload || !payload.ready || !payload.data_base64) {
      throw new Error("Референс персонажа не найден в FlowBatch Studio.");
    }
    const binary = atob(String(payload.data_base64).replace(/[\r\n]/g, ""));
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
    const mime = String(payload.mime || "image/png");
    const filename = String(payload.filename || "flow_character_ref.png");
    const file = new File([bytes], filename, { type: mime, lastModified: Date.now() });
    cachedReferencePayload = { sha256: String(payload.sha256 || ""), filename, mime, file };
    return cachedReferencePayload;
  }

  function composerScope(field) {
    const box = flowPromptBox(field);
    if (box) return box;
    let node = field;
    for (let depth = 0; node && depth < 6; depth += 1) {
      if (node.querySelectorAll && node.querySelectorAll("button").length >= 2) return node;
      node = node.parentElement || node.getRootNode?.().host || null;
      if (node === document.body) break;
    }
    return field?.parentElement || document.body;
  }

  function findAttachedReferenceThumbnails(scope) {
    const roots = [scope];
    if (scope?.parentElement) roots.push(scope.parentElement);
    const seen = new Set();
    const thumbs = [];
    for (const root of roots) {
      if (!root) continue;
      for (const el of queryAllDeep("img, [style*='background-image'], [data-testid*='ingredient'], [data-testid*='reference'], [data-testid*='attachment'], [class*='ingredient'], [class*='attachment'], [class*='chip'], [class*='thumb']", root)) {
        if (seen.has(el) || !isVisible(el)) continue;
        seen.add(el);
        const rect = el.getBoundingClientRect();
        // Attached reference chips inside the composer are small thumbnails (typically 24px - 180px).
        if (rect.width < 20 || rect.height < 20 || rect.width > 220 || rect.height > 220) continue;
        if (el.tagName === "IMG") {
          const src = String(el.currentSrc || el.src || "");
          if (!src || /avatar|profile|logo|icon/i.test(src + " " + labelText(el))) continue;
          thumbs.push(el);
          continue;
        }
        const bg = getComputedStyle(el).backgroundImage || "";
        if (bg && bg !== "none" && /url\(/i.test(bg)) {
          thumbs.push(el);
        }
      }
    }
    return thumbs;
  }

  function findLockButtonsInComposer(scope, thumbs) {
    const searchRoots = [...thumbs.map(t => t.closest("[role='listitem'], [class*='chip'], [class*='thumb'], [class*='ingredient'], [class*='attachment'], div") || t), scope];
    const buttons = [];
    const seen = new Set();
    for (const root of searchRoots) {
      if (!root) continue;
      for (const btn of queryAllDeep("button, [role='button']", root)) {
        if (seen.has(btn) || !isVisible(btn)) continue;
        seen.add(btn);
        const meta = [
          labelText(btn),
          (btn.innerText || btn.textContent || "").trim().toLowerCase(),
          ...queryAllDeep("mat-icon, i, span, svg", btn).map(icon => (icon.getAttribute?.("data-mat-icon-name") || icon.textContent || "").trim().toLowerCase())
        ].join(" ");
        if (/\block\b|\bunlock\b|lock_open|keep|pin|закреп|замок|фиксир|удерж/i.test(meta)) {
          const alreadyLocked = btn.getAttribute("aria-pressed") === "true" ||
            (/\block\b/i.test(meta) && !/lock_open|\bunlock\b|разблок|откреп/i.test(meta) && btn.classList.contains("active"));
          buttons.push({ button: btn, meta, alreadyLocked });
        }
      }
    }
    return buttons;
  }

  async function ensureLockClicked(scope, sceneNumber) {
    const thumbs = findAttachedReferenceThumbnails(scope);
    const locks = findLockButtonsInComposer(scope, thumbs);
    for (const entry of locks) {
      const { button, meta, alreadyLocked } = entry;
      // Click if aria-pressed === "false" or icon is lock_open / unlock, or if aria-pressed is absent and icon shows unlocked state.
      const isExplicitlyLocked = button.getAttribute("aria-pressed") === "true" ||
        (/\block\b/.test(meta) && !/lock_open|unlock/.test(meta) && /locked|закреплен|зафиксирован/i.test(meta));
      if (!alreadyLocked && !isExplicitlyLocked) {
        button.click();
        logFlowStep(sceneNumber, "ref_lock_click", `нажата иконка Lock на референсе (${meta.slice(0, 60)})`);
        await wait(350);
        return true;
      }
    }
    return false;
  }

  function findAttachTriggerButtons(scope) {
    const roots = [scope];
    if (scope?.parentElement) roots.push(scope.parentElement);
    const out = [];
    const seen = new Set();
    for (const root of roots) {
      if (!root) continue;
      for (const btn of queryAllDeep("button, [role='button'], label", root)) {
        if (seen.has(btn) || !isVisible(btn)) continue;
        seen.add(btn);
        const text = [
          labelText(btn),
          (btn.innerText || btn.textContent || "").trim().toLowerCase(),
          ...queryAllDeep("mat-icon, i, span", btn).map(n => (n.getAttribute?.("data-mat-icon-name") || n.textContent || "").trim().toLowerCase())
        ].join(" ");
        if (/ingredient|attach\s*to\s*prompt|add\s*(?:image|reference|media|photo|ingredient)|upload\s*(?:image|reference)|reference|add_photo_alternate|image|attach_file|прикреп|ингредиент|референс|добавить\s*(?:изображ|фото|картинк)/i.test(text)) {
          // Exclude the main generate / submit button!
          if (/create|generate|submit|send|arrow_forward|spark|создать|сгенерир/i.test(text) && !/ingredient|attach|upload|add_photo/i.test(text)) {
            continue;
          }
          out.push(btn);
        }
      }
    }
    return out;
  }

  function findImageFileInputs(scope) {
    const localInputs = queryAllDeep("input[type='file']", scope);
    const globalInputs = queryAllDeep("input[type='file']", document);
    const all = [...new Set([...localInputs, ...globalInputs])];
    return all.filter(inp => {
      if (inp.disabled) return false;
      const accept = String(inp.getAttribute("accept") || "").toLowerCase();
      return !accept || accept.includes("image") || accept.includes(".png") || accept.includes(".jpg") || accept.includes("*/*");
    });
  }

  function attachFileToInput(input, file) {
    const dt = new DataTransfer();
    dt.items.add(file);
    input.files = dt.files;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function dispatchPasteAndDropReference(target, file) {
    try {
      const dt = new DataTransfer();
      dt.items.add(file);
      const pasteEvent = new ClipboardEvent("paste", {
        bubbles: true,
        cancelable: true,
        clipboardData: dt
      });
      target.dispatchEvent(pasteEvent);
    } catch (_) {}
    try {
      const dtDrop = new DataTransfer();
      dtDrop.items.add(file);
      for (const type of ["dragenter", "dragover", "drop"]) {
        const dragEv = new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dtDrop });
        target.dispatchEvent(dragEv);
      }
    } catch (_) {}
  }

  async function ensureCharacterReferenceAttached(item, field) {
    const refCfg = item?.referenceLock;
    if (!refCfg || !refCfg.enabled) return;
    const scope = composerScope(field);
    const existingThumbs = findAttachedReferenceThumbnails(scope);
    if (existingThumbs.length > 0) {
      logFlowStep(item.number, "ref_already_attached", `миниатюра референса уже прикреплена (${existingThumbs.length} шт.)`);
      await ensureLockClicked(scope, item.number);
      return;
    }

    showStatus(
      `Прикрепляю референс персонажа перед сценой ${pad3(item.number)}…`,
      "Проверяю панель Ingredients / Attach to prompt в Google Flow и загружаю референс."
    );
    const refData = await fetchReferenceFile(refCfg.sha256);
    logFlowStep(item.number, "ref_attach_start", `прикрепляю ${refData.filename} (режим ${refCfg.mode})`);

    // Step 1: Try existing <input type="file"> if already in DOM, else open attachment panel (*Ingredients* / *Attach to prompt*)
    let fileInputs = findImageFileInputs(scope);
    if (!fileInputs.length) {
      const triggers = findAttachTriggerButtons(scope);
      for (const trigger of triggers.slice(0, 3)) {
        trigger.click();
        await wait(450);
        fileInputs = findImageFileInputs(scope);
        if (fileInputs.length) break;
        // Look for an upload menu button inside newly opened popover/dialog
        const menuButtons = queryAllDeep("button, [role='menuitem'], label", document)
          .filter(el => isVisible(el) && /upload|загруз|computer|устройств|file|файл|attach\s*to\s*prompt/i.test(labelText(el) + " " + (el.innerText || "")));
        for (const mb of menuButtons.slice(0, 2)) {
          mb.click();
          await wait(350);
          fileInputs = findImageFileInputs(scope);
          if (fileInputs.length) break;
        }
        if (fileInputs.length) break;
      }
    }

    if (fileInputs.length) {
      attachFileToInput(fileInputs[0], refData.file);
    } else {
      dispatchPasteAndDropReference(field, refData.file);
    }

    // Wait up to 8s for the reference thumbnail chip to appear in the composer
    const attachDeadline = Date.now() + 8000;
    let attached = false;
    while (Date.now() < attachDeadline) {
      const liveField = findPromptField() || field;
      const liveScope = composerScope(liveField);
      if (findAttachedReferenceThumbnails(liveScope).length > 0) {
        attached = true;
        await ensureLockClicked(liveScope, item.number);
        break;
      }
      await wait(400);
    }

    if (!attached) {
      // Fallback attempt via paste/drop onto the composer box if file input didn't populate the chip
      const liveField = findPromptField() || field;
      const liveScope = composerScope(liveField);
      dispatchPasteAndDropReference(liveScope, refData.file);
      const fallbackDeadline = Date.now() + 3500;
      while (Date.now() < fallbackDeadline) {
        if (findAttachedReferenceThumbnails(composerScope(findPromptField() || liveField)).length > 0) {
          attached = true;
          await ensureLockClicked(composerScope(findPromptField() || liveField), item.number);
          break;
        }
        await wait(350);
      }
    }

    if (attached) {
      logFlowStep(item.number, "ref_attached_ok", `референс ${refData.filename} прикреплён и проверен`);
    } else {
      logFlowStep(item.number, "ref_attach_warn", `не удалось визуально подтвердить чип референса ${refData.filename}; продолжаю отправку`);
    }
  }

  async function runHeldPrompt() {
    if (!heldPrompt || processing) return;
    processing = true;
    retryButton.hidden = true;
    continueButton.hidden = true;
    requeueButton.hidden = true;
    requeueButton.textContent = "Вернуть текущую в очередь";
    const item = heldPrompt;
    let retryAfterPause = false;
    let retryDelayMs = 3000;
    try {
      if (!item.submitted) {
        if (stopRequested || latestQueue?.status === "stopped") throw new Error("Очередь остановлена до отправки сцены.");
        logFlowStep(item.number, "wait_ready", "ожидание готовности поля промпта и кнопки генерации");
        const { field: initialField } = await waitForControls(item);
        if (stopRequested || latestQueue?.status === "stopped") throw new Error("Очередь остановлена до отправки сцены.");
        await ensureCharacterReferenceAttached(item, initialField);
        if (stopRequested || latestQueue?.status === "stopped") throw new Error("Очередь остановлена до отправки сцены.");
        const field = findPromptField() || initialField;
        const before = mediaSignatures();
        setText(field, item.prompt);
        await waitForReadyToSubmit(item.prompt);
        if (stopRequested || latestQueue?.status === "stopped") throw new Error("Очередь остановлена до нажатия генерации.");
        // Reacquire both nodes after the wait; Flow replaces the composer DOM after some input updates.
        const confirmedField = findPromptField();
        const button = findGenerateButton(true, confirmedField);
        if (!confirmedField?.isConnected || !promptTextMatches(readText(confirmedField), item.prompt)) {
          throw new Error("Текст промпта не подтвердился в актуальном поле Flow; генерацию не нажимал.");
        }
        if (!button?.isConnected || button.disabled || button.getAttribute("aria-disabled") === "true") {
          throw new Error("Актуальная кнопка отправки обновилась или недоступна. Генерацию не нажимал.");
        }
        item.baseline = new Set([...before, ...mediaSignatures()]);
        item.baselineFlowErrors = flowErrorSnapshot();
        item.attempts = Math.max(0, Number(item.attempts) || 0);
        item.buttonLabel = buttonLabel(button) || "кнопка в композере Nano Banana/Imagen";
        item.submitted = true; // Set before sending input: any lost reply must not trigger a blind second click.
        item.submittedAt = Date.now();
        item.ambiguousClick = false;
        item.activationMethod = "клик по проверенной кнопке Flow";
        logFlowStep(item.number, "click", `клик по кнопке «${item.buttonLabel}» (попытка ${(Number(item.submitRetries) || 0) + 1}/3)`);
        showStatus(
          `Нажимаю кнопку генерации сцены ${String(item.number).padStart(3, "0")}…`,
          `Композер Nano Banana/Imagen проверен · цель: «${item.buttonLabel}» · отправляю браузерный клик и жду подтверждение Flow.`
        );
        let clickResult;
        try {
          clickResult = await clickFlowGenerateButton(button, confirmedField, item.prompt);
        } catch (error) {
          // The reply may have been lost after Chrome already delivered the input.
          // Keep submitted=true and monitor; never auto-send another click here.
          item.ambiguousClick = true;
          item.activationMethod = "клик отправлен/статус ответа неясен";
          throw new Error(`Не удалось получить результат браузерного клика: ${error.message}. Проверяю Flow без повторного нажатия, чтобы не создать дубль.`);
        }
        if (clickResult?.ok) {
          item.activationMethod = clickResult.method || "Chrome Debugger mouse click";
        } else if (clickResult?.dispatched) {
          item.ambiguousClick = true;
          item.activationMethod = "частичный браузерный клик (результат неоднозначен)";
          showStatus("Клик отправлен, ответ Chrome неоднозначен — проверяю Flow", clickResult.error || "Повторно кнопку не нажимаю, чтобы не создать дубль.");
        } else if (clickResult?.fallbackSafe === false) {
          item.submitted = false;
          item.submittedAt = null;
          item.activationMethod = "отправка не начиналась: живой композер изменился";
          throw new Error(`${clickResult.error || "Композер Flow изменился перед нажатием."} Отправка не происходила; повторю подготовку сцены.`);
        } else {
          // The debugger explicitly confirms that it sent no mouse press, so a normal DOM click is a safe fallback.
          // It may still be ignored by Flow; subsequent confirmation remains mandatory.
          item.activationMethod = "DOM button.click() fallback";
          item.debuggerClickError = clickResult?.error || "неизвестная ошибка Chrome Debugger";
          button.click();
          showStatus(
            "Debugger-клик не отправлен; пробую кнопку через DOM",
            `Причина: ${item.debuggerClickError}. Цель всё ещё ограничена кнопкой «${item.buttonLabel}» в image-композере.`
          );
        }
      }
      if (!item.acknowledged) await waitForSubmission(item);
      item.captureCandidate = await waitForResult(item);
      item.resultReady = true;
      await completePrompt("done");
    } catch (error) {
      if (!item.submitted && !stopRequested && latestQueue?.status !== "stopped" && (Number(item.preClickRetries) || 0) < 3) {
        // Nothing was clicked (submitted is still false), so trying again cannot create a duplicate scene.
        item.preClickRetries = (Number(item.preClickRetries) || 0) + 1;
        retryDelayMs = 2000 * item.preClickRetries;
        retryAfterPause = true;
        logFlowStep(item.number, "pre_click_retry", `кнопка ещё не готова (${error.message}), повтор ${item.preClickRetries}/3 через ${retryDelayMs / 1000} с`);
        showStatus(`Кнопка Flow ещё не готова — повтор ${item.preClickRetries}/3`, `${error.message} Генерацию не нажимал.`);
      } else if (error?.clickIgnored && !stopRequested && latestQueue?.status !== "stopped" && (Number(item.submitRetries) || 0) < 2) {
        // Flow ignored the click: button is still enabled, no busy spinner or new media appeared.
        // Reset submitted state and retry with increasing backoff (2s -> 5s), re-verifying/re-inserting prompt.
        item.submitRetries = (Number(item.submitRetries) || 0) + 1;
        item.submitted = false;
        item.submittedAt = null;
        retryDelayMs = item.submitRetries === 1 ? 2000 : 5000;
        retryAfterPause = true;
        logFlowStep(item.number, "submit_retry", `старт не подтверждён, повтор клика ${item.submitRetries}/2 через ${retryDelayMs / 1000} с`);
        showStatus(
          `Flow проигнорировал клик — повтор ${item.submitRetries}/2 через ${retryDelayMs / 1000} с…`,
          `${error.message} Перепроверяю поле промпта и нажимаю снова.`
        );
      } else if (error?.explicitFlowFailure && item.submitted) {
        await saveFlowDiagnostic(item.number, "explicit_error", error.message);
        await completePrompt("error", error.message, true);
      } else if ((stopRequested || latestQueue?.status === "stopped") && !item.submitted) {
        await completePrompt("stopped", error.message);
      } else if ((!item.submitted || error?.clickIgnored) && !stopRequested && latestQueue?.status !== "stopped") {
        // All safe launch attempts for this scene failed — save screenshot + HTML diagnostic and requeue cleanly
        // so the rest of the batch continues without crashing or hanging.
        logFlowStep(item.number, "launch_failed_requeue", `исчерпаны попытки запуска (${error.message}), сохраняю диагностику и переношу в конец очереди`);
        await saveFlowDiagnostic(item.number, "launch_failed", error.message);
        await requeueAfterSaveFailure(item, `Не удалось запустить сцену после повторов: ${error.message}`);
      } else {
        await saveFlowDiagnostic(item.number, "ambiguous_pause", error.message);
        const acknowledged = Boolean(item.acknowledged);
        showStatus(
          !item.submitted ? "Очередь поставлена на паузу" : acknowledged ? "Flow принял промпт; ожидаю изображение" : "Нажатие генерации не подтверждено",
          error.message
        );
        retryButton.textContent = !item.submitted ? "Повторить сцену" : acknowledged ? "Продолжить ожидание" : "Проверить отправку снова";
        retryButton.hidden = false;
        continueButton.textContent = "Подтвердить видимый результат";
        continueButton.hidden = !acknowledged;
        requeueButton.textContent = acknowledged ? "Вернуть в очередь (возможен дубль)" : "Вернуть текущую в очередь";
        requeueButton.hidden = !item.submitted;
      }
    } finally {
      processing = false;
      if (retryAfterPause) setTimeout(() => { if (heldPrompt === item) runHeldPrompt(); }, retryDelayMs);
    }
  }

  startQueueButton.addEventListener("click", async () => {
    startQueueButton.disabled = true;
    stopRequested = false;
    try {
      const queue = await send("FLOW_START");
      renderQueue(queue);
      showStatus("Очередь запущена из вкладки Flow", "Расширение заберёт следующую доступную сцену и будет сохранять только подтверждённые новые изображения.");
      await poll();
    } catch (error) {
      showStatus("Не удалось запустить очередь Flow", error.message);
    } finally {
      const active = latestQueue && (["queued", "running"].includes(latestQueue.status) || Boolean(latestQueue.current));
      startQueueButton.disabled = Boolean(active || processing);
    }
  });

  stopQueueButton.addEventListener("click", async () => {
    if (stopQueueButton.disabled) return;
    stopQueueButton.disabled = true;
    stopRequested = true;
    try {
      const queue = await send("FLOW_STOP");
      renderQueue(queue);
      showStatus("Останавливаю очередь Flow", queue.current
        ? "Текущая уже отправленная генерация может завершиться, но новые сцены больше не запускаются."
        : "Очередь остановлена; новые сцены больше не запускаются.");
      await poll();
    } catch (error) {
      stopRequested = false;
      showStatus("Не удалось остановить очередь Flow", error.message);
    } finally {
      stopQueueButton.disabled = false;
    }
  });

  retryButton.addEventListener("click", () => {
    if (heldPrompt?.requeueNeeded) {
      requeueAfterSaveFailure(heldPrompt, heldPrompt.requeueNeeded);
    } else if (heldPrompt?.pendingReport) {
      const pending = heldPrompt.pendingReport;
      completePrompt(pending.result, pending.message || "", pending.retryable === true);
    } else if (heldPrompt?.resultReady) completePrompt("done", heldPrompt.completionMessage || "");
    else runHeldPrompt();
  });
  continueButton.addEventListener("click", () => {
    const confirmed = window.confirm("FlowBatch не смог автоматически подтвердить результат. Вы действительно видите готовое изображение этой сцены в Google Flow? Если изображения нет, нажмите «Отмена».");
    if (confirmed && heldPrompt) {
      heldPrompt.resultReady = true;
      heldPrompt.completionMessage = "Пользователь подтвердил наличие изображения в Flow.";
      completePrompt("done", heldPrompt.completionMessage);
    }
  });
  requeueButton.addEventListener("click", async () => {
    requeueButton.disabled = true;
    stopRequested = false;
    try {
      await send("FLOW_RETRY");
      if (heldPrompt) {
        heldPrompt = null;
        retryButton.hidden = true;
        continueButton.hidden = true;
      }
      requeueButton.hidden = true;
      showStatus("Текущая сцена возвращена в очередь", "Если Flow уже начал генерацию, этот повтор может создать дубликат. Продолжаю после проверки страницы.");
      await poll();
    } catch (error) {
      showStatus("Не удалось вернуть сцену", error.message);
    } finally {
      requeueButton.disabled = false;
    }
  });

  async function poll() {
    if (polling) return;
    polling = true;
    try {
      const queue = await send("FLOW_STATUS");
      renderQueue(queue);
      if (heldPrompt || processing) return;
      if (queue.status === "stopped" || ["done", "done_with_errors", "idle"].includes(queue.status)) return;
      const next = await send("FLOW_NEXT");
      if (next.state === "prompt") {
        heldPrompt = {
          number: next.number,
          prompt: next.prompt,
          attempts: Math.max(0, Number(next.attempts) || 0),
          leaseId: String(next.lease_id || ""),
          referenceLock: next.reference_lock || { enabled: false },
          isCharacterReference: next.is_character_reference === true,
          submitted: false,
          baseline: new Set()
        };
        $("scene").textContent = next.is_character_reference
          ? "Авто-референс персонажа (CHARACTER DESIGN BIBLE)"
          : `Текущая сцена: ${String(next.number).padStart(3, "0")}`;
        runHeldPrompt();
      } else if (next.state === "pacing") {
        $("scene").textContent = next.next_number
          ? `Пауза перед сценой ${pad3(next.next_number)}`
          : "";
        showStatus(
          "Пауза темпа между сценами Flow…",
          `Жду ${Number(next.retry_after_seconds) || 1} с перед запуском следующей сцены, чтобы интерфейс успел разблокироваться.`
        );
      } else if (next.state === "waiting") {
        $("scene").textContent = next.retry_number
          ? `Повтор сцены ${pad3(next.retry_number)} — после паузы`
          : "";
        $("scene").dataset.status = FLOW_RETRY_STATUS;
        showStatus(
          `Сцена ожидает повтора (${FLOW_RETRY_STATUS})`,
          `Через ${Number(next.retry_after_seconds) || FLOW_RETRY_SECONDS} с повторю неудачную сцену в конце очереди; очередь продолжается с остальными.`
        );
      } else if (next.state === "busy") {
        $("scene").textContent = `Текущая сцена: ${String(next.number).padStart(3, "0")}`;
        requeueButton.hidden = false;
        showStatus("Есть незавершённая сцена", "Если вкладка Flow перезагрузилась, нажмите «Вернуть текущую в очередь».");
      } else if (next.state === "done" || next.state === "done_with_errors") {
        renderQueue(await send("FLOW_STATUS"));
      }
    } catch (error) {
      $("led").classList.remove("on");
      showStatus("FlowBatch Studio недоступен", `${error.message} Запустите FlowBatchStudio.exe; расширение проверяет порты 8765–8770 и 8080.`);
    } finally {
      polling = false;
    }
  }

  setInterval(poll, 1800);
  poll();
})();
