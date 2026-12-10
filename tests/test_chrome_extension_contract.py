import json
from pathlib import Path

from flowbatch.web_server import LOCAL_PORTS


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONTENT_SCRIPT = PROJECT_ROOT / "chrome_extension" / "content.js"
WEB_UI = PROJECT_ROOT / "webui" / "index.html"


def test_default_app_and_extension_port_are_consistent():
    from run import _parser

    manifest = json.loads((PROJECT_ROOT / "chrome_extension" / "manifest.json").read_text(encoding="utf-8"))
    worker = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    assert _parser().parse_args([]).port is None
    for port in LOCAL_PORTS:
        assert f"http://127.0.0.1:{port}/*" in manifest["host_permissions"]
    assert "const SERVER_PORTS = [8765, 8766, 8767, 8768, 8769, 8770, 8080]" in worker
    assert 'fetch(`${baseUrl}/api/extension/health`' in worker
    assert 'const SERVER_URL_KEY = "flowbatchServerBaseUrl"' in worker


def test_flow_submit_button_is_requeried_after_prompt_fill():
    source = CONTENT_SCRIPT.read_text(encoding="utf-8")
    controls = source.split("async function waitForControls", 1)[1].split("async function waitForReadyToSubmit", 1)[0]
    ready = source.split("async function waitForReadyToSubmit", 1)[1].split("function mediaSignatures", 1)[0]
    runner = source.split("async function runHeldPrompt", 1)[1].split("retryButton.addEventListener", 1)[0]

    assert "findGenerateButton(true, field)" in controls  # empty Flow prompt boxes can disable their submit button
    assert "findPromptField()" in ready
    assert "findGenerateButton(true, field)" in ready  # query again after typing, not reuse the stale button
    assert "normalizePromptText(readText(field))" in ready  # ignore Flow's harmless contenteditable whitespace normalization
    assert "const liveField = findPromptField()" in ready  # verify the live node again after Flow re-renders
    assert "!button.disabled" in ready
    assert "await waitForReadyToSubmit(item.prompt)" in runner
    assert "const confirmedField = findPromptField()" in runner  # do not validate a stale composer node
    assert "fallbackSafe: false" in source  # a stale/covered button must never receive a DOM fallback click
    assert "item.buttonLabel = buttonLabel(button)" in runner
    assert "clickResult = await clickFlowGenerateButton(button, confirmedField, item.prompt)" in runner
    assert runner.index("clickFlowGenerateButton(button, confirmedField, item.prompt)") < runner.index("button.click()")
    click_helper = source.split("async function clickFlowGenerateButton", 1)[1].split("async function waitForControls", 1)[0]
    assert 'type: "FLOWBATCH_TRUSTED_CLICK"' in click_helper
    assert "document.elementFromPoint(x, y)" in click_helper  # abort if another element covers the target
    assert "submitViaEnterSequence" not in source
    assert "requestSubmit" not in source


def test_flow_button_uses_scoped_debugger_mouse_click_and_detaches():
    manifest = json.loads((PROJECT_ROOT / "chrome_extension" / "manifest.json").read_text(encoding="utf-8"))
    worker = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    assert "debugger" in manifest["permissions"]
    assert 'message?.type === "FLOWBATCH_TRUSTED_CLICK"' in worker
    assert "chrome.debugger.attach({ tabId }, \"1.3\")" in worker
    assert '"Input.dispatchMouseEvent"' in worker
    assert 'type: "mousePressed"' in worker and 'type: "mouseReleased"' in worker
    assert "chrome.debugger.detach({ tabId })" in worker
    assert "Отладочный клик разрешён только из активной вкладки Google Flow" in worker


def test_flow_image_capture_uses_only_allowed_google_media_and_saves_before_report():
    manifest = json.loads((PROJECT_ROOT / "chrome_extension" / "manifest.json").read_text(encoding="utf-8"))
    worker = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    server = (PROJECT_ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")

    for host in (
        "https://flow-content.google/*", "https://*.flow-content.google/*",
        "https://googleusercontent.com/*", "https://*.googleusercontent.com/*",
        "https://storage.googleapis.com/*",
    ):
        assert host in manifest["host_permissions"]
    assert 'hostname.endsWith(".googleusercontent.com")' in worker
    assert 'redirect: "error"' in worker
    assert 'credentials: "omit"' in worker
    assert "MAX_FLOW_IMAGE_BYTES = 24 * 1024 * 1024" in worker
    assert 'localApi(`/api/flow/image?${query}`' in worker
    assert 'encodeURIComponent(leaseId)' in worker  # the scene lease travels with the image
    assert 'parsed.path == "/api/flow/image"' in server
    assert 'lease_id = parse_qs(parsed.query).get("lease_id"' in server
    assert 'target_dir = self.assets_dir / "images_flow"' in server
    assert 'raise ValueError("Изображение Flow ещё не сохранено в проект; сцена оставлена в очереди.")' in server


def test_flow_scene_is_not_reported_done_without_result_or_acknowledged_manual_confirmation():
    source = CONTENT_SCRIPT.read_text(encoding="utf-8")
    runner = source.split("async function runHeldPrompt", 1)[1].split("retryButton.addEventListener", 1)[0]
    result_wait = source.split("async function waitForResult", 1)[1].split("async function completePrompt", 1)[0]

    media = source.split("function visibleImageCandidates", 1)[1].split("function mediaSignatures", 1)[0]
    completion = source.split("async function completePrompt", 1)[1].split("async function runHeldPrompt", 1)[0]
    assert "await waitForSubmission(item)" in runner
    assert runner.index("await waitForSubmission(item)") < runner.index("await waitForResult(item)")
    assert runner.index("await waitForResult(item)") < runner.index('await completePrompt("done")')
    assert "naturalWidth < 256" in media and "naturalHeight < 256" in media
    assert "candidate && submissionSignal && !activity" in result_wait
    assert "await captureFlowImage(item)" in completion
    assert completion.index("await captureFlowImage(item)") < completion.index('send("FLOW_REPORT"')
    assert 'send("FLOW_CAPTURE_IMAGE", payload)' in source
    assert "180000" in result_wait  # bounded wait, then a visible failure/recovery control
    assert "newMedia.length" in result_wait
    assert "continueButton.hidden = !acknowledged" in runner
    assert "window.confirm" in source
    assert "Вы действительно видите готовое изображение" in source
    assert "Flow не подтвердил" in source


def test_flow_explicit_errors_retry_at_queue_tail_without_retrying_ambiguous_launches():
    source = CONTENT_SCRIPT.read_text(encoding="utf-8")
    error_detection = source.split("function flowErrorSnapshot", 1)[1].split("function flowBusy", 1)[0]
    result_wait = source.split("async function waitForResult", 1)[1].split("async function captureFlowImage", 1)[0]
    completion = source.split("async function completePrompt", 1)[1].split("async function runHeldPrompt", 1)[0]
    runner = source.split("async function runHeldPrompt", 1)[1].split("retryButton.addEventListener", 1)[0]

    assert "role='alert'" in error_detection
    assert "newFlowErrorMessage(item)" in source
    assert "newFlowErrorMessage(prompt)" in result_wait
    assert "error.explicitFlowFailure = true" in error_detection
    assert 'await completePrompt("error", error.message, true)' in runner
    assert 'retryable: result === "error" && retryable === true' in completion
    assert "attempt: Math.max(0, Number(item.attempts) || 0)" in completion
    assert "report?.retry_scheduled" in completion
    assert "перенесена в конец" in completion
    assert "Повтор сцены" in completion
    assert 'const signalText = submissionSignal ? "получен" : "не распознан"' in source


def test_omni_chat_is_excluded_and_send_arrow_requires_selected_image_model():
    source = CONTENT_SCRIPT.read_text(encoding="utf-8")
    prompt_finder = source.split("function findPromptField", 1)[1].split("function buttonLabel", 1)[0]
    button_finder = source.split("function findGenerateButton", 1)[1].split("function setText", 1)[0]
    positive_score = next(line for line in button_finder.splitlines() if "score += 12" in line)

    assert "withinAssistantSurface(element)" in prompt_finder
    assert "withinAssistantSurface(element)" in button_finder
    assert "const genericSend" in button_finder
    assert "inPromptBox && imageModelSelected" in button_finder
    assert "hasImageGenerationModel(promptBox)" in button_finder
    assert "nano" in source and "banana" in source
    assert "send" not in positive_score and "submit" not in positive_score
    assert "Поле чата Omni намеренно не используется" in source


def test_extension_panel_is_draggable_and_remembers_its_position():
    source = CONTENT_SCRIPT.read_text(encoding="utf-8")
    manifest = json.loads((PROJECT_ROOT / "chrome_extension" / "manifest.json").read_text(encoding="utf-8"))
    assert "moveButton.addEventListener(\"pointerdown\", beginPanelDrag)" in source
    assert "window.addEventListener(\"pointermove\", movePanel, true)" in source
    assert "chrome.storage.local.set" in source
    assert "storage" in manifest["permissions"]


def test_ai_studio_voice_automation_is_host_scoped_and_batches_are_split_per_scene():
    manifest = json.loads((PROJECT_ROOT / "chrome_extension" / "manifest.json").read_text(encoding="utf-8"))
    worker = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    voice = (PROJECT_ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    prompt_builder = (PROJECT_ROOT / "flowbatch" / "voice.py").read_text(encoding="utf-8")
    assert "https://aistudio.google.com/*" in manifest["host_permissions"]
    assert any("voice_content.js" in script.get("js", []) and "voice_audio.js" in script.get("js", []) and "https://aistudio.google.com/*" in script.get("matches", []) for script in manifest["content_scripts"])
    assert 'message?.type === "FLOWBATCH_TTS_TRUSTED_CLICK"' in worker
    assert "aistudio\\.google\\.com" in worker
    assert 'type: "mousePressed"' in worker and 'type: "mouseReleased"' in worker
    assert 'target === "aistudio" ? 8 : 80' in worker
    assert '"VOICE_PLAN", "VOICE_START"' in worker
    assert '"VOICE_REPORT_BATCH"' in worker and '"/api/voice/report-batch"' in worker
    assert "gemini-2.5-pro-preview-tts" in voice and "gemini-3.8-flash-tts" in voice
    assert "gemini-3.8-flash-lite-tts" in voice and "gemini-3.1-flash-tts-preview" in voice
    assert "gemini-2.5-flash-preview-tts" in voice
    assert 'const language = String(item.language || "en").toLowerCase();' in voice
    assert 'batch_id: item.batch_id' in voice
    assert "покажем число запросов по языкам" in (WEB_UI.read_text(encoding="utf-8").lower())
    assert "range_label" in voice and "FlowBatchVoiceAudio.splitAudio" in voice
    assert "splitAudio" in (PROJECT_ROOT / "chrome_extension" / "voice_audio.js").read_text(encoding="utf-8")
    assert "FLOWBATCH_TTS_TRUSTED_CLICK" in voice
    assert "<short pause>" in prompt_builder
    assert "findAiStudioGenerationError" in voice
    assert "Date.now() + 30000" in voice
    assert "Жду видимый активный элемент до 30 секунд" in voice
    assert "Date.now() + 8000" not in voice
    assert "status code:" in voice and "AI Studio отклонила TTS-запрос" in voice
    assert "setText(sceneInput, batchDirection)" in voice
    assert "setText(speechInput, speechText)" in voice
    assert 'model.startsWith("gemini-3.8-")' in voice
    assert "const speechText = transcriptOnlyModel ? String(item.narration || queuedFields.speechText).trim()" in voice
    assert "Scene/Sample Context не меняются" in voice
    assert "findSceneInputReady" in voice
    assert "movePanelAwayFrom(element)" in voice
    assert "visibleTtsGenerationStarted" in voice
    assert "за 20 секунд" in voice
    assert "^run(?:\\s|$)" in voice
    assert "Math.max(msg.timeout||3600000,3600000)" not in voice


def test_dashboard_labels_saved_flow_images_and_warns_about_preexisting_flow_results():
    source = WEB_UI.read_text(encoding="utf-8")
    assert "label='Фото сохранено'" in source
    assert "новое видимое изображение после подтверждённого запуска" in source
    assert "Старые результаты Flow сами не импортируются" in source
    assert "Скачайте изображения из проекта Flow и импортируйте их выше." not in source
    assert 'id="voiceModel"' in source and "languages:voiceLanguagesInUse()" in source
    model_catalog = (PROJECT_ROOT / "flowbatch" / "voice.py").read_text(encoding="utf-8")
    for model_id in (
        "gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts", "gemini-3.1-flash-tts-preview",
        "gemini-2.5-pro-preview-tts", "gemini-2.5-flash-preview-tts",
    ):
        assert model_id in model_catalog


def test_render_ui_offers_60fps_and_advanced_visual_subtitle_controls():
    source = WEB_UI.read_text(encoding="utf-8")
    assert '<option value="30" selected>30 fps</option>' in source
    assert '<option value="60">60 fps' in source
    for element_id in (
        "subtitleFont", "subtitleSize", "subtitleTextColor", "subtitleOutlineColor",
        "subtitleOutline", "subtitlePosition", "subtitleBoxColor", "subtitleBoxOpacity",
        "renderEncoder", "renderThreads", "renderVideoCount", "previewLanguageControls", "voiceLanguageList",
    ):
        assert f'id="{element_id}"' in source
    assert "subtitle_size_scale" in source and "subtitle_bottom_margin" in source
    assert 'id="renderImageStatus"' in source
    assert 'id="renderProgress"' in source and 'role="progressbar"' in source
    assert "renderStateVisible=renderJob&&['running','done','error','stopped'].includes(job.status)" in source
    assert "data.assets||{}" in source and "activeRenderScenes=data.scenes.filter" in source
    assert "renderScenes(data.scenes);renderLists(data.scenes)" in source
    assert "Ошибка обновления интерфейса/API" in source
    assert "Текущая папка проекта" in (PROJECT_ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")


def test_requeue_releases_the_held_prompt_before_polling_again():
    source = CONTENT_SCRIPT.read_text(encoding="utf-8")
    requeue = source.split('requeueButton.addEventListener("click"', 1)[1].split("async function poll", 1)[0]
    assert 'send("FLOW_RETRY")' in requeue
    assert "heldPrompt = null" in requeue
    assert "await poll()" in requeue


def test_flow_home_is_opened_and_new_project_is_clicked_once_before_scene_generation():
    source = CONTENT_SCRIPT.read_text(encoding="utf-8")
    controls = source.split("async function waitForControls", 1)[1].split("async function waitForReadyToSubmit", 1)[0]
    project_finder = source.split("function findNewFlowProjectButton", 1)[1].split("async function clickVisibleFlowAction", 1)[0]
    clicker = source.split("async function clickVisibleFlowAction", 1)[1].split("function findGenerateButton", 1)[0]
    ui = WEB_UI.read_text(encoding="utf-8")
    start = ui.split("async function startFlowQueue()", 1)[1].split("async function stopFlowQueue", 1)[0]

    assert "new project|новый проект" in project_finder
    assert "rect.left < window.innerWidth * 0.18" in project_finder  # avoid a sidebar action
    assert "if (!field && !projectCreationAttempted)" in controls
    assert controls.index("projectCreationAttempted = true") < controls.index("await clickVisibleFlowAction(newProjectButton)")
    assert 'type: "FLOWBATCH_TRUSTED_CLICK"' in clicker
    assert "button.click()" in clicker  # only after the debugger reports that no mouse press was sent
    assert "https://flow.google.com/" in start
    assert "window.open" in start


def test_ai_studio_opens_create_new_dialog_before_waiting_for_scene_fields_once():
    source = (PROJECT_ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    opener = source.split("async function findOrCreateSpeechInput", 1)[1].split("async function selectVoice", 1)[0]
    generate = source.split("async function generateBatch", 1)[1].split("async function report", 1)[0]

    assert "let createDialogClickAttempted = false" in opener
    assert "if (!createDialogClickAttempted)" in opener
    assert opener.count("await clickAiStudioElement(create)") == 1
    assert "create new dialog" in opener.lower()
    assert generate.index("await findOrCreateSpeechInput()") < generate.index("await findSceneInputReady()")


def test_google_account_switch_uses_operator_email_and_exact_visible_chooser_row():
    manifest = json.loads((PROJECT_ROOT / "chrome_extension" / "manifest.json").read_text(encoding="utf-8"))
    account_content = (PROJECT_ROOT / "chrome_extension" / "account_switch.js").read_text(encoding="utf-8")
    account_worker = (PROJECT_ROOT / "chrome_extension" / "account_switch_worker.js").read_text(encoding="utf-8")
    bridge = (PROJECT_ROOT / "chrome_extension" / "dashboard_bridge.js").read_text(encoding="utf-8")
    ui = WEB_UI.read_text(encoding="utf-8")
    content_scripts = manifest["content_scripts"]

    assert "tabs" in manifest["permissions"]
    assert "https://accounts.google.com/*" in manifest["host_permissions"]
    assert any("account_switch.js" in item.get("js", []) and "https://accounts.google.com/*" in item.get("matches", []) for item in content_scripts)
    assert any("dashboard_bridge.js" in item.get("js", []) and {f"http://127.0.0.1:{port}/*" for port in LOCAL_PORTS}.issubset(set(item.get("matches", []))) for item in content_scripts)
    assert "FLOWBATCH_ACCOUNT_SWITCH_START" in account_worker
    assert "FLOWBATCH_ACCOUNT_SWITCH_STATUS" in account_worker
    assert "FLOWBATCH_ACCOUNT_SWITCH_GET_TARGET" in account_worker
    assert "FLOWBATCH_ACCOUNT_SWITCH_UPDATE" in account_worker
    assert "chrome.tabs.query({ url: patterns })" in account_worker
    assert "chrome.tabs.create({ url: requestedPageUrl, active: true })" in account_worker
    assert "accounts.google.com" in account_worker and "accounts.google.com" in account_content
    assert "switch\\s+account|сменить\\s+аккаунт" in account_content
    assert "tokens.length === 1 && tokens[0] === target" in account_content
    assert '"ambiguous"' in account_content and '"not_found"' in account_content
    assert '"FLOWBATCH_ACCOUNT_CHOOSER_TRUSTED_CLICK"' in account_content
    assert '"FLOWBATCH_ACCOUNT_SWITCH_SERVICE_SELECT_CLICK"' in account_content and '"FLOWBATCH_ACCOUNT_SWITCH_SERVICE_SELECT_CLICK"' in account_worker
    assert "chrome.storage.session.get" in account_worker and "chrome.storage.session.set" in account_worker
    assert '"Input.dispatchMouseEvent"' in account_worker
    assert "Нажата только видимая строка" in account_content
    assert 'id="googleAccountEmail" type="email"' in ui
    assert "Введите email вручную" in ui
    assert "session storage расширения" in ui
    assert "chrome.storage.session" in account_worker
    assert "accountSwitchReady[service]=email" in ui
    assert "FLOWBATCH_ACCOUNT_SWITCH_START" in bridge and "FLOWBATCH_ACCOUNT_SWITCH_STATUS" in bridge
    assert "chrome.cookies" not in account_worker + account_content + bridge
    assert "/api/flow/queue" not in ui.split("async function switchGoogleAccount", 1)[1].split("async function waitForSwitchedService", 1)[0]
    assert "/api/voice/queue" not in ui.split("async function switchGoogleAccount", 1)[1].split("async function waitForSwitchedService", 1)[0]
    assert "round-robin" not in account_worker.lower() and "quota" not in account_worker.lower()


def test_entered_account_email_gates_queues_and_reuses_the_switched_service_tab():
    ui = WEB_UI.read_text(encoding="utf-8")
    flow_start = ui.split("async function startFlowQueue()", 1)[1].split("async function stopFlowQueue", 1)[0]
    voice_start = ui.split("async function startVoiceQueue()", 1)[1].split("async function stopVoiceQueue", 1)[0]
    switch = ui.split("async function switchGoogleAccount", 1)[1].split("async function waitForSwitchedService", 1)[0]

    assert "Boolean(targetAccountEmail())&&!accountReadyFor('flow')" in ui
    assert "Boolean(targetAccountEmail())&&!accountReadyFor('aistudio')" in ui
    assert "if(email&&!useSelectedAccount)" in flow_start
    assert "if(email&&!useSelectedAccount)" in voice_start
    assert "if(!await waitForSwitchedService('flow'))" in flow_start
    assert "if(!await waitForSwitchedService('aistudio'))" in voice_start
    assert "window.open('https://flow.google.com/','_blank')" in flow_start
    assert "window.open(voiceModelUrl(model),'_blank')" in voice_start  # opens AI Studio directly, like Flow
    assert "window.open('about:blank','_blank')" not in voice_start
    assert "tab.location.href=voiceModelUrl(model)" not in voice_start
    assert "tab.close()" not in voice_start.split("}catch(error){", 1)[1][:80]  # keep the tab visible on errors
    assert "api('/api/voice/plan'" in voice_start and "window.confirm(voicePlanConfirmation(plan))" in voice_start
    assert "Используется эта же вкладка Flow" in flow_start
    assert "Используется эта же вкладка AI Studio" in voice_start
    assert "Операция не запускает и не возобновляет очередь" in switch or "Очередь не запускалась" in switch
    assert "startFlowQueue(" not in switch and "startVoiceQueue(" not in switch
    assert "quota" not in switch.lower()


def test_flow_and_ai_studio_panels_start_and_stop_queues_from_the_service_tabs():
    flow = CONTENT_SCRIPT.read_text(encoding="utf-8")
    voice = (PROJECT_ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    worker = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")

    assert 'id="startQueue"' in flow and 'id="stopQueue"' in flow
    assert 'send("FLOW_START")' in flow and 'send("FLOW_STOP")' in flow
    assert '"FLOW_START"' in worker and '"/api/flow/queue"' in worker
    assert '"FLOW_STOP"' in worker and '"/api/flow/stop"' in worker
    assert "stopRequested || latestQueue?.status === \"stopped\"" in flow
    assert "Текущая уже отправленная генерация может завершиться" in flow

    assert 'id="voiceStart"' in voice and 'id="voiceStop"' in voice
    assert 'send("VOICE_PLAN")' in voice and 'send("VOICE_START", { plan_token: plan.plan_token })' in voice
    assert 'send("VOICE_STOP")' in voice
    assert '"VOICE_START"' in worker and '"/api/voice/queue"' in worker
    assert '"VOICE_STOP"' in worker and '"/api/voice/stop"' in worker
    assert "Текущий уже отправленный групповой запрос может завершиться" in voice


def test_ai_studio_held_scene_button_only_confirms_and_retries_the_existing_hold():
    voice = (PROJECT_ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    worker = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    handler = voice.split('retryHeldButton.addEventListener("click"', 1)[1].split("async function poll", 1)[0]

    assert 'id="voiceRetry"' in voice
    assert '["error_hold", "stopped"].includes(status.status)' in handler
    assert "window.confirm" in handler
    assert 'send("VOICE_RETRY")' in handler
    assert '"/api/voice/retry"' in worker
    assert "аудио сохранено" not in handler and 'report(item, "done"' not in handler
    assert "повторить всю группу можно только после вашей проверки" in voice


def test_selected_tts_settings_are_synchronized_without_account_identity():
    ui = WEB_UI.read_text(encoding="utf-8")
    bridge = (PROJECT_ROOT / "chrome_extension" / "dashboard_bridge.js").read_text(encoding="utf-8")
    worker = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    publisher = ui.split("function publishVoiceSettings(force=false)", 1)[1].split("window.addEventListener('message'", 1)[0]

    for setting in ("voice_name", "model", "direction", "languages"):
        assert setting in publisher
    assert "email" not in publisher.lower()
    assert "FLOWBATCH_VOICE_SETTINGS_SET" in bridge and "FLOWBATCH_VOICE_SETTINGS_SET" in worker
    assert "gemini-3.8-flash-tts" in worker and "gemini-3.8-flash-lite-tts" in worker
    assert "sanitizeVoiceSettings" in worker
    assert "JSON.stringify(settings)" in worker
    voice_panel = (PROJECT_ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    assert "currentModelVerified(syncedSettings.model)" in voice_panel
    assert "chrome.storage.onChanged.addListener" in voice_panel


def test_tab_queue_starts_preserve_the_explicit_operator_account_gate():
    ui = WEB_UI.read_text(encoding="utf-8")
    bridge = (PROJECT_ROOT / "chrome_extension" / "dashboard_bridge.js").read_text(encoding="utf-8")
    worker = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")

    assert "publishAccountGate()" in ui
    assert "FLOWBATCH_ACCOUNT_GATE_SET" in bridge and "FLOWBATCH_ACCOUNT_GATE_SET" in worker
    assert "chrome.storage.session.get(ACCOUNT_GATE_KEY)" in worker
    assert 'ensureAccountGate("flow")' in worker and 'ensureAccountGate("aistudio")' in worker
    assert 'await ensureAccountGate("flow")' in worker.split('if (message.type === "FLOW_RETRY")', 1)[1]
    assert 'await ensureAccountGate("aistudio")' in worker.split('if (message.type === "VOICE_RETRY")', 1)[1]


def test_extension_accepts_the_reported_8765_port_and_default_8766_without_side_effectful_probe():
    manifest = json.loads((PROJECT_ROOT / "chrome_extension" / "manifest.json").read_text(encoding="utf-8"))
    worker = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    server = (PROJECT_ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")
    account_worker = (PROJECT_ROOT / "chrome_extension" / "account_switch_worker.js").read_text(encoding="utf-8")

    assert "const SERVER_PORTS = [8765, 8766, 8767, 8768, 8769, 8770, 8080]" in worker
    assert 'fetch(`${baseUrl}/api/extension/health`' in worker
    for port in LOCAL_PORTS:
        assert f"http://127.0.0.1:{port}/*" in manifest["host_permissions"]
    assert 'parsed.path == "/api/extension/health"' in server
    assert "response_path == \"/api/extension/health\"" in server
    assert "8765|8766|8767|8768|8769|8770|8080" in account_worker
    assert 'const SERVER_URL = "http://127.0.0.1:8766";' not in worker


def test_release_versions_are_consistent_across_app_extension_and_ui():
    import flowbatch
    from flowbatch import web_server

    manifest = json.loads((PROJECT_ROOT / "chrome_extension" / "manifest.json").read_text(encoding="utf-8"))
    ui = WEB_UI.read_text(encoding="utf-8")
    assert flowbatch.__version__ == "1.16.5"
    assert web_server.FlowBatchHandler.server_version == f"FlowBatchLocal/{flowbatch.__version__}"
    assert f"<span>v{flowbatch.__version__}</span>" in ui
    assert manifest["version"] == "1.16.19"


def test_quota_modal_is_reported_as_quota_with_the_model_to_change():
    voice = (PROJECT_ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    # The AI Studio "Quota limit reached" modal must be recognised, not reported as an unknown refusal.
    assert "quota limit reached" in voice
    assert "function aiStudioRefusalMessage(apiError, modelId)" in voice
    assert voice.count("throw refusalError(apiError, model);") == 2  # quota-aware refusal objects
    assert "Выберите в программе в «Модель речи» модель" in voice


def test_flow_held_scene_retries_only_before_any_click_and_names_the_blocking_condition():
    source = CONTENT_SCRIPT.read_text(encoding="utf-8")
    ready = source.split("async function waitForReadyToSubmit", 1)[1].split("function visibleImageCandidates", 1)[0]
    runner = source.split("async function runHeldPrompt", 1)[1].split("retryButton.addEventListener", 1)[0]

    assert "lastReason" in ready and "Генерацию не нажимал" in ready
    assert "кнопка отправки Flow не найдена в композере" in ready
    # The automatic retry must only happen when nothing was submitted, and is capped.
    assert "!item.submitted && !stopRequested" in runner
    assert "(Number(item.preClickRetries) || 0) < 3" in runner
    assert runner.index("retryAfterPause = true") < runner.index("} else if (error?.explicitFlowFailure && item.submitted)")
    assert "if (heldPrompt === item) runHeldPrompt()" in runner


def test_flow_send_icon_buttons_are_recognised_inside_the_prompt_box():
    source = CONTENT_SCRIPT.read_text(encoding="utf-8")
    finder = source.split("function findGenerateButton", 1)[1].split("function setText", 1)[0]
    assert "arrow_forward|arrow_upward|send|north" in finder
    assert "if (inPromptBox &&" in finder


def test_program_window_can_be_pinned_above_other_apps_without_touching_other_windows():
    from flowbatch import topmost_window as tw

    # Only windows that appear after launch are pinned; pre-existing browser windows stay untouched.
    current = {1: "FlowBatch Studio - Google Chrome", 2: "Another page - Google Chrome", 3: "FlowBatch Studio - Google Chrome"}
    assert tw.windows_to_pin(current, baseline={3}, pinned=set(), discovering=True) == {1}
    # After discovery, the set is only maintained: a window that closed is dropped, a new one is not pinned.
    assert tw.windows_to_pin({1: "FlowBatch Studio - Google Chrome", 4: "FlowBatch Studio"}, baseline=set(), pinned={1, 9}, discovering=False) == {1}
    assert tw.title_matches("FlowBatch Studio - Microsoft Edge") and not tw.title_matches("Other FlowBatch Studio")


def test_program_window_falls_back_to_the_default_browser_off_windows_and_when_pinning_is_off(monkeypatch):
    from flowbatch import topmost_window as tw

    opened = []
    monkeypatch.setattr(tw.sys, "platform", "linux")
    assert tw.open_program_window("http://127.0.0.1:8765/", pin_on_top=True, fallback=opened.append) == "browser"
    monkeypatch.setattr(tw.sys, "platform", "win32")
    monkeypatch.setattr(tw, "find_app_browser", lambda candidates=None: None)
    assert tw.open_program_window("http://127.0.0.1:8765/", pin_on_top=True, fallback=opened.append) == "browser"
    assert tw.open_program_window("http://127.0.0.1:8765/", pin_on_top=False, fallback=opened.append) == "browser"
    assert opened == ["http://127.0.0.1:8765/"] * 3


def test_chrome_is_preferred_and_only_existing_browser_files_are_used(tmp_path, monkeypatch):
    from flowbatch import topmost_window as tw

    monkeypatch.setattr(tw.sys, "platform", "win32")  # browser search is Windows-only

    candidates = tw.browser_candidates({"LOCALAPPDATA": str(tmp_path / "local"), "ProgramFiles": str(tmp_path / "pf")})
    assert candidates[0] == tmp_path / "local" / "Google" / "Chrome" / "Application" / "chrome.exe"
    edge = tmp_path / "pf" / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    edge.parent.mkdir(parents=True)
    edge.write_text("", encoding="utf-8")
    assert tw.find_app_browser(candidates) == edge  # Chrome missing, Edge present


def test_requeue_messages_are_allowed_by_the_worker_and_reach_the_server_routes():
    """1.15.54: a failed save (Flow) or a quota/error group (AI Studio) goes to the end of its queue via the server."""
    worker = (PROJECT_ROOT / "chrome_extension" / "service_worker.js").read_text(encoding="utf-8")
    voice = (PROJECT_ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")
    server = (PROJECT_ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")
    allowed = worker.split("const queueTypes = [", 1)[1].split("];", 1)[0]
    assert '"FLOW_REQUEUE"' in allowed and '"VOICE_REQUEUE"' in allowed
    assert 'message.type === "FLOW_REQUEUE"' in worker and 'message.type === "VOICE_REQUEUE"' in worker
    assert '"/api/flow/requeue"' in worker and '"/api/voice/requeue"' in worker
    assert 'send("VOICE_REQUEUE"' in voice
    assert '"/api/flow/requeue"' in server and '"/api/voice/requeue"' in server
