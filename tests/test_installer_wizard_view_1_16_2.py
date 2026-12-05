"""Runs the Tk view of the setup wizard (InstallWizard) against a stand-in tkinter module.

There is no display in the test environment, so the stand-in only records widgets and calls; what it checks is
that the view calls the flow correctly, moves through the pages and reports errors. Real drawing is not tested."""
from __future__ import annotations

import sys
import time
import types

import pytest

from flowbatch import launcher


class _Var:
    def __init__(self, master=None, value=""):
        self._value = value
        self._traces: list = []

    def get(self):
        return self._value

    def set(self, value):
        self._value = value
        for callback in self._traces:
            callback()

    def trace_add(self, mode, callback):
        self._traces.append(lambda: callback("write"))


class _Widget:
    def __init__(self, master=None, **kwargs):
        self.master = master
        self.kwargs = dict(kwargs)
        self.packed = False

    def pack(self, **kwargs):
        self.packed = True

    def pack_forget(self):
        self.packed = False

    def configure(self, **kwargs):
        self.kwargs.update(kwargs)

    config = configure


class _Frame(_Widget):
    pass


class _Label(_Widget):
    pass


class _Button(_Widget):
    pass


class _Entry(_Widget):
    pass


class _Checkbutton(_Widget):
    pass


class _Tk:
    instances: list = []

    def __init__(self):
        self.title_text = ""
        self.destroyed = False
        self.callbacks: list = []
        self.protocols: dict = {}
        _Tk.instances.append(self)

    def title(self, text):
        self.title_text = text

    def configure(self, **kwargs):
        pass

    def resizable(self, *args):
        pass

    def protocol(self, name, callback):
        self.protocols[name] = callback

    def after(self, ms, callback):
        self.callbacks.append(callback)

    def mainloop(self):
        pass

    def destroy(self):
        self.destroyed = True


@pytest.fixture
def fake_tk(monkeypatch):
    _Tk.instances = []
    tk = types.ModuleType("tkinter")
    tk.Tk = _Tk
    tk.StringVar = _Var
    tk.BooleanVar = _Var
    tk.Frame = _Frame
    tk.Label = _Label
    tk.Button = _Button
    tk.Entry = _Entry
    tk.Checkbutton = _Checkbutton
    filedialog = types.ModuleType("tkinter.filedialog")
    filedialog.askdirectory = lambda **kwargs: None
    tk.filedialog = filedialog
    monkeypatch.setitem(sys.modules, "tkinter", tk)
    monkeypatch.setitem(sys.modules, "tkinter.filedialog", filedialog)
    return tk


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _make_wizard(tmp_path, installer):
    flow = launcher.WizardFlow(tmp_path / "Default")
    wizard = launcher.InstallWizard(flow, installer)
    return flow, wizard


def _pump(wizard):
    """Runs the callbacks Tk would run later: the poll that checks the worker thread."""
    for callback in list(wizard.root.callbacks):
        wizard.root.callbacks.remove(callback)
        callback()


def test_wizard_window_has_the_product_title(tmp_path, fake_tk):
    _flow, wizard = _make_wizard(tmp_path, lambda result: None)
    assert f"FlowBatch Studio {launcher.APP_VERSION}" in wizard.root.title_text
    assert wizard.flow.page == launcher.PAGE_WELCOME
    assert wizard._pages[launcher.PAGE_WELCOME].packed is True
    assert wizard.back_btn.kwargs["state"] == "disabled"
    assert wizard.next_btn.kwargs["text"] == "Далее"


def test_wizard_happy_path_installs_and_reports_the_folder(tmp_path, fake_tk):
    installed: list = []
    _flow, wizard = _make_wizard(tmp_path, lambda result: installed.append(result))
    wizard._next()                       # welcome -> folder
    assert wizard.flow.page == launcher.PAGE_FOLDER
    assert wizard.next_btn.kwargs["text"] == "Установить"
    wizard.dir_var.set(str(tmp_path / "Chosen"))
    assert "без прав администратора" in wizard.hint_var.get() or "права администратора" in wizard.hint_var.get()
    wizard.desktop_var.set(False)
    wizard._next()                       # folder -> install (worker thread starts)
    assert _wait_for(lambda: wizard.root.callbacks)
    _pump(wizard)                        # poll: nothing yet or finished
    assert _wait_for(lambda: (_pump(wizard) or wizard.flow.page == launcher.PAGE_DONE))
    assert installed == [launcher.WizardResult(tmp_path / "Chosen", False, True, True)]
    assert "Chosen" in wizard.done_var.get()
    assert wizard.next_btn.kwargs["text"] == "Готово"


def test_wizard_done_button_returns_the_launch_choice(tmp_path, fake_tk):
    _flow, wizard = _make_wizard(tmp_path, lambda result: None)
    wizard.flow.page = launcher.PAGE_DONE
    wizard.flow.target = tmp_path / "Studio"
    wizard._show()
    wizard.launch_var.set(False)
    wizard._next()
    assert wizard.root.destroyed is True
    assert wizard.outcome == launcher.WizardResult(tmp_path / "Studio", True, True, False)


def test_wizard_shows_the_error_and_returns_to_the_folder_page(tmp_path, fake_tk):
    def failing(result):
        raise launcher.InstallError("не удалось установить: нет места")

    _flow, wizard = _make_wizard(tmp_path, failing)
    wizard._next()
    wizard.dir_var.set(str(tmp_path / "Full"))
    wizard._next()
    assert _wait_for(lambda: (_pump(wizard) or wizard.flow.page == launcher.PAGE_FOLDER))
    assert "нет места" in wizard.error_var.get()
    assert wizard._busy is False


def test_wizard_reports_unexpected_errors_too(tmp_path, fake_tk):
    def broken(result):
        raise KeyError("boom")

    _flow, wizard = _make_wizard(tmp_path, broken)
    wizard._next()
    wizard.dir_var.set(str(tmp_path / "X"))
    wizard._next()
    assert _wait_for(lambda: (_pump(wizard) or wizard.flow.page == launcher.PAGE_FOLDER))
    assert "непредвиденная ошибка" in wizard.error_var.get()


def test_wizard_refuses_a_relative_folder_without_starting_an_install(tmp_path, fake_tk):
    started: list = []
    _flow, wizard = _make_wizard(tmp_path, lambda result: started.append(result))
    wizard._next()
    wizard.dir_var.set("relative/folder")
    wizard._next()
    assert started == []
    assert wizard.flow.page == launcher.PAGE_FOLDER
    assert "полный путь" in wizard.error_var.get()


def test_wizard_cancel_before_install_closes_without_result(tmp_path, fake_tk):
    _flow, wizard = _make_wizard(tmp_path, lambda result: None)
    wizard._cancel()
    assert wizard.root.destroyed is True and wizard.outcome is None


def test_wizard_cannot_be_cancelled_while_copying(tmp_path, fake_tk):
    import threading

    gate = threading.Event()

    def slow(result):
        gate.wait(5)

    _flow, wizard = _make_wizard(tmp_path, slow)
    wizard._next()
    wizard.dir_var.set(str(tmp_path / "Slow"))
    wizard._next()
    wizard._cancel()
    assert wizard.root.destroyed is False
    assert wizard.cancel_btn.kwargs["state"] == "disabled"
    gate.set()
    assert _wait_for(lambda: (_pump(wizard) or wizard.flow.page == launcher.PAGE_DONE))


def test_wizard_back_from_folder_goes_to_welcome(tmp_path, fake_tk):
    _flow, wizard = _make_wizard(tmp_path, lambda result: None)
    wizard._next()
    assert wizard.back_btn.kwargs["state"] == "normal"
    wizard._back()
    assert wizard.flow.page == launcher.PAGE_WELCOME
    assert wizard._pages[launcher.PAGE_WELCOME].packed is True
    assert wizard._pages[launcher.PAGE_FOLDER].packed is False


def test_wizard_browse_fills_in_a_program_folder(tmp_path, fake_tk, monkeypatch):
    _flow, wizard = _make_wizard(tmp_path, lambda result: None)
    monkeypatch.setattr(fake_tk.filedialog, "askdirectory", lambda **kwargs: str(tmp_path / "Picked"))
    wizard._browse()
    assert wizard.dir_var.get() == str(tmp_path / "Picked" / "FlowBatchStudio")


def test_wizard_browse_cancelled_keeps_the_folder(tmp_path, fake_tk, monkeypatch):
    _flow, wizard = _make_wizard(tmp_path, lambda result: None)
    before = wizard.dir_var.get()
    monkeypatch.setattr(fake_tk.filedialog, "askdirectory", lambda **kwargs: "")
    wizard._browse()
    assert wizard.dir_var.get() == before


def test_run_setup_wizard_drives_the_window_and_starts_the_copy(tmp_path, fake_tk, monkeypatch):
    """The real run_setup_wizard with the stand-in window: the scripted user presses Next, Install, Done."""
    installed: list = []
    started: list = []
    monkeypatch.setattr(launcher, "install_program", lambda result, exe, confirm_stop=None: installed.append(result))
    monkeypatch.setattr(launcher, "start_detached", lambda exe, cwd, args=(): started.append((exe, cwd, list(args))))
    monkeypatch.setattr(launcher, "default_install_dir", lambda: tmp_path / "Default")

    original_mainloop = _Tk.mainloop

    def scripted_mainloop(self):
        wizard = next(w for w in scripted if w.root is self)
        wizard._next()                    # welcome -> folder
        wizard._next()                    # folder -> install
        assert _wait_for(lambda: (_pump(wizard) or wizard.flow.page == launcher.PAGE_DONE))
        wizard._next()                    # done -> outcome, window closes

    scripted: list = []
    real_init = launcher.InstallWizard.__init__

    def capturing_init(self, flow, installer):
        real_init(self, flow, installer)
        scripted.append(self)

    monkeypatch.setattr(launcher.InstallWizard, "__init__", capturing_init)
    monkeypatch.setattr(_Tk, "mainloop", scripted_mainloop)
    try:
        assert launcher.run_setup_wizard(tmp_path / "FlowBatchStudio.exe") == 0
    finally:
        monkeypatch.setattr(_Tk, "mainloop", original_mainloop)
    assert installed == [launcher.WizardResult(tmp_path / "Default", True, True, True)]
    assert started == [(tmp_path / "Default" / "FlowBatchStudio.exe", tmp_path / "Default", ["--first-run"])]
