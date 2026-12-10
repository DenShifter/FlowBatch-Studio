"""Unattended run: Google Flow images -> AI Studio voice -> FFmpeg render.

The runner only sequences steps. Each step is delegated to a controller (the web server state),
so the same logic can be driven from the browser, from scripts or later from a bot.

A paused run (for example, a held voice group or a Flow error) keeps its finished work on disk.
Starting it again skips what is already done: Flow queues only scenes without photos, voice queues
skip existing tracks, and the render simply runs again.
"""

from __future__ import annotations

import copy
import json
import threading
import time
from datetime import datetime
from pathlib import Path

STEPS = ("images", "voice", "render")
STEP_LABELS = {
    "images": "Фото · Google Flow",
    "voice": "Озвучка · AI Studio",
    "render": "Монтаж · FFmpeg",
}
ACTIVE_QUEUE = frozenset({"queued", "running"})
# How long the runner waits for the Chrome extension to confirm a tab switch before it carries on.
NAVIGATION_TIMEOUT_SECONDS = 45.0
SURFACE_LABELS = {"flow": "Google Flow", "aistudio": "Google AI Studio", "program": "FlowBatch Studio"}


class PipelineStopped(Exception):
    pass


class PipelinePause(Exception):
    """A step ended in a state that needs a person (or a retry) before the run can continue."""


PAUSE_STATUS_RU = {
    "stopped": "очередь остановлена",
    "error_hold": "очередь удерживает сцену с ошибкой",
    "done_with_errors": "очередь завершена с ошибками",
    "error": "очередь завершилась с ошибкой",
}

class AutoPipeline:
    """Sequential runner. `controller` must provide the methods used in `_run_step`."""

    def __init__(self, controller, state_path: Path | None = None, poll_seconds: float = 2.0,
                 navigation_timeout: float = NAVIGATION_TIMEOUT_SECONDS, notify=None) -> None:
        self.controller = controller
        self.notify = notify  # callable(text): short messages for the chat (Telegram); may be None
        self.state_path = state_path
        self.poll_seconds = poll_seconds
        self.navigation_timeout = navigation_timeout
        # Tab switch command for the Chrome extension: the extension applies it and acknowledges its seq.
        self.navigation: dict = {"target": None, "url": None, "seq": 0}
        self.acked_seq = 0
        self._away = False  # True while a Flow/AI Studio tab is in front, so the run must return to the program
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.status = "idle"  # idle | running | paused | done | error | stopped
        self.step: str | None = None
        self._last_plan: dict | None = None  # 1.15.54: the plan of the current run (which tabs and engine it uses)
        self.steps = {name: "pending" for name in STEPS}  # pending | running | done | skipped
        self.message = "Автоматический режим не запускался."
        self.options: dict = {}
        self.project_slug: str | None = None
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.hint = ""
        self._load()

    # ----- public API -------------------------------------------------------------------

    def start(self, options: dict | None = None) -> dict:
        with self.lock:
            if self.status == "running":
                raise RuntimeError("Автоматический режим уже выполняется.")
            options = copy.deepcopy(options or {})
            plan = self.controller.pipeline_plan(options)  # validates master, voice and render settings
            self.options = options
            self.project_slug = plan.get("project_slug")
            self.steps = {name: "pending" for name in STEPS}
            self.step = None
            self.hint = ""
            self.status = "running"
            self.message = "Запускаю автоматический режим."
            self.started_at = _now()
            self.finished_at = None
            self.stop_event = threading.Event()
            self._save()
            self.thread = threading.Thread(target=self._run, args=(plan,), name="flowbatch-auto", daemon=True)
            self.thread.start()
        return self.snapshot()

    def stop(self) -> dict:
        """Stop the whole conveyor: the run itself and the Flow/AI Studio queue it is waiting on."""
        with self.lock:
            idle = self.status not in {"running", "paused"}
            if not idle:
                was_running = self.status == "running"
                self.stop_event.set()
                step = self.step
        if idle:
            # 1.16.2: snapshot() takes self.lock itself, so it must not be called while the lock is held.
            return self.snapshot()
        if step:
            self.controller.pipeline_stop_step(step)
        if not was_running:
            # A paused run has no thread left to notice the stop, so close it here.
            self._finish("stopped", "Остановлено пользователем. Очереди остановлены; уже готовые файлы сохранены.")
        return self.snapshot()

    def navigation_request(self) -> dict:
        """What the extension should show now: {target, url, seq}. Polled by the extension."""
        with self.lock:
            return dict(self.navigation)

    def acknowledge_navigation(self, seq: int) -> dict:
        """The extension reports that it switched to the tab for `seq`; only the current command counts."""
        with self.lock:
            if int(seq) == self.navigation["seq"]:
                self.acked_seq = int(seq)
            return {"seq": self.acked_seq}

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "status": self.status,
                "step": self.step,
                "step_label": STEP_LABELS.get(self.step or "", ""),
                "steps": dict(self.steps),
                "message": self.message,
                "hint": self.hint,
                "project": self.project_slug,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "options": copy.deepcopy(self.options),
                "voice_engine": str((self.options.get("voice") or {}).get("engine") or "ai"),
                "navigation": {
                    "target": self.navigation["target"],
                    "seq": self.navigation["seq"],
                    "acknowledged": self.acked_seq == self.navigation["seq"],
                },
            }

    def wait(self, timeout: float | None = None) -> None:
        thread = self.thread
        if thread is not None:
            thread.join(timeout)

    # ----- runner -----------------------------------------------------------------------

    def _record(self, message: str) -> None:
        """Keep automatic-mode problems in the error journal, so the user can send them as text."""
        recorder = getattr(self.controller, "pipeline_record_error", None)
        if recorder is None or not message:
            return
        try:
            recorder("авто-режим", message)
        except Exception:
            pass

    def _say(self, text: str) -> None:
        if self.notify is None or not text:
            return
        try:
            self.notify(text)
        except Exception:  # a broken chat must never stop the render
            pass

    def _notice(self, step: str, phase: str) -> str:
        try:
            return str(self.controller.pipeline_notice(step, phase) or "")
        except Exception:
            return ""

    def _run(self, plan: dict) -> None:
        self._last_plan = plan
        try:
            self._open_surfaces(plan)
            for name in STEPS:
                self._check_stop_and_project()
                if name == "images" and not plan.get("needs_images"):
                    self._mark(name, "skipped", self._skip_text(name, plan))
                    continue
                if name == "voice" and not plan.get("needs_voice"):
                    self._mark(name, "skipped", self._skip_text(name, plan))
                    continue
                self._mark(name, "running", f"Шаг «{STEP_LABELS[name]}».")
                self._say(self._notice(name, "start"))
                self._run_step(name)
                self._mark(name, "done", f"{STEP_LABELS[name]}: готово.")
                self._say(self._notice(name, "done"))
                if name != STEPS[-1]:
                    plan = self.controller.pipeline_plan(self.options)  # the next step's needs may have changed
                    self._last_plan = plan
            self._finish("done", "Все шаги выполнены: фото, озвучка и видео готовы.")
        except PipelineStopped:
            self._finish("stopped", "Остановлено пользователем.")
        except PipelinePause as exc:
            self._record(f"Пауза: {exc}")
            self._finish("paused", str(exc))
        except Exception as exc:  # unexpected failure; the run can still be started again
            self._record(f"Ошибка: {exc}")
            self._finish("error", f"Ошибка: {exc}")

    @staticmethod
    def _skip_text(name: str, plan: dict) -> str:
        """One line for the log when a step is not needed (1.15.54: the step number and the N/N count)."""
        number = STEPS.index(name) + 1
        if name == "images":
            total = int(plan.get("images_total") or 0)
            if total:
                return f"Шаг {number} (Фото · Flow): пропущен — все {total}/{total} изображений готовы."
            return f"{STEP_LABELS[name]}: фото уже есть для всех сцен."
        if plan.get("voice_engine") == "edge":
            return f"Шаг {number} (Озвучка · Edge-TTS): пропущен — все дорожки уже готовы."
        if plan.get("voice_engine") == "local":
            return f"Шаг {number} (Озвучка · Chatterbox ПК): пропущен — все дорожки уже готовы."
        return f"Шаг {number} (Озвучка · AI Studio): пропущен — все дорожки уже готовы."

    def _open_surfaces(self, plan: dict | None = None) -> None:
        """Open only the tabs this run needs, then return to the program (1.15.54).

        Flow opens only when photos are missing. AI Studio opens only when AI Studio voice is missing:
        Chatterbox on this computer never opens it. Steps still switch tabs again when they actually run.
        """
        plan = plan or {}
        if plan.get("needs_images"):
            self._set_navigation("flow")
        if plan.get("needs_voice") and plan.get("voice_engine") not in {"local", "edge"}:
            self._set_navigation("aistudio")
        self._set_navigation("program")

    def _run_step(self, name: str) -> None:
        # Order: Flow photos -> back to the program -> voice queue -> AI Studio -> back -> render.
        # A queue starts only after the extension has confirmed the tab it needs is in front.
        if name == "images":
            self._set_navigation("flow")
            self.controller.pipeline_start_images()
            self._wait_queue(name, self.controller.pipeline_images_status, ok="done")
            self._set_navigation("program")
        elif name == "voice":
            # 1.15.54: local when either the plan or the settings say so; AI Studio never opens for Chatterbox.
            local = self._voice_is_local()
            self._set_navigation("program")
            if self.controller.pipeline_start_voice(self.options.get("voice") or {}) is False:
                return  # every track already exists: nothing to generate, the step is complete
            if not local:  # Chatterbox runs on this computer: no AI Studio tab is needed
                self._set_navigation("aistudio")
            self._wait_queue(name, self.controller.pipeline_voice_status, ok="done")
            self._set_navigation("program")
        elif name == "render":
            self._set_navigation("program")
            self.controller.pipeline_start_render(self.options.get("render") or {})
            self._wait_render()

    def _voice_is_local(self) -> bool:
        plan_local = str((self._last_plan or {}).get("voice_engine") or "") in {"local", "edge"}
        settings_local = str((self.options.get("voice") or {}).get("engine") or "ai") in {"local", "edge"}
        return plan_local or settings_local

    def _set_navigation(self, target: str, wait: bool = True) -> None:
        with self.lock:
            if self.navigation["target"] == target:
                return  # already there; the extension has nothing to switch
            url = self.controller.pipeline_surface_url(target, self.options)
            seq = max(self.navigation["seq"] + 1, int(time.time() * 1000))
            self.navigation = {"target": target, "url": url, "seq": seq}
            self._away = target != "program"
        if not wait:
            return
        deadline = time.monotonic() + self.navigation_timeout
        while True:
            self._check_stop_and_project()
            with self.lock:
                acknowledged = self.acked_seq == seq
            if acknowledged:
                return
            if time.monotonic() > deadline:
                self._record(f"Chrome не открыл «{SURFACE_LABELS[target]}» за {self.navigation_timeout:g} с")
                self._say(f"⚠️ Chrome не открыл «{SURFACE_LABELS[target]}». Проверьте, что Chrome открыт в этом профиле "
                          "и расширение FlowBatch включено. Режим ждёт; можно открыть вкладку вручную.")
                self._set_hint(
                    f"Chrome не подтвердил переход в «{SURFACE_LABELS[target]}». Проверьте, что Chrome открыт "
                    "в этом профиле и расширение FlowBatch включено. Шаг продолжается; вкладку можно открыть вручную."
                )
                return
            time.sleep(0.25)

    def _wait_queue(self, name: str, read_status, ok: str) -> None:
        while True:
            self._check_stop_and_project()
            for error_text in self._new_errors(name):
                self._say(error_text)  # already formatted with the warning sign by the controller
            status = read_status()
            if status in ACTIVE_QUEUE:
                self._set_hint(self.controller.pipeline_hint(name))
                time.sleep(self.poll_seconds)
                continue
            if status == ok:
                return
            raise PipelinePause(
                f"{STEP_LABELS[name]}: {PAUSE_STATUS_RU.get(status, 'остановлена')}. "
                "Нажмите «Запустить автоматический режим», чтобы продолжить с места остановки."
            )

    def _new_errors(self, name: str) -> list:
        try:
            return list(self.controller.pipeline_new_errors(name) or [])
        except Exception:
            return []

    def _wait_render(self) -> None:
        while True:
            self._check_stop_and_project()
            status, error = self.controller.pipeline_render_status()
            if status == "running":
                time.sleep(self.poll_seconds)
                continue
            if status == "done":
                return
            raise PipelinePause(f"Монтаж не завершён ({status}). {error or ''}".strip())

    def _check_stop_and_project(self) -> None:
        if self.stop_event.is_set():
            raise PipelineStopped()
        current = self.controller.pipeline_current_project()
        if self.project_slug and current != self.project_slug:
            raise PipelinePause("Текущий проект переключён. Вернитесь к проекту и запустите режим заново.")

    # ----- state helpers ----------------------------------------------------------------

    def _mark(self, name: str, state: str, message: str) -> None:
        with self.lock:
            self.steps[name] = state
            self.step = name if state == "running" else self.step
            self.message = message
            self._save()

    def _set_hint(self, hint: str) -> None:
        with self.lock:
            self.hint = hint or ""

    def _finish(self, status: str, message: str) -> None:
        with self.lock:
            self.status = status
            self.message = message
            self.hint = ""
            self.finished_at = _now()
            if status in {"paused", "error", "stopped"} and self.step and self.steps.get(self.step) == "running":
                self.steps[self.step] = "pending"
            self._save()
            away = self._away
        if status == "paused":
            self._say(f"⏸ Пауза. {message}\nПродолжить: кнопка «▶️ Запустить».")
        elif status == "error":
            self._say(f"⚠️ Ошибка. {message}\nПовторить: «▶️ Запустить». Подробности: «📊 Статус».")
        elif status == "stopped":
            self._say("⛔ Остановлено.")
        if away:
            self._set_navigation("program", wait=False)  # a finished or held run brings the user back to the program

    def _save(self) -> None:
        if self.state_path is None:
            return
        data = {
            "status": self.status, "step": self.step, "steps": self.steps, "message": self.message,
            "project": self.project_slug, "started_at": self.started_at, "finished_at": self.finished_at,
            "options": self.options,
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.state_path)

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.options = data.get("options") or {}
        self.project_slug = data.get("project")
        self.steps = {name: (data.get("steps") or {}).get(name, "pending") for name in STEPS}
        self.started_at = data.get("started_at")
        self.finished_at = data.get("finished_at")
        self.step = data.get("step")
        if data.get("status") == "running":
            # The server stopped while a run was active: keep the progress, wait for an explicit restart.
            self.status = "paused"
            self.message = "Сервер перезапущен во время работы. Нажмите «Запустить», чтобы продолжить: готовое пропустится."
            self.finished_at = _now()
        else:
            self.status = data.get("status") or "idle"
            self.message = data.get("message") or self.message


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
