## Version 1.16.17: group audio without clear pauses is split instead of held

- If a group of scenes has no clear pauses (for example, Gemini 3.8 models, which do not get the pause instruction in the Scene field), the splitter now looks for the quietest moments near the expected scene boundaries. Such a split is marked approximate. Cuts can be off by about 0.5 s when the speech has no pauses at all.
- Clear pauses are still used first; the strict rule is unchanged.

## Version 1.16.16: voice queue changes model and opens the queued model

- When the chosen TTS model reports a quota limit, the same scene group is sent again with the next model that this queue run has not used. The queue keeps running; nothing is held for a quota refusal.
- If the AI Studio tab shows another model than the queue needs, the tab opens that model's page itself and the queue continues there. This also applies to the automatic mode.
- The automatic mode no longer keeps an old-model tab: it opens the wanted model page.

## Version 1.16.15: screenshot requested from Telegram
- The Telegram bot button "📸 Экран" asks FlowBatch for a picture. The extension polls for the request, brings the Flow or AI Studio tab forward and sends the picture back.
- The "Скрин" button in the extension panel is removed.

## Version 1.16.4: voice languages from FlowBatch

- The voice panel now sends the selected languages (`languages`) instead of a single Russian checkbox. English is always included; Ukrainian and other languages appear only after their package is downloaded in FlowBatch.
- The settings line in the voice panel shows the chosen languages (for example, EN + UK). Older settings with `translate_to_russian` still work.
- No change to how audio is taken from AI Studio: groups, pauses and waiting are the same as in 1.16.3.

## Version 1.16.3: long voice groups finish before the file is taken

- A group of 2–3 minutes can take a long time to generate, and newer models (3.x, 3.8) write the audio as they go. The extension now waits for the page's own signal instead of a short timer: it takes the file only when the audio has stopped changing AND AI Studio no longer shows generation activity (Run button busy, Stop label, generating text).
- Long pauses in the stream are normal and no longer cut a group short. If the busy signal never clears, the extension takes a file that has been unchanged for 5 minutes. The overall wait for one group is up to 20 minutes.
- Shorter scene breaks (0.14 s) are accepted as "approximate" when no clear 0.26 s pause exists; wrong cuts are still refused.

## Version 1.16.1: AI Studio stop works at once

- Stop in the voice panel ends the group for good: no "check scene" loop, and "Start" continues only the missing tracks.
- The extension checks the stop request at every step (button search, click, generation), so it takes effect in about half a second.
- The extension presses AI Studio's own stop control while a group is generating (best effort; the button is found by its label).

## Version 1.16.0: automatic mode switches tabs

When FlowBatch's automatic mode is running, the service worker follows the server's tab command: it brings the Google Flow tab in front for photos, then the FlowBatch page, then the AI Studio voice page, then the FlowBatch page again for the render. If a tab for the target does not exist, it is opened in the same profile. Each switch is acknowledged back to FlowBatch, and the next queue starts only after that acknowledgement. The extension checks for commands every 30 seconds (`alarms` permission) and right after messages from the Flow and AI Studio tabs. The extension does not sign in, click through Google's login, or change the selected Google account in this mode.

## Version 1.15.0: generation timers in the panel

The side panel on Google Flow and AI Studio now shows the same generation timer as the FlowBatch Studio page: elapsed time of running work, average time per image or per voice track, and an estimate of the remaining time. Time is counted only while work runs; waiting, stopped or held queues do not advance it. The timer is read from FlowBatch's queue status and ticks locally between polls. Montage time is shown only in the FlowBatch web page.

## Version 1.14.1: speaker panel no longer blocks Gemini TTS groups

AI Studio's "Speaker settings" side panel could stay open after a voice was chosen. It covered the Scene and narration fields, so the group was held. The extension now closes that panel after the voice step and before each group. If it cannot be closed, the group is held before Run is clicked, with a message that says so.

## Version 1.14.0: grouped Gemini TTS requests

The AI Studio queue now sends one visible request per scene group (typically 10–25 scenes) instead of one per scene. The dashboard shows a plan (request count per language and scene ranges) and the extension asks for confirmation before the first request. After generation, the extension detects pauses in the returned audio, splits it into one WAV per scene and reports the files to FlowBatch. If clear pauses for every scene boundary are not found, the group is held for a manual check and nothing is saved. The extension loads `voice_audio.js` on AI Studio pages for this splitting step.

A visible Manifest V3 Chrome extension for the signed-in user's ordinary Google Flow and Google AI Studio tabs. It does not automate sign-in, read passwords/cookies/API keys, or call private generation APIs. FlowBatch must be running at `http://127.0.0.1:8765` or `:8766`; the extension binds to the open app origin and otherwise probes those local ports.

## Install / update

1. Start FlowBatch Studio and open its page in the same Chrome profile where you will use Google Flow and AI Studio.
2. In Chrome, open `chrome://extensions` and enable **Developer mode**.
3. Click **Load unpacked** and select this `chrome_extension` folder. For an existing unpacked extension, replace the files and click **Reload** once, then refresh the FlowBatch tab once so the extension receives the selected TTS settings and exact-port handshake.
4. Confirm Chrome permissions for Google Flow, Google AI Studio, `accounts.google.com`, the local FlowBatch server, the Google media hosts used by Flow images, `tabs`, and `debugger`.
5. Sign in to Google yourself in the normal way. FlowBatch never handles the login flow.

Chrome may show a permission warning because the manifest includes `debugger`, `tabs`, account chooser access, and Flow media host permissions. On extension updates, confirm the new permissions and click **Reload** once in `chrome://extensions`. Close DevTools for the active Google tab if Chrome refuses to attach.

## Google Flow image queue

Starting the Flow queue in FlowBatch opens `https://flow.google.com/` in the same browser profile. If the visible home gallery is open and the image composer is absent, the content script identifies the centered `New Project` / `Новый проект` button and clicks it once; an ambiguous click is never repeated automatically. The Flow content script reads each scene's image prompt only, verifies the prompt field and selected image model, checks the visible Generate button and its center point, and asks the service worker to send a Chrome Debugger `Input.dispatchMouseEvent` click to that Flow tab. The worker detaches immediately afterward. FlowBatch waits for a submission signal and a new stable, full-size **image** candidate before advancing; inserting text alone is not success. The image URL is taken from that visible DOM result, not from a generation API. The service worker accepts only HTTPS media from `flow-content.google`, `googleusercontent.com`, or `storage.googleapis.com`, fetches without cookies or credentials, rejects redirects and non-image responses, and posts at most 24 MiB to the local app. The local server validates the image signature, checks that it belongs to the current queue scene, and atomically saves it as `assets/images_flow/NNN.<ext>`. Flow is reported complete only after the file exists in the active project, so Render preflight can find it by scene number. Flow 1.9.10 reacquires the live prompt field and send button after UI re-renders, tolerates only whitespace normalization in the visible prompt text, and refuses DOM fallback clicks when the old button is stale, covered, or otherwise unverified.

A new, explicit Flow generation-error message is treated as a confirmed failure: the queue pauses for about 12 seconds, continues with the other scenes, then retries that scene once at the end. A second explicit failure is recorded as final. Timeouts, unclear clicks, missing launch acknowledgement, and ambiguous results are still held for manual review and are never auto-retried. Omni/chat is excluded. Results created before this update are not imported automatically; the queue only skips images already present in the local project, so inspect before starting it if old results already exist in Flow. The draggable panel saves its position and includes **Start queue** / **Stop queue**, so Flow work can be started without returning to FlowBatch. Stop prevents new scenes from launching; a generation already sent to Google Flow may finish. Keep the Flow tab open while the queue runs.

## Google AI Studio scene TTS

On FlowBatch's **Озвучка / Voiceover** page, choose a Gemini voice preset and one of the available TTS models. FlowBatch opens AI Studio with that model selected. If the visible Generate Speech landing screen is open, the extension clicks `Create new dialog` once and waits for the editor; it never repeats an uncertain click. The extension supports Gemini 3.8 Flash TTS, Gemini 3.8 Flash-Lite TTS, Gemini 3.1 Flash TTS Preview, Gemini 2.5 Pro Preview TTS, and Gemini 2.5 Flash Preview TTS. The extension:

- takes only the scene's `narration` field; it never sends the image prompt;
- submits one TTS request per scene, with no text chunking; for both Gemini 3.8 models it inserts only the verbatim narration after `Narration:` into the speech block and leaves `Scene` and `Sample Context` untouched; for other models it puts style in `Scene` and narration alone in the speech block;
- selects the requested voice in the visible AI Studio UI, waits up to 30 seconds for the visible active `Run` / `Generate Speech` button, moves its own panel away if it overlaps that button, and sends one host-scoped Chrome Debugger click with a short AI Studio hover delay;
- captures a newly produced audio file and returns it to the local app, which saves it as `assets/audio_ai_studio/NNN.<ext>`;
- skips scenes that already have numbered audio and scenes with zero duration.

The narration remains a single request. After one click, the extension first waits up to 20 seconds for visible evidence that AI Studio started; without it, the scene is held and no second click is sent. For non-3.8 models, style instructions and occasional native `<short pause>` TTS cues guide natural pauses. For Gemini 3.8 the transcript is passed verbatim, with no injected style or pause markers. The renderer does not insert silent gaps. A scene is not marked complete until new audio is captured and saved. If the field, click, or audio result is ambiguous, the scene is held. The current-scene safety hold is persisted in the project, so restarting FlowBatch will not automatically duplicate it. The AI Studio tab panel has **Start queue** and **Stop queue** controls. Start uses the voice preset, exact model, style direction, and EN/RU setting synchronized from FlowBatch; it refuses to run if the visible AI Studio model does not match. Stop prevents later language tracks from launching, but an already-sent Google request may finish. For an `error_hold` or stopped current scene, check AI Studio and ensure the old request is finished, then use **«Проверил AI Studio — повторить сцену»** and confirm. This invokes only the existing held-scene retry workflow; it never declares unsaved audio complete.

The model is selected by the user in FlowBatch and held constant for the entire queue. Google plans to disable both Gemini 2.5 Preview TTS models on 17 November 2026; FlowBatch does not switch models automatically.

The AI Studio panel is draggable and remembers its position. The AI Studio tab may be minimized, but do not close it while a queue is active.

## On-demand Google account switch

In FlowBatch Studio **Settings**, the current operator enters the exact email for an account already signed in to the same browser profile, then clicks **Switch in Flow** or **Switch in AI Studio**. The field is cleared on page reload and is not written to the project or local server; while one explicit request is active, the extension keeps it temporarily in `chrome.storage.session` and clears it after returning the result. Each action activates an existing visible service tab (or opens one) and follows the visible account menu: Flow avatar → `Сменить аккаунт`; AI Studio bottom-left account control → `Switch account`; then the Google chooser. A content script looks only for one visible row whose email exactly equals the operator's input and sends one bounded debugger click to that row. If the email is absent, appears ambiguously, the menu is uncertain, or the click cannot be confirmed, it stops without choosing another account.

This action does not start or resume a Flow/TTS queue. If an email is entered in Settings, starting or retrying that service's queue is blocked until its explicit switch action succeeds; this gate applies to the in-tab controls too, and only per-service required/confirmed booleans are held in extension session storage. The queue then reuses the switched service tab rather than opening a fresh identity context. Changing the email clears the in-page confirmation. Account selection is never triggered by quota/errors; there is no account counting, cycling, round-robin, password reading, or cookie access. A target email may differ between operators because each person enters their own value on that page.

## Scope and local server

- The Flow click handler accepts only validated visible controls from Flow page matches.
- The TTS click handler accepts only messages from `https://aistudio.google.com/`.
- The extension service worker connects only to the loopback app at `127.0.0.1` on ports 8765–8770 or 8080. It learns the exact origin from the FlowBatch bridge and can probe every supported port; no port is hardcoded as the only server address.
- The extension captures only the new visible Flow image used by the active scene and writes it to the current project's `assets/images_flow/`. It does not enumerate Flow history or use a private image-generation API. TTS audio is captured from the visible AI Studio page and saved by FlowBatch in the current project; CapCut timelines are not opened.
- Google sign-in remains manual. Account switching is only the explicit operator-entered, visible workflow above; the extension does not inspect account counts, rotate identities, or switch after a quota error.
- ADS Power or another Chromium fork is not verified. It must support Manifest V3 content scripts, the `storage` permission, `chrome.debugger` visible clicks, and the local FlowBatch origin; installing extensions alone does not guarantee compatibility.

Source files are plain JavaScript and a Manifest V3 JSON file. Inspect them before loading; there is no remote extension server component.

## Version 1.15.54 (app): retries and requeue

- Flow: a failed scene waits 60 s (`retrying_in_60s`) and is retried at the end of the queue. If saving its image fails twice, the extension calls `POST /api/flow/requeue` (service worker message `FLOW_REQUEUE`). After 3 passes the scene is failed.
- AI Studio: a failed group is retried once after 60 s; if that fails, `VOICE_REQUEUE` moves it to the end of the queue (up to 3 passes). Quota errors (429, `RESOURCE_EXHAUSTED`, "quota") switch the model, or hold the group as `quota_hold` when no model is left.
- The manifest version stays `1.16.17`: a lower version number would stop Chrome from updating the extension.
