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


async def _click_submit(page, field, purpose: str) -> str:
    field_box = await field.bounding_box()
    if not field_box:
        raise BrowserAutomationError("Не удалось определить поле ввода на странице.")
    field_right = field_box["x"] + field_box["width"]
    field_bottom = field_box["y"] + field_box["height"]
    locator = page.locator("button, [role='button'], input[type='submit'], [tabindex='0']")
    count = min(await locator.count(), 300)
    candidates: list[tuple[float, object, str]] = []
    blocked = re.compile(r"close|cancel|stop|add|plus|settings|menu|library|collection|закрыть|отмена|остановить|добавить|настройки|библиотек", re.I)
    action = re.compile(r"generate|send|submit|create|run|создать|сгенерировать|отправить|запустить|arrow_forward|send prompt", re.I)
    if purpose == "voice":
        action = re.compile(r"generate speech|generate audio|generate|run|создать|сгенерировать|генерировать", re.I)
    for index in range(count):
        item = locator.nth(index)
        if not await _visible(page, item):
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
            try:
                await button.click(timeout=8000)
                return label or "кнопка генерации"
            except Exception as exc:
                if score >= 100:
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


async def _generate_flow_images(
    scenes: list[SceneSpec],
    output_dir: Path,
    profile_dir: Path,
    *,
    overwrite: bool,
    log: LogCallback | None,
    progress: Callable[[int, int, str], None] | None,
    cancel_event: threading.Event | None = None,
) -> list[Path]:
    manager = context = None
    created: list[Path] = []
    try:
        manager, context, page = await _new_task_page(profile_dir, FLOW_URL, True, log)
        if log:
            log("Google Flow открыт. Если сессия истекла, войдите вручную и повторите действие.")
        output_dir.mkdir(parents=True, exist_ok=True)
        total = len(scenes)
        for index, scene in enumerate(scenes, 1):
            _check_cancel(cancel_event)
            existing = sorted(output_dir.glob(f"{scene.number:03d}.*"))
            if existing and not overwrite:
                if log:
                    log(f"Сцена {scene.number:03d}: фото уже есть, пропускаю.")
                created.append(existing[0])
                if progress:
                    progress(index, total, f"Пропуск сцены {scene.number:03d}")
                continue
            if overwrite:
                for old_file in existing:
                    try:
                        old_file.unlink()
                    except OSError:
                        pass
            prompt = scene.prompt.strip()
            if not prompt:
                raise BrowserAutomationError(f"У сцены {scene.number:03d} пустой текст промпта.")
            before = await _image_snapshots(page)
            before_ids = {(item["src"], item["w"], item["h"]) for item in before}
            field = await _find_text_input(page, "flow")
            if not field:
                body = (await page.locator("body").inner_text(timeout=5000))[:12000]
                blocker = _page_text_has_blocker(body)
                if blocker:
                    raise BrowserAutomationError(blocker)
                raise BrowserAutomationError(
                    "Не найдено поле промпта Google Flow. Откройте страницу генерации и убедитесь, "
                    "что пользователь вошёл в аккаунт. Если UI Flow изменился, проверьте его вручную."
                )
            try:
                await field.fill(prompt, timeout=12000)
            except Exception as exc:
                raise BrowserAutomationError(f"Не удалось вставить промпт сцены {scene.number:03d}: {exc}") from exc
            await page.wait_for_timeout(700)
            button_label = await _click_submit(page, field, "flow")
            if log:
                log(f"Flow: сцена {scene.number:03d} отправлена ({button_label}). Жду новое изображение…")

            deadline = time.monotonic() + 240
            candidate: dict | None = None
            last_signature = None
            stable = 0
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
                    raise BrowserAutomationError(blocker)
            if not candidate:
                raise BrowserAutomationError(
                    f"Flow не показал новое изображение за 4 минуты для сцены {scene.number:03d}. "
                    "Проверьте результат/ошибку на открытой странице и повторите с этой сцены."
                )

            data, mime = await _download_page_asset(page, context, candidate["src"])
            if not data:
                raise BrowserAutomationError(f"Пустое изображение для сцены {scene.number:03d}.")
            ext = _extension_for_mime(mime, "image", data)
            target = output_dir / f"{scene.number:03d}{ext}"
            target.write_bytes(data)
            created.append(target)
            if log:
                log(f"Flow: сохранено {target.name} ({len(data) / 1048576:.1f} МБ).")
            if progress:
                progress(index, total, f"Фото {scene.number:03d} сохранено")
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
