"""1.16.2: startup step trace and the COM/UAC sequence of the elevated copy, checked with a stand-in windll.

No Windows here: the stand-in records calls in order, so the test shows that CoInitializeEx runs before
ShellExecuteExW and that CoUninitialize runs after the process handle is closed."""
from __future__ import annotations

import ctypes
import tempfile
from types import SimpleNamespace

import pytest

from flowbatch import launcher


def test_trace_writes_one_line_per_step_into_the_temp_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    launcher.trace("probe done, running studio port=None")
    launcher.trace("plan mode=wizard root=None exe=None")
    lines = (tmp_path / launcher.TRACE_NAME).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert "probe done" in lines[0] and "plan mode=wizard" in lines[1]
    assert all("pid=" in line for line in lines)


def test_trace_never_raises_when_the_temp_folder_is_unwritable(monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: "/nonexistent/definitely/not/here")
    launcher.trace("must not crash the launcher")  # no exception


class _Func:
    """A fake Win32 function: records its name when called, accepts argtypes/restype like ctypes does."""

    def __init__(self, calls: list, label: str, impl=None):
        self._calls = calls
        self._label = label
        self._impl = impl
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        self._calls.append(self._label)
        if self._impl is not None:
            return self._impl(*args)
        return 1


class _Lib:
    def __init__(self, calls: list, name: str, **impls):
        self._calls = calls
        self._name = name
        self._impls = impls
        self._funcs: dict = {}

    def __getattr__(self, item):
        if item.startswith("_"):
            raise AttributeError(item)
        if item not in self._funcs:
            self._funcs[item] = _Func(self._calls, f"{self._name}.{item}", self._impls.get(item))
        return self._funcs[item]


class _Recorder:
    """Stands in for ctypes.windll: every call is written to `calls` in order."""

    def __init__(self, calls: list, com_result: int = 0, shell_ok: bool = True):
        self.calls = calls

        def shell_execute(info_ref):
            calls.append("ShellExecuteExW")
            info_ref._obj.hProcess = 77
            return 1 if shell_ok else 0

        def exit_code(handle, out_ref):
            out_ref._obj.value = 0
            return 1

        def co_init(reserved, flags):
            calls.append("CoInitializeEx")
            return com_result

        self.shell32 = _Lib(calls, "shell32", ShellExecuteExW=shell_execute)
        self.kernel32 = _Lib(calls, "kernel32", GetExitCodeProcess=exit_code)
        self.ole32 = _Lib(calls, "ole32", CoInitializeEx=co_init,
                          CoUninitialize=lambda: calls.append("CoUninitialize") or 0)


@pytest.fixture
def windows_like(monkeypatch):
    monkeypatch.setattr(launcher, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "GetLastError", lambda: 1223, raising=False)


def _install(monkeypatch, recorder):
    monkeypatch.setattr(ctypes, "windll", recorder, raising=False)


def test_uac_runs_after_com_is_initialised_and_com_is_released_last(monkeypatch, windows_like):
    calls: list = []
    _install(monkeypatch, _Recorder(calls, com_result=0))
    assert launcher.run_elevated(["C:\\Downloads\\FlowBatchStudio.exe", "--install-job"]) == 0
    assert calls.index("CoInitializeEx") < calls.index("ShellExecuteExW")
    assert calls.index("ShellExecuteExW") < calls.index("kernel32.WaitForSingleObject")
    assert calls.index("kernel32.CloseHandle") < calls.index("CoUninitialize")
    assert calls[-1] == "CoUninitialize"


def test_com_already_set_up_by_this_thread_is_still_released(monkeypatch, windows_like):
    calls: list = []
    _install(monkeypatch, _Recorder(calls, com_result=1))  # S_FALSE: already initialised here
    launcher.run_elevated(["x.exe"])
    assert calls[-1] == "CoUninitialize"


def test_com_in_another_mode_is_not_released_by_us(monkeypatch, windows_like):
    calls: list = []
    rpc_e_changed_mode = -2147417850  # 0x80010106: this thread already has COM in another mode
    _install(monkeypatch, _Recorder(calls, com_result=rpc_e_changed_mode))
    launcher.run_elevated(["x.exe"])
    assert "CoUninitialize" not in calls


def test_cancelled_uac_becomes_a_clear_install_error(monkeypatch, windows_like):
    calls: list = []
    _install(monkeypatch, _Recorder(calls, shell_ok=False))
    with pytest.raises(launcher.InstallError, match="отменена"):
        launcher.run_elevated(["x.exe"])
    assert calls[-1] == "CoUninitialize"  # released even on failure


def test_other_uac_failure_reports_the_error_code(monkeypatch, windows_like):
    calls: list = []
    _install(monkeypatch, _Recorder(calls, shell_ok=False))
    monkeypatch.setattr(ctypes, "GetLastError", lambda: 5, raising=False)
    with pytest.raises(launcher.InstallError, match="код 5"):
        launcher.run_elevated(["x.exe"])


def test_install_page_tells_the_user_about_the_uac_prompt():
    import inspect
    source = inspect.getsource(launcher.InstallWizard._page_install)
    assert "UAC" in source and "панель задач" in source
