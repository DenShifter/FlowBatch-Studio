(() => {
  "use strict";
  const host = location.hostname.toLowerCase();
  const isAccountsChooser = host === "accounts.google.com";
  const service = host === "aistudio.google.com"
    ? "aistudio"
    : (host === "flow.google.com" || (host === "labs.google" && location.pathname.startsWith("/fx/tools/flow")) ? "flow" : "");
  if (!isAccountsChooser && !service) return;
  if (window.__flowbatchAccountSwitchContentLoaded) return;
  window.__flowbatchAccountSwitchContentLoaded = true;

  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const EMAIL_PATTERN_SOURCE = "[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?(?:\\.[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?)+";
  let serviceSwitchRunning = false;

  function runtimeMessage(message) {
    return new Promise((resolve, reject) => {
      try {
        chrome.runtime.sendMessage(message, response => {
          const lastError = chrome.runtime.lastError;
          if (lastError) reject(new Error(lastError.message || "Chrome extension message failed."));
          else resolve(response || { ok: false, error: "Chrome extension returned no response." });
        });
      } catch (error) {
        reject(error);
      }
    });
  }

  function allDeep(selector, root = document, found = []) {
    try { found.push(...root.querySelectorAll(selector)); } catch (_) {}
    let nodes = [];
    try { nodes = [...root.querySelectorAll("*")]; } catch (_) {}
    for (const node of nodes) {
      if (node.shadowRoot) allDeep(selector, node.shadowRoot, found);
    }
    return [...new Set(found)];
  }

  function isInsideFlowBatchPanel(element) {
    let current = element;
    const seen = new Set();
    while (current && !seen.has(current)) {
      seen.add(current);
      if (String(current.id || "").startsWith("flowbatch-")) return true;
      const root = current.getRootNode?.();
      if (root?.host) current = root.host;
      else current = current.parentElement;
    }
    return false;
  }

  function isVisible(element) {
    if (!(element instanceof Element) || !element.isConnected || isInsideFlowBatchPanel(element)) return false;
    const rect = element.getBoundingClientRect();
    if (rect.width < 5 || rect.height < 5 || rect.bottom <= 0 || rect.right <= 0 || rect.top >= innerHeight || rect.left >= innerWidth) return false;
    const style = getComputedStyle(element);
    return style.display !== "none" && style.visibility !== "hidden" && Number(style.opacity || 1) > 0.05;
  }

  function elementLabel(element) {
    const pieces = [
      element.getAttribute?.("aria-label"), element.getAttribute?.("title"),
      element.getAttribute?.("data-tooltip"), element.getAttribute?.("data-testid"),
      element.getAttribute?.("alt"), element.innerText, element.textContent
    ].filter(Boolean);
    return pieces.join(" ").replace(/\s+/g, " ").trim();
  }

  function emailTokens(text) {
    const pattern = new RegExp(EMAIL_PATTERN_SOURCE, "ig");
    return [...String(text || "").matchAll(pattern)].map(match => match[0].toLowerCase());
  }

  function exactEmailAppears(text, email) {
    return emailTokens(text).some(value => value === String(email || "").toLowerCase());
  }

  function accountMenuContainsEmail(email, anchor) {
    const target = String(email || "").trim().toLowerCase();
    let current = anchor;
    let depth = 0;
    while (current && depth < 9) {
      if (current instanceof Element && isVisible(current)) {
        const label = elementLabel(current);
        if (label.length <= 1200 && exactEmailAppears(label, target)) return true;
      }
      const root = current.getRootNode?.();
      current = current.parentElement || root?.host || null;
      depth += 1;
    }
    return false;
  }

  function switchAccountControl() {
    const candidates = allDeep("button,a,[role='button'],[role='menuitem'],[role='link'],[tabindex]")
      .filter(isVisible)
      .map(element => ({ element, label: elementLabel(element) }))
      .filter(item => /(?:^|\b)(?:switch\s+account|сменить\s+аккаунт)(?:\b|$)/i.test(item.label));
    if (!candidates.length) return null;
    candidates.sort((a, b) => a.label.length - b.label.length);
    return candidates[0].element;
  }

  function hasAvatarImage(element) {
    try { return Boolean(element.querySelector("img,svg,[role='img']")); } catch (_) { return false; }
  }

  function profileTrigger(serviceName) {
    const candidates = allDeep("button,a,[role='button'],[tabindex]")
      .filter(isVisible)
      .map(element => {
        const rect = element.getBoundingClientRect();
        const label = elementLabel(element);
        const lower = label.toLowerCase();
        let score = 0;
        if (/google\s+account|account\s+menu|profile|avatar|аккаунт|профил/i.test(label)) score += 70;
        if (/sign\s+in|log\s+in|sign\s+out|log\s+out|help|settings|upgrade|credits|apps|войти|меню|выйти|справка|настройки/i.test(label)) score -= 90;
        if (hasAvatarImage(element)) score += 15;
        if (emailTokens(label).length) score += 25;
        if (serviceName === "flow") {
          if (rect.left > innerWidth * 0.80 && rect.top < innerHeight * 0.22 && rect.width <= 130 && rect.height <= 100) score += 45;
          if (lower.includes("account") || lower.includes("profile")) score += 10;
        } else {
          if (rect.left < innerWidth * 0.27 && rect.bottom > innerHeight * 0.78 && rect.width <= 280 && rect.height <= 100) score += 45;
          if (emailTokens(label).length && rect.bottom > innerHeight * 0.75) score += 15;
        }
        return { element, score, label };
      })
      .filter(item => item.score >= 45)
      .sort((a, b) => b.score - a.score);
    if (!candidates.length) return { element: null, ambiguous: false };
    const bestScore = candidates[0].score;
    const best = candidates.filter(item => item.score === bestScore);
    if (best.length !== 1) return { element: null, ambiguous: true };
    return { element: best[0].element, ambiguous: false };
  }

  function accountEntry(email) {
    const target = String(email || "").trim().toLowerCase();
    const selectors = "a,button,[role='link'],[role='button'],[role='option'],[role='menuitem'],[tabindex]";
    const matches = allDeep(selectors).filter(element => {
      if (!isVisible(element)) return false;
      const tokens = emailTokens(elementLabel(element));
      return tokens.length === 1 && tokens[0] === target;
    });
    if (!matches.length) return { element: null, ambiguous: false };

    const withRects = matches.map(element => {
      const rect = element.getBoundingClientRect();
      return { element, rect, area: rect.width * rect.height };
    }).sort((left, right) => left.area - right.area);
    const unique = [];
    for (const item of withRects) {
      const sameRow = unique.some(other =>
        Math.abs(other.rect.left - item.rect.left) < 6 &&
        Math.abs(other.rect.top - item.rect.top) < 6 &&
        Math.abs(other.rect.width - item.rect.width) < 12 &&
        Math.abs(other.rect.height - item.rect.height) < 12
      );
      if (!sameRow) unique.push(item);
    }
    if (unique.length !== 1) return { element: null, ambiguous: true };
    return { element: unique[0].element, ambiguous: false };
  }

  async function visibleTrustedClick(element, action, requestId, description, selectTarget = false) {
    if (!isVisible(element)) throw new Error(`Видимый элемент «${description}» не найден.`);
    element.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
    await sleep(80);
    const rect = element.getBoundingClientRect();
    const x = Math.round(rect.left + rect.width / 2);
    const y = Math.round(rect.top + rect.height / 2);
    if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) throw new Error(`Элемент «${description}» оказался за пределами видимой области.`);
    const hit = document.elementFromPoint(x, y);
    if (!hit || !(hit === element || element.contains(hit) || hit.contains(element))) {
      throw new Error(`Клик по «${description}» отменён: координату перекрывает другой элемент.`);
    }

    const messageType = action === "accounts"
      ? "FLOWBATCH_ACCOUNT_CHOOSER_TRUSTED_CLICK"
      : selectTarget
        ? "FLOWBATCH_ACCOUNT_SWITCH_SERVICE_SELECT_CLICK"
        : action === "aistudio"
          ? "FLOWBATCH_TTS_TRUSTED_CLICK"
          : "FLOWBATCH_TRUSTED_CLICK";
    const result = await runtimeMessage({ type: messageType, x, y, requestId });
    if (result?.ok && result?.dispatched) return result;
    if (result?.rejectFallback) throw new Error(result.error || `Клик по «${description}» отклонён для этого запроса.`);
    if (result?.dispatched) throw new Error(`Клик по «${description}» мог быть отправлен, но его результат неоднозначен. Не повторяйте его автоматически.`);
    if (!isVisible(element)) throw new Error(`После проверки элемент «${description}» больше не виден.`);
    element.click();
    return { ok: true, dispatched: false, method: "visible-element-click-fallback" };
  }

  async function report(requestId, status, message) {
    try {
      return await runtimeMessage({
        type: "FLOWBATCH_ACCOUNT_SWITCH_UPDATE",
        requestId,
        status,
        message: String(message || "").slice(0, 600)
      });
    } catch (error) {
      return { ok: false, error: String(error?.message || error) };
    }
  }

  async function waitForControl(getter, timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const result = getter();
      if (result) return result;
      await sleep(250);
    }
    return null;
  }

  async function selectVisibleAccount(email, requestId, clickAction) {
    const target = String(email || "").trim().toLowerCase();
    const match = accountEntry(target);
    if (match.ambiguous) {
      await report(requestId, "ambiguous", `Google показал несколько видимых строк с точным адресом ${target}. Ничего не выбрано.`);
      return true;
    }
    if (!match.element) return false;
    await report(requestId, "target_found", `Найдена одна видимая строка с точным адресом ${target}.`);
    await visibleTrustedClick(match.element, clickAction, requestId, `учётная запись ${target}`, true);
    await report(requestId, "selected", `Нажата только видимая строка с точным адресом ${target}. Очередь не запускалась.`);
    return true;
  }

  async function beginServiceSwitch(request) {
    const requestId = request.requestId;
    const email = String(request.email || "").trim().toLowerCase();
    const serviceName = request.service;
    try {
      await report(requestId, "opening_profile", "Ищу видимый переключатель аккаунта в текущем окне Google.");
      let switchControl = switchAccountControl();
      if (!switchControl) {
        const profile = profileTrigger(serviceName);
        if (profile.ambiguous) throw new Error("Видимый элемент аккаунта неоднозначен. Ничего не нажато.");
        if (!profile.element) throw new Error("Не найден однозначный видимый контроль аккаунта. Проверьте, что сервис открыт и выполнен вход.");
        await visibleTrustedClick(profile.element, serviceName, requestId, serviceName === "flow" ? "аватар Google Flow" : "аккаунт AI Studio");
        switchControl = await waitForControl(switchAccountControl, 12000);
      }
      if (!switchControl) throw new Error("После открытия меню не появилась видимая команда Switch account / Сменить аккаунт.");

      if (accountMenuContainsEmail(email, switchControl)) {
        await report(requestId, "already_active", `В открытом меню виден точный адрес ${email}; он уже выбран. Очередь не запускалась.`);
        return;
      }

      await report(requestId, "awaiting_chooser", "Нажимаю видимую команду Switch account / Сменить аккаунт; ищу только указанный адрес.");
      await visibleTrustedClick(switchControl, serviceName, requestId, "Switch account / Сменить аккаунт");

      const deadline = Date.now() + 15000;
      while (Date.now() < deadline) {
        if (location.hostname.toLowerCase() === "accounts.google.com") return;
        const handled = await selectVisibleAccount(email, requestId, serviceName);
        if (handled) return;
        await sleep(300);
      }
      await report(requestId, "not_found", `В видимом окне выбора аккаунта не появилась одна однозначная строка ${email}. Ничего не выбрано.`);
    } catch (error) {
      await report(requestId, "error", String(error?.message || error));
    } finally {
      serviceSwitchRunning = false;
    }
  }

  if (service) {
    chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
      if (message?.type !== "FLOWBATCH_ACCOUNT_SWITCH_BEGIN" || message.service !== service) return false;
      if (serviceSwitchRunning) {
        sendResponse({ ok: false, error: "Переключение аккаунта уже выполняется в этой вкладке." });
        return false;
      }
      serviceSwitchRunning = true;
      sendResponse({ ok: true, started: true });
      void beginServiceSwitch(message);
      return false;
    });
  }

  async function runAccountChooser() {
    const pendingDeadline = Date.now() + 15000;
    let pending = null;
    while (Date.now() < pendingDeadline) {
      try {
        const response = await runtimeMessage({ type: "FLOWBATCH_ACCOUNT_SWITCH_GET_TARGET" });
        if (response?.ok && response?.pending) {
          pending = response;
          break;
        }
      } catch (_) {}
      await sleep(400);
    }
    if (!pending) return;

    await report(pending.requestId, "checking_chooser", `Ищу только точный email ${pending.email} в видимом списке аккаунтов.`);
    const deadline = Date.now() + 45000;
    while (Date.now() < deadline) {
      try {
        const handled = await selectVisibleAccount(pending.email, pending.requestId, "accounts");
        if (handled) return;
      } catch (error) {
        await report(pending.requestId, "error", String(error?.message || error));
        return;
      }
      await sleep(350);
    }
    await report(pending.requestId, "not_found", `Точный адрес ${pending.email} отсутствует или не стал однозначно видимым в chooser. Ничего не выбрано.`);
  }

  if (isAccountsChooser) void runAccountChooser();
})();
