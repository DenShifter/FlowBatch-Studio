from __future__ import annotations

import asyncio
import base64
import mimetypes
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

from .models import SceneSpec
from .voice import AI_STUDIO_VOICE_URL

LogCallback = Callable[[str], None]
ReadyCallback = Callable[[str], None]

FLOW_URL = "https://labs.google/fx/tools/flow"
AI_STUDIO_URL = AI_STUDIO_VOICE_URL
CAPCUT_URL = "https://www.capcut.com/editor"
_BROWSER_LOCK = threading.Lock()
DEFAULT_FLOW_SCENE_PAUSE_SEC = 1.5
DEFAULT_FLOW_SUBMIT_SETTLE_MS = 450
DEFAULT_FLOW_START_CONFIRM_SEC = 15.0
DEFAULT_FLOW_SUBMIT_RETRIES = 3


class BrowserAutomationError(RuntimeError):
    pass


def default_profile_dir() -> Path:
    base = Path(os.environ.get("APPDATA", Path.home() / ".config"))
    return base / "FlowBatchStudio" / "browser-profile"


def _load_playwright():
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise BrowserAutomationError(
            "Playwright не установлен. В папке проекта выполните: "
            "python -m pip install -r requirements.txt, затем python -m playwright install chromium."
        ) from exc
    return async_playwright


async def _launch_context(profile_dir: Path, minimized: bool = True):
    """Launch an installed, branded browser for manual account sign-in.

    Google may reject the Playwright-bundled Chromium as an unsupported browser. Use
    the user's installed Chrome/Edge binaries without hiding automation signals or
    altering browser security settings.
    """
    async_playwright = _load_playwright()
    manager = await async_playwright().start()
    args = ["--start-minimized"] if minimized and os.name == "nt" else []
    requested = os.environ.get("FLOWBATCH_BROWSER", "").strip().lower()
    if requested in {"chrome", "msedge"}:
        channels = [requested]
    elif os.name == "nt":
        channels = ["chrome", "msedge"]
    else:
        channels = ["chrome"]

    errors: list[str] = []
    for channel in channels:
        try:
            channel_profile = profile_dir / channel
            channel_profile.mkdir(parents=True, exist_ok=True)
            context = await manager.chromium.launch_persistent_context(
                user_data_dir=str(channel_profile),
                channel=channel,
                headless=False,
                args=args,
                # Playwright normally disables Chromium's sandbox. Restore the browser's
                # security sandbox; Google also surfaces --no-sandbox as unsupported.
                ignore_default_args=["--no-sandbox"],
                viewport={"width": 1440, "height": 900},
                accept_downloads=True,
            )
            return manager, context
        except Exception as exc:
            errors.append(f"{channel}: {exc}")

    await manager.stop()
    choices = "Google Chrome or Microsoft Edge" if os.name == "nt" else "Google Chrome"
    raise BrowserAutomationError(
        f"Не удалось запустить установленный браузер ({choices}). Установите или обновите его, "
        "затем повторите вход. FlowBatch намеренно не подменяет сигналы автоматизации и не обходит "
        "проверки Google. Подробности: " + " | ".join(errors[-2:])
    )


def _url_for_service(service: str) -> str:
    return {
        "flow": FLOW_URL,
        "voice": AI_STUDIO_URL,
        "capcut": CAPCUT_URL,
    }.get(service, FLOW_URL)


def start_sign_in_window(
    profile_dir: str | Path,
    service: str,
    done_event: threading.Event,
    ready_callback: ReadyCallback | None = None,
    log: LogCallback | None = None,
) -> threading.Thread:
    """Open a normal browser window for manual sign-in; never enters credentials for the user."""
    profile = Path(profile_dir).expanduser()

    def worker() -> None:
        try:
            asyncio.run(_sign_in_window(profile, service, done_event, ready_callback, log))
        except Exception as exc:  # forwarded to the UI log
            if log:
                log(f"Окно авторизации: {exc}")

    thread = threading.Thread(target=worker, name="FlowBatch-sign-in", daemon=True)
    thread.start()
    return thread


async def _sign_in_window(
    profile_dir: Path,
    service: str,
    done_event: threading.Event,
    ready_callback: ReadyCallback | None,
    log: LogCallback | None,
) -> None:
    if not _BROWSER_LOCK.acquire(blocking=False):
        raise BrowserAutomationError("Браузер уже занят другой операцией FlowBatch.")
    manager = context = None
    try:
        profile_dir.mkdir(parents=True, exist_ok=True)
        manager, context = await _launch_context(profile_dir, minimized=False)
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(_url_for_service(service), wait_until="domcontentloaded", timeout=90000)
        if log:
            log("Открылся обычный браузер. Войдите в аккаунт Google/CapCut вручную, если это требуется.")
        if ready_callback:
            ready_callback(page.url)
        while not done_event.is_set():
            try:
                if page.is_closed() or not context.pages:
                    if log:
                        log("Окно авторизации закрыто. Браузер освобождён; его можно открыть снова.")
                    break
            except Exception:
                if log:
                    log("Окно авторизации завершилось. Браузер освобождён; его можно открыть снова.")
                break
            await asyncio.sleep(0.25)
    finally:
        try:
            if context:
                await context.close()
        finally:
            try:
                if manager:
                    await manager.stop()
            finally:
                _BROWSER_LOCK.release()


async def _new_task_page(profile_dir: Path, url: str, minimized: bool, log: LogCallback | None):
    if not _BROWSER_LOCK.acquire(blocking=False):
        raise BrowserAutomationError("Браузер занят. Завершите авторизацию или дождитесь текущей задачи.")
    manager = context = None
    try:
        profile_dir.mkdir(parents=True, exist_ok=True)
        manager, context = await _launch_context(profile_dir, minimized=minimized)
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=90000)
        await page.wait_for_timeout(1500)
        return manager, context, page
    except Exception:
        if context:
            await context.close()
        if manager:
            await manager.stop()
        _BROWSER_LOCK.release()
        raise


async def _close_task_page(manager, context) -> None:
    try:
        await context.close()
    finally:
        try:
            await manager.stop()
        finally:
            _BROWSER_LOCK.release()


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event and cancel_event.is_set():
        raise BrowserAutomationError("Операция остановлена пользователем.")


async def _visible(page, locator) -> bool:
    try:
        return await locator.is_visible()
    except Exception:
        return False


async def _enabled(locator) -> bool:
    try:
        if not await locator.is_enabled():
            return False
        aria = await locator.get_attribute("aria-disabled")
        return str(aria or "").lower() != "true"
    except Exception:
        return False


async def _has_blocking_overlay_or_spinner(page) -> str | None:
    """Return a short reason if a modal dialog, backdrop, or active generation spinner blocks the composer."""
    try:
        modal_locator = page.locator(
            "[role='dialog'][aria-modal='true'], [aria-modal='true'], .cdk-overlay-backdrop-showing"
        )
        for idx in range(min(await modal_locator.count(), 15)):
            item = modal_locator.nth(idx)
            if await _visible(page, item):
                label = ""
                try:
                    label = (await item.inner_text(timeout=500))[:120].strip()
                except Exception:
                    pass
                return f"модальное окно/оверлей ({label or 'dialog'})"
    except Exception:
        pass

    try:
        busy_locator = page.locator("[role='progressbar'], [aria-busy='true']")
        for idx in range(min(await busy_locator.count(), 25)):
            item = busy_locator.nth(idx)
            if await _visible(page, item):
                return "активный индикатор загрузки/генерации"
    except Exception:
        pass
    return None


async def _flow_generation_started(page, field, submit_btn, expected_prompt: str, before_ids: set) -> str | None:
    """Check explicit signs that Google Flow accepted the generation request."""
    try:
        snapshots = await _image_snapshots(page)
        if any((item["src"], item["w"], item["h"]) not in before_ids for item in snapshots):
            return "новое изображение в выдаче"
    except Exception:
        pass

    if submit_btn is not None:
        try:
            if not await _enabled(submit_btn):
                return "кнопка генерации перешла в disabled"
            btn_text = await submit_btn.evaluate(
                "el => [el.innerText, el.getAttribute('aria-label'), el.getAttribute('title')]"
                ".filter(Boolean).join(' ').trim()"
            )
            if re.search(r"generating|creating|cancel|stop|созда[её]тся|отмен|останов", str(btn_text), re.I):
                return f"смена состояния кнопки ({btn_text[:40]})"
        except Exception:
            pass

    try:
        busy_locator = page.locator("[role='progressbar'], [aria-busy='true']")
        for idx in range(min(await busy_locator.count(), 25)):
            if await _visible(page, busy_locator.nth(idx)):
                return "индикатор прогресса/очереди"
    except Exception:
        pass

    try:
        status_locator = page.locator("[role='status'], [aria-live='polite'], [aria-live='assertive']")
        for idx in range(min(await status_locator.count(), 20)):
            node = status_locator.nth(idx)
            if not await _visible(page, node):
                continue
            txt = (await node.inner_text(timeout=400)).strip()
            if re.search(r"generating|creating|queued|processing|rendering|созда[её]тся|генерир|в очереди", txt, re.I):
                return f"статус очереди ({txt[:50]})"
    except Exception:
        pass

    if field is not None:
        try:
            current_val = await _read_field_value(field)
            if _norm_prompt(current_val) != _norm_prompt(expected_prompt) and not current_val.strip():
                return "поле промпта очищено после отправки"
        except Exception:
            pass
    return None


def _norm_prompt(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u00a0", " ")).strip()


async def _read_field_value(field) -> str:
    try:
        return str(
            await field.evaluate(
                "el => (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)"
                " ? (el.value || '') : (el.innerText || el.textContent || '')"
            )
        )
    except Exception:
        return ""


async def _find_text_input(page, purpose: str):
    selectors = "textarea, input:not([type]), [contenteditable='true'], [role='textbox']"
    locator = page.locator(selectors)
    candidates: list[tuple[int, object]] = []
    count = min(await locator.count(), 100)
    prompt_words = re.compile(r"prompt|describe|type|напишите|опишите|промпт|create|speech|text|script|текст|речь|сценар", re.I)
    for index in range(count):
        item = locator.nth(index)
        if not await _visible(page, item):
            continue
        try:
            meta = await item.evaluate(
                "el => [el.getAttribute('placeholder'),el.getAttribute('aria-label'),"
                "el.getAttribute('data-placeholder'),el.getAttribute('data-testid'),el.innerText]."
                "filter(Boolean).join(' ')"
            )
            rect = await item.bounding_box()
            if not rect or rect["width"] < 120 or rect["height"] < 25:
                continue
            score = 0
            if prompt_words.search(str(meta)):
                score += 25
            if await item.get_attribute("contenteditable") == "true":
                score += 5
            tag = await item.evaluate("el => el.tagName.toLowerCase()")
            if tag == "textarea":
                score += 5
            score += min(rect["width"] / 100, 8) + min(rect["height"] / 30, 5)
            if purpose == "voice" and re.search(r"speech|script|text|текст|речь", str(meta), re.I):
                score += 20
            if purpose == "flow" and re.search(r"prompt|describe|промпт|опишите", str(meta), re.I):
                score += 20
            candidates.append((score, item))
        except Exception:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


async def _find_submit_button(page, field, purpose: str, *, require_enabled: bool = True):
    field_box = await field.bounding_box()
    if not field_box:
        return None, ""
    field_right = field_box["x"] + field_box["width"]
    field_bottom = field_box["y"] + field_box["height"]
    locator = page.locator("button, [role='button'], input[type='submit'], [tabindex='0']")
    count = min(await locator.count(), 300)
    candidates: list[tuple[float, object, str]] = []
    blocked = re.compile(r"close|cancel|stop|add|plus|settings|menu|library|collection|закрыть|отмена|остановить|добавить|настройки|библиотек", re.I)
    action = re.compile(
        r"generate|send|submit|create|run|создать|сгенерировать|отправить|запустить|arrow_forward|arrow_upward|north|send prompt",
        re.I,
    )
    if purpose == "voice":
        action = re.compile(r"generate speech|generate audio|generate|run|создать|сгенерировать|генерировать", re.I)
    for index in range(count):
        item = locator.nth(index)
        if not await _visible(page, item):
            continue
        if require_enabled and not await _enabled(item):
            continue
        try:
            meta = await item.evaluate(
                "el => [el.getAttribute('aria-label'),el.getAttribute('title'),el.innerText,"
                "el.getAttribute('data-testid')].filter(Boolean).join(' ').replace(/\\s+/g,' ').trim()"
            )
            if blocked.search(str(meta)):
                continue
            rect = await item.bounding_box()
            if not rect or rect["width"] < 24 or rect["height"] < 20 or rect["width"] > 220 or rect["height"] > 120:
                continue
            explicit = bool(action.search(str(meta)))
            near_lower_right = rect["x"] >= field_right - 230 and rect["y"] >= field_bottom - 150
            near_editor = rect["x"] >= field_box["x"] - 220 and rect["x"] <= field_right + 120 and rect["y"] <= field_bottom + 180
            if explicit:
                score = 100 + (20 if near_lower_right else 0)
            elif near_lower_right and near_editor:
                score = 45
                try:
                    has_icon = await item.locator("svg, [data-icon], mat-icon").count() > 0
                except Exception:
                    has_icon = False
                score += 12 if has_icon else 0
            else:
                continue
            candidates.append((score, item, str(meta)))
        except Exception:
            continue
    if candidates:
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        score, button, label = candidates[0]
        if score >= 45:
            return button, label or "кнопка генерации"
    return None, ""


async def _wait_flow_composer_ready(
    page,
    *,
    timeout_sec: float = 45.0,
    log: LogCallback | None = None,
    cancel_event: threading.Event | None = None,
):
    """Wait until the Flow prompt input is visible, enabled, and not blocked by modal overlays or previous spinners."""
    deadline = time.monotonic() + timeout_sec
    last_reason = "ожидание поля ввода промпта"
    new_project_clicked = False
    while time.monotonic() < deadline:
        _check_cancel(cancel_event)
        overlay = await _has_blocking_overlay_or_spinner(page)
        if overlay:
            last_reason = overlay
            await page.wait_for_timeout(350)
            continue
        field = await _find_text_input(page, "flow")
        if field is not None and await _visible(page, field) and await _enabled(field):
            return field
        if field is None and not new_project_clicked:
            try:
                new_proj = page.locator("button, [role='button'], a[href]").filter(
                    has_text=re.compile(r"^(?:(?:add|create|создать|добавить)\s+)?(?:new project|новый проект)$", re.I)
                )
                if await new_proj.count() > 0 and await _visible(page, new_proj.first) and await _enabled(new_proj.first):
                    new_project_clicked = True
                    if log:
                        log("Flow: открыт главный экран — нажимаю «Новый проект» и жду появления композера…")
                    await new_proj.first.scroll_into_view_if_needed(timeout=5000)
                    await new_proj.first.click(timeout=5000)
                    await page.wait_for_timeout(900)
                    continue
            except Exception:
                pass
        last_reason = "поле ввода промпта не активно или ещё рендерится"
        await page.wait_for_timeout(350)

    body = ""
    try:
        body = (await page.locator("body").inner_text(timeout=3000))[:12000]
    except Exception:
        pass
    blocker = _page_text_has_blocker(body)
    if blocker:
        raise BrowserAutomationError(blocker)
    raise BrowserAutomationError(
        f"Flow UI не перешёл в готовое состояние за {timeout_sec:.0f} с ({last_reason})."
    )


async def _fill_and_verify_flow_prompt(
    page,
    prompt: str,
    *,
    settle_ms: int = DEFAULT_FLOW_SUBMIT_SETTLE_MS,
    timeout_sec: float = 15.0,
    cancel_event: threading.Event | None = None,
):
    """Fill prompt, allow React/SPA state to settle, and wait until the Generate button becomes visible & enabled."""
    field = await _wait_flow_composer_ready(page, timeout_sec=timeout_sec, cancel_event=cancel_event)
    await field.scroll_into_view_if_needed(timeout=5000)
    await field.click(timeout=5000)
    try:
        await field.fill(prompt, timeout=12000)
    except Exception:
        await page.keyboard.press("Control+A")
        await page.keyboard.insert_text(prompt)
    await page.wait_for_timeout(max(200, int(settle_ms)))

    deadline = time.monotonic() + timeout_sec
    last_reason = "кнопка запуска ещё не активировалась"
    while time.monotonic() < deadline:
        _check_cancel(cancel_event)
        live_field = await _find_text_input(page, "flow")
        if live_field is None or not await _visible(page, live_field) or not await _enabled(live_field):
            last_reason = "поле ввода обновилось и временно недоступно"
            await page.wait_for_timeout(250)
            continue
        actual_text = await _read_field_value(live_field)
        if _norm_prompt(actual_text) != _norm_prompt(prompt):
            try:
                await live_field.fill(prompt, timeout=6000)
            except Exception:
                pass
            await page.wait_for_timeout(max(200, int(settle_ms)))
            last_reason = "текст промпта в поле ещё не синхронизировался"
            continue
        overlay = await _has_blocking_overlay_or_spinner(page)
        if overlay:
            last_reason = overlay
            await page.wait_for_timeout(250)
            continue
        button, label = await _find_submit_button(page, live_field, "flow", require_enabled=True)
        if button is not None and await _visible(page, button) and await _enabled(button):
            return live_field, button, label
        last_reason = "кнопка генерации не видна или disabled"
        await page.wait_for_timeout(250)
    raise BrowserAutomationError(f"После вставки промпта кнопка запуска не готова ({last_reason}).")


async def _save_flow_diagnostics(page, diag_dir: Path, scene_number: int, stage: str, reason: str) -> list[Path]:
    """Save screenshot and HTML snapshot on launch/generation failure without aborting the batch."""
    saved: list[Path] = []
    try:
        diag_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe_stage = re.sub(r"[^a-zA-Z0-9_-]+", "_", stage)[:32]
        png_path = diag_dir / f"scene_{scene_number:03d}_{safe_stage}_{stamp}.png"
        html_path = diag_dir / f"scene_{scene_number:03d}_{safe_stage}_{stamp}.html"
        try:
            await page.screenshot(path=str(png_path), full_page=False, timeout=8000)
            saved.append(png_path)
        except Exception:
            pass
        try:
            content = await page.content()
            header = f"<!-- scene={scene_number:03d} stage={stage} reason={reason} url={page.url} -->\n"
            html_path.write_text(header + content, encoding="utf-8", errors="replace")
            saved.append(html_path)
        except Exception:
            pass
    except Exception:
        pass
    return saved


async def _click_submit(page, field, purpose: str) -> str:
    button, label = await _find_submit_button(page, field, purpose, require_enabled=True)
    if button is not None:
        try:
            await button.scroll_into_view_if_needed(timeout=5000)
            overlay = await _has_blocking_overlay_or_spinner(page)
            if overlay:
                raise BrowserAutomationError(f"Кнопка генерации перекрыта: {overlay}")
            await button.click(timeout=8000)
            return label or "кнопка генерации"
        except BrowserAutomationError:
            raise
        except Exception as exc:
            raise BrowserAutomationError(f"Кнопка генерации найдена, но клик не прошёл: {exc}") from exc

    # The prompt editor's Enter action is a fallback only; it can be disabled by the site.
    try:
        await field.press("Enter", timeout=3000)
        return "Enter"
    except Exception as exc:
        raise BrowserAutomationError("Не удалось найти активную кнопку генерации или отправить Enter.") from exc


def _page_text_has_blocker(text: str) -> str | None:
    checks = [
        (r"captcha|verify you are human|подтвердите, что вы человек", "Страница запросила CAPTCHA/проверку. Пройдите её вручную в браузере и повторите."),
        (r"quota exceeded|resource exhausted|rate.?limit|daily limit|слишком много запросов|лимит запросов", "Сервис сообщил об ограничении/лимите. Подождите или проверьте квоту аккаунта."),
        (r"sign in|log in|войти в аккаунт|sign in with google", "Сначала войдите в нужный аккаунт вручную в браузере FlowBatch."),
    ]
    for pattern, message in checks:
        if re.search(pattern, text, re.I):
            return message
    return None


async def _image_snapshots(page) -> list[dict]:
    try:
        return await page.locator("img").evaluate_all(
            "els => els.map((im,i)=>({i,src:im.currentSrc||im.src||'',w:im.naturalWidth||0,"
            "h:im.naturalHeight||0,alt:im.alt||''})).filter(x=>x.src&&x.w>=256&&x.h>=256)"
        )
    except Exception:
        return []


async def _fetch_blob_from_page(page, url: str) -> tuple[bytes, str] | None:
    try:
        result = await page.evaluate(
            """async (url) => {
              try {
                const response = await fetch(url, {credentials: 'include'});
                if (!response.ok) return null;
                const blob = await response.blob();
                const data = new Uint8Array(await blob.arrayBuffer());
                let bin = '';
                for (let i = 0; i < data.length; i += 32768) {
                  bin += String.fromCharCode(...data.subarray(i, Math.min(data.length, i + 32768)));
                }
                return {base64: btoa(bin), type: blob.type || ''};
              } catch (_) { return null; }
            }""",
            url,
        )
        if result and result.get("base64"):
            return base64.b64decode(result["base64"]), result.get("type", "")
    except Exception:
        return None
    return None


async def _download_page_asset(page, context, url: str) -> tuple[bytes, str]:
    if url.startswith("data:"):
        header, encoded = url.split(",", 1)
        mime = header[5:].split(";", 1)[0]
        if ";base64" in header:
            return base64.b64decode(encoded), mime
        from urllib.parse import unquote_to_bytes
        return unquote_to_bytes(encoded), mime

    page_blob = await _fetch_blob_from_page(page, url)
    if page_blob and page_blob[0]:
        return page_blob

    try:
        response = await context.request.get(url, timeout=45000)
        if response.ok:
            body = await response.body()
            return body, response.headers.get("content-type", "")
    except Exception:
        pass
    raise BrowserAutomationError("Браузер увидел новый медиафайл, но не смог получить его данные.")


def _extension_for_mime(mime: str, kind: str, data: bytes) -> str:
    content = (mime or "").split(";", 1)[0].lower()
    if kind == "image":
        if "webp" in content:
            return ".webp"
        if "jpeg" in content or "jpg" in content:
            return ".jpg"
        if "avif" in content:
            return ".avif"
        return ".png"
    if content in {"audio/mpeg", "audio/mp3"} or data[:3] == b"ID3":
        return ".mp3"
    if content in {"audio/ogg", "application/ogg"} or data[:4] == b"OggS":
        return ".ogg"
    if content in {"audio/flac", "audio/x-flac"} or data[:4] == b"fLaC":
        return ".flac"
    if content in {"audio/mp4", "audio/m4a"}:
        return ".m4a"
    if content in {"audio/webm", "video/webm"}:
        return ".webm"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ".wav"
    return mimetypes.guess_extension(content) or ".wav"


async def _launch_flow_scene_with_retries(
    page,
    scene_number: int,
    prompt: str,
    before_ids: set,
    *,
    max_retries: int = DEFAULT_FLOW_SUBMIT_RETRIES,
    settle_ms: int = DEFAULT_FLOW_SUBMIT_SETTLE_MS,
    start_confirm_sec: float = DEFAULT_FLOW_START_CONFIRM_SEC,
    log: LogCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """Wait for UI readiness, fill prompt, scroll & click submit, and confirm start with exponential backoff."""
    total_attempts = max(1, int(max_retries))
    last_error = "не удалось подтвердить старт генерации"
    for attempt in range(1, total_attempts + 1):
        _check_cancel(cancel_event)
        try:
            if log:
                log(
                    f"Flow [сцена {scene_number:03d}]: попытка запуска {attempt}/{total_attempts} — "
                    "жду готовности поля промпта и кнопки генерации…"
                )
            field, button, button_label = await _fill_and_verify_flow_prompt(
                page, prompt, settle_ms=settle_ms, timeout_sec=20.0, cancel_event=cancel_event
            )
            await button.scroll_into_view_if_needed(timeout=5000)
            overlay = await _has_blocking_overlay_or_spinner(page)
            if overlay:
                raise BrowserAutomationError(f"Перед кликом обнаружена блокировка UI: {overlay}")
            if log:
                log(f"Flow [сцена {scene_number:03d}]: клик по кнопке «{button_label}», жду подтверждение старта…")
            await button.click(timeout=8000)

            confirm_deadline = time.monotonic() + max(2.0, float(start_confirm_sec))
            while time.monotonic() < confirm_deadline:
                _check_cancel(cancel_event)
                await page.wait_for_timeout(350)
                started_signal = await _flow_generation_started(page, field, button, prompt, before_ids)
                if started_signal:
                    if log:
                        log(f"Flow [сцена {scene_number:03d}]: старт подтверждён ({started_signal}).")
                    return True, started_signal
            last_error = f"за {start_confirm_sec:.0f} с после клика «{button_label}» не появился признак старта генерации"
        except BrowserAutomationError as exc:
            last_error = str(exc)
        except Exception as exc:
            last_error = f"ошибка взаимодействия с UI: {exc}"

        if attempt < total_attempts:
            backoff_sec = 1.5 * (2 ** (attempt - 1))  # 1.5 s -> 3.0 s -> 6.0 s
            if log:
                log(
                    f"Flow [сцена {scene_number:03d}]: старт не подтверждён ({last_error}). "
                    f"Повтор через {backoff_sec:.1f} с…"
                )
            await page.wait_for_timeout(int(backoff_sec * 1000))
    return False, last_error


async def _generate_flow_images(
    scenes: list[SceneSpec],
    output_dir: Path,
    profile_dir: Path,
    *,
    overwrite: bool,
    log: LogCallback | None,
    progress: Callable[[int, int, str], None] | None,
    cancel_event: threading.Event | None = None,
    scene_pause_sec: float = DEFAULT_FLOW_SCENE_PAUSE_SEC,
    max_submit_retries: int = DEFAULT_FLOW_SUBMIT_RETRIES,
    start_confirm_sec: float = DEFAULT_FLOW_START_CONFIRM_SEC,
    diagnostics_dir: Path | None = None,
) -> list[Path]:
    manager = context = None
    created: list[Path] = []
    retry_queue: list[SceneSpec] = []
    diag_root = diagnostics_dir or (output_dir.parent / "flow_diagnostics")
    pause_sec = max(0.0, float(scene_pause_sec))
    try:
        manager, context, page = await _new_task_page(profile_dir, FLOW_URL, True, log)
        if log:
            log("Google Flow открыт. Ожидаю полной стабилизации интерфейса…")
        await _wait_flow_composer_ready(page, timeout_sec=60.0, log=log, cancel_event=cancel_event)
        output_dir.mkdir(parents=True, exist_ok=True)

        work_items: list[tuple[SceneSpec, bool]] = [(s, False) for s in scenes]
        total = len(scenes)
        processed = 0
        launched_any = False

        while work_items:
            scene, is_requeued = work_items.pop(0)
            _check_cancel(cancel_event)
            if not is_requeued:
                processed += 1
            step_idx = min(processed, total)

            existing = sorted(output_dir.glob(f"{scene.number:03d}.*"))
            if existing and not overwrite:
                if log:
                    log(f"Сцена {scene.number:03d}: фото уже есть, пропускаю.")
                created.append(existing[0])
                if progress:
                    progress(step_idx, total, f"Пропуск сцены {scene.number:03d}")
                continue
            if overwrite and not is_requeued:
                for old_file in existing:
                    try:
                        old_file.unlink()
                    except OSError:
                        pass

            prompt = scene.prompt.strip()
            if not prompt:
                if log:
                    log(f"Flow [сцена {scene.number:03d}]: пустой промпт — сцена пропущена.")
                continue

            if launched_any and pause_sec > 0:
                if log:
                    log(f"Flow [сцена {scene.number:03d}]: пауза темпа батча {pause_sec:.1f} с перед следующим запуском…")
                await page.wait_for_timeout(int(pause_sec * 1000))

            # Guard against overlapping with a still-running previous scene
            await _wait_flow_composer_ready(page, timeout_sec=60.0, log=log, cancel_event=cancel_event)
            before = await _image_snapshots(page)
            before_ids = {(item["src"], item["w"], item["h"]) for item in before}

            started, start_detail = await _launch_flow_scene_with_retries(
                page,
                scene.number,
                prompt,
                before_ids,
                max_retries=max_submit_retries,
                start_confirm_sec=start_confirm_sec,
                log=log,
                cancel_event=cancel_event,
            )
            launched_any = True
            if not started:
                saved_diag = await _save_flow_diagnostics(page, diag_root, scene.number, "launch_failed", start_detail)
                diag_note = f" Диагностика: {', '.join(p.name for p in saved_diag)}." if saved_diag else ""
                if not is_requeued:
                    retry_queue.append(scene)
                    work_items.append((scene, True))
                    if log:
                        log(
                            f"Flow [сцена {scene.number:03d}]: не удалось запустить после {max_submit_retries} попыток "
                            f"({start_detail}).{diag_note} Сцена поставлена в конец очереди для повторного прохода."
                        )
                else:
                    if log:
                        log(
                            f"Flow [сцена {scene.number:03d}]: повторный проход также не запустил генерацию "
                            f"({start_detail}).{diag_note} Перехожу к следующей сцене без остановки батча."
                        )
                continue

            deadline = time.monotonic() + 240
            candidate: dict | None = None
            last_signature = None
            stable = 0
            fatal_blocker: str | None = None
            while time.monotonic() < deadline:
                _check_cancel(cancel_event)
                await page.wait_for_timeout(1000)
                snapshots = await _image_snapshots(page)
                new_items = [item for item in snapshots if (item["src"], item["w"], item["h"]) not in before_ids]
                if new_items:
                    new_items.sort(key=lambda item: (item["w"] * item["h"], item["i"]))
                    current = new_items[-1]
                    signature = (current["src"], current["w"], current["h"])
                    if signature == last_signature:
                        stable += 1
                    else:
                        stable = 0
                        last_signature = signature
                    if stable >= 2:
                        candidate = current
                        break
                body = ""
                try:
                    body = (await page.locator("body").inner_text(timeout=1500))[:12000]
                except Exception:
                    pass
                blocker = _page_text_has_blocker(body)
                if blocker:
                    fatal_blocker = blocker
                    break

            if fatal_blocker:
                await _save_flow_diagnostics(page, diag_root, scene.number, "blocked", fatal_blocker)
                raise BrowserAutomationError(fatal_blocker)

            if not candidate:
                reason = "таймаут ожидания готового изображения (240 с)"
                saved_diag = await _save_flow_diagnostics(page, diag_root, scene.number, "result_timeout", reason)
                diag_note = f" Диагностика: {', '.join(p.name for p in saved_diag)}." if saved_diag else ""
                if not is_requeued:
                    work_items.append((scene, True))
                    if log:
                        log(
                            f"Flow [сцена {scene.number:03d}]: {reason}.{diag_note} "
                            "Сцена перенесена в конец очереди; продолжаю батч."
                        )
                else:
                    if log:
                        log(
                            f"Flow [сцена {scene.number:03d}]: {reason} при повторном проходе.{diag_note} "
                            "Пропускаю сцену без падения батча."
                        )
                continue

            data, mime = await _download_page_asset(page, context, candidate["src"])
            if not data:
                saved_diag = await _save_flow_diagnostics(page, diag_root, scene.number, "empty_asset", "0 bytes")
                if log:
                    log(f"Flow [сцена {scene.number:03d}]: пустой ответ медиа ({len(saved_diag)} файлов диагностики).")
                continue
            ext = _extension_for_mime(mime, "image", data)
            target = output_dir / f"{scene.number:03d}{ext}"
            target.write_bytes(data)
            created.append(target)
            if log:
                log(f"Flow [сцена {scene.number:03d}]: сохранено {target.name} ({len(data) / 1048576:.1f} МБ).")
            if progress:
                progress(step_idx, total, f"Фото {scene.number:03d} сохранено")
        return created
    finally:
        if manager and context:
            await _close_task_page(manager, context)


def generate_flow_images(
    scenes: list[SceneSpec],
    output_dir: str | Path,
    profile_dir: str | Path | None = None,
    *,
    overwrite: bool = False,
    log: LogCallback | None = None,
    progress: Callable[[int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
    scene_pause_sec: float = DEFAULT_FLOW_SCENE_PAUSE_SEC,
    max_submit_retries: int = DEFAULT_FLOW_SUBMIT_RETRIES,
    start_confirm_sec: float = DEFAULT_FLOW_START_CONFIRM_SEC,
    diagnostics_dir: str | Path | None = None,
) -> list[Path]:
    return asyncio.run(
        _generate_flow_images(
            scenes,
            Path(output_dir),
            Path(profile_dir or default_profile_dir()),
            overwrite=overwrite,
            log=log,
            progress=progress,
            cancel_event=cancel_event,
            scene_pause_sec=scene_pause_sec,
            max_submit_retries=max_submit_retries,
            start_confirm_sec=start_confirm_sec,
            diagnostics_dir=Path(diagnostics_dir) if diagnostics_dir else None,
        )
    )


async def _wait_upload_idle(
    page,
    timeout_seconds: int,
    log: LogCallback | None,
    cancel_event: threading.Event | None = None,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    clear_since: float | None = None
    while time.monotonic() < deadline:
        _check_cancel(cancel_event)
        await page.wait_for_timeout(500)
        try:
            text = (await page.locator("body").inner_text(timeout=2000))[:40000]
        except Exception:
            text = ""
        active = bool(re.search(r"\bUploading\b|Загрузка\s*\d*(?:\.\d+)?\s*%|Uploading\s*\d+(?:\.\d+)?%", text, re.I))
        try:
            bars = page.locator("[role='progressbar']")
            for bar_index in range(min(await bars.count(), 40)):
                if await _visible(page, bars.nth(bar_index)):
                    active = True
                    break
        except Exception:
            pass
        if active:
            clear_since = None
        else:
            clear_since = clear_since or time.monotonic()
            if time.monotonic() - clear_since >= 3:
                return
    raise BrowserAutomationError(
        "CapCut всё ещё показывает загрузку спустя заданное время. Проверьте Media → Uploads перед повтором."
    )


def _capcut_batches(files: list[Path], max_bytes: int = 12 * 1024 * 1024) -> list[list[Path]]:
    batches: list[list[Path]] = []
    current: list[Path] = []
    size = 0
    for file in files:
        file_size = file.stat().st_size
        if current and size + file_size > max_bytes:
            batches.append(current)
            current, size = [], 0
        current.append(file)
        size += file_size
    if current:
        batches.append(current)
    return batches


async def _find_capcut_upload_input(page):
    inputs = page.locator("input[type='file']")
    for index in range(min(await inputs.count(), 100)):
        item = inputs.nth(index)
        try:
            if await item.is_disabled():
                continue
            accept = (await item.get_attribute("accept") or "").lower()
            multiple = await item.get_attribute("multiple") is not None
            broad = ("audio" in accept and ("image" in accept or "video" in accept)) or "*/*" in accept
            if multiple and broad:
                return item
        except Exception:
            continue
    return None


async def _open_capcut_upload_surface(page) -> bool:
    controls = page.locator("button, [role='button'], [role='tab'], label")
    viewport = page.viewport_size or {"width": 1440, "height": 900}
    choices: list[tuple[int, object]] = []
    for index in range(min(await controls.count(), 250)):
        item = controls.nth(index)
        if not await _visible(page, item):
            continue
        try:
            text = await item.evaluate(
                "el => [el.innerText,el.getAttribute('aria-label'),el.getAttribute('title')]."
                "filter(Boolean).join(' ').replace(/\\s+/g,' ').trim()"
            )
            box = await item.bounding_box()
            if not box:
                continue
            normalized = str(text).strip()
            if not re.search(r"upload|загрузить|импорт", normalized, re.I):
                continue
            score = 0
            if re.fullmatch(r"upload|загрузить|импорт", normalized, re.I):
                score += 100
            if re.search(r"upload from device|upload or drop your media here", normalized, re.I):
                score += 80
            if re.search(r"click to upload", normalized, re.I):
                score -= 40
            if box["x"] < viewport["width"] * 0.34:
                score += 35
            choices.append((score, item))
        except Exception:
            continue
    if not choices:
        return False
    choices.sort(key=lambda pair: pair[0], reverse=True)
    try:
        await choices[0][1].click(timeout=5000)
        await page.wait_for_timeout(900)
        return True
    except Exception:
        return False


async def _capcut_upload(
    files: list[Path],
    profile_dir: Path,
    *,
    log: LogCallback | None,
    timeout_seconds: int,
    cancel_event: threading.Event | None = None,
) -> list[str]:
    manager = context = None
    try:
        manager, context, page = await _new_task_page(profile_dir, CAPCUT_URL, True, log)
        await page.wait_for_timeout(2500)
        body = ""
        try:
            body = (await page.locator("body").inner_text(timeout=5000))[:30000]
        except Exception:
            pass
        if re.search(r"sign in|log in|войти", body, re.I) and "uploads" not in body.lower():
            raise BrowserAutomationError("CapCut просит войти. Войдите вручную через кнопку «Войти» и повторите импорт.")
        if not re.search(r"\bUploads\b|upload from device|upload or drop your media here|you can also upload from", body, re.I):
            raise BrowserAutomationError(
                "Не удалось уверенно распознать Media → Uploads в CapCut. Откройте редактор и вкладку Uploads вручную, "
                "затем повторите импорт."
            )

        valid_files = [Path(file).resolve() for file in files if Path(file).is_file()]
        if not valid_files:
            raise BrowserAutomationError("Нет готовых файлов для передачи в CapCut.")
        batches = _capcut_batches(valid_files)
        for batch_index, batch in enumerate(batches, 1):
            _check_cancel(cancel_event)
            chosen = await _find_capcut_upload_input(page)
            if chosen is None and await _open_capcut_upload_surface(page):
                chosen = await _find_capcut_upload_input(page)
            if chosen is None:
                raise BrowserAutomationError(
                    "CapCut не показал широкое поле Media uploader. "
                    "Это импорт в Uploads; автоматическая раскладка по таймлайну не выполняется."
                )
            await chosen.set_input_files([str(path) for path in batch], timeout=30000)
            if log:
                mb = sum(path.stat().st_size for path in batch) / 1048576
                log(f"CapCut: передан пакет {batch_index}/{len(batches)} · {len(batch)} файлов · {mb:.1f} МБ.")
            await _wait_upload_idle(page, timeout_seconds, log, cancel_event)
        if log:
            log("CapCut: индикаторы загрузки исчезли. Проверьте, что все материалы видны в Media → Uploads.")
        return [str(path) for path in valid_files]
    finally:
        if manager and context:
            await _close_task_page(manager, context)


def capcut_upload(
    files: Iterable[str | Path],
    profile_dir: str | Path | None = None,
    *,
    log: LogCallback | None = None,
    timeout_seconds: int = 900,
    cancel_event: threading.Event | None = None,
) -> list[str]:
    paths = [Path(item) for item in files]
    return asyncio.run(
        _capcut_upload(
            paths,
            Path(profile_dir or default_profile_dir()),
            log=log,
            timeout_seconds=timeout_seconds,
            cancel_event=cancel_event,
        )
    )
