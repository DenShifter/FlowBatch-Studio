"""1.16.2 installer: the setup wizard (logic in WizardFlow), copying into the chosen folder, UAC child process,
uninstall entry, shortcuts and uninstall. Windows parts (winreg, PowerShell, UAC, cmd, icacls) are mocked."""
from __future__ import annotations

import json
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from flowbatch import launcher

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- helpers

def _bundle(folder: Path) -> Path:
    (folder / "flowbatch").mkdir(parents=True, exist_ok=True)
    (folder / "flowbatch" / "__init__.py").write_text("", encoding="utf-8")
    (folder / "run.py").write_text("print('run')\n", encoding="utf-8")
    (folder / "webui").mkdir()
    (folder / "webui" / "index.html").write_text("<html></html>", encoding="utf-8")
    (folder / "chrome_extension").mkdir()
    (folder / "chrome_extension" / "manifest.json").write_text("{}", encoding="utf-8")
    (folder / "assets").mkdir()
    (folder / "assets" / "flowbatch.ico").write_bytes(b"ico")
    (folder / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    (folder / "requirements-local-tts.txt").write_text("cffi\n", encoding="utf-8")
    (folder / "DATA").mkdir()
    (folder / "DATA" / "secret.txt").write_text("no", encoding="utf-8")
    return folder


def _fake_winreg(monkeypatch, shell_folders=None, fail_delete=False):
    calls = {"created": [], "set": [], "deleted": []}
    shell_folders = dict(shell_folders or {})

    class Key:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    module = types.ModuleType("winreg")
    module.HKEY_CURRENT_USER = "HKCU"
    module.REG_SZ = 1
    module.REG_DWORD = 4
    module.KEY_WRITE = 0x20006
    module.KEY_READ = 0x20019

    def create_key_ex(hive, path, reserved, access):
        calls["created"].append((hive, path, access))
        return Key(path)

    def set_value_ex(key, name, reserved, kind, value):
        calls["set"].append((name, kind, value))

    def delete_key(hive, path):
        if fail_delete:
            raise OSError("no such key")
        calls["deleted"].append((hive, path))

    def open_key(hive, path):
        return Key(path)

    def query_value_ex(key, name):
        if name not in shell_folders:
            raise OSError("missing")
        return shell_folders[name], 1

    module.CreateKeyEx = create_key_ex
    module.SetValueEx = set_value_ex
    module.DeleteKey = delete_key
    module.OpenKey = open_key
    module.QueryValueEx = query_value_ex
    monkeypatch.setitem(sys.modules, "winreg", module)
    return calls


# ---------------------------------------------------------------- folders and validation

def test_default_install_dir_is_in_localappdata_without_admin(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert launcher.default_install_dir() == tmp_path / "Local" / "FlowBatchStudio"


def test_studio_data_dir_is_the_default_projects_folder():
    assert launcher.studio_data_dir() == Path.home() / "FlowBatchStudioData"


@pytest.mark.parametrize("text", ["", "   ", '""'])
def test_validate_rejects_an_empty_folder(text):
    path, error = launcher.validate_install_dir(text)
    assert path is None and "Укажите папку" in error


def test_validate_rejects_a_relative_path():
    path, error = launcher.validate_install_dir("FlowBatchStudio")
    assert path is None and "полный путь" in error


def test_validate_rejects_a_drive_root():
    path, error = launcher.validate_install_dir("/")
    assert path is None and "корень диска" in error


def test_validate_accepts_an_absolute_folder_and_strips_quotes(tmp_path):
    path, error = launcher.validate_install_dir(f'  "{tmp_path / "Studio"}"  ')
    assert error == "" and path == tmp_path / "Studio"


def test_folder_writable_walks_up_to_an_existing_parent(tmp_path):
    assert launcher.folder_writable(tmp_path) is True
    assert launcher.folder_writable(tmp_path / "not" / "yet" / "created") is True
    blocker = tmp_path / "file.txt"
    blocker.write_text("x", encoding="utf-8")
    assert launcher.folder_writable(blocker / "child") is False


def test_folder_step_status_mentions_admin_only_when_needed(tmp_path, monkeypatch):
    path, message = launcher.folder_step_status(str(tmp_path / "A"))
    assert path == tmp_path / "A" and "без прав администратора" in message
    monkeypatch.setattr(launcher, "folder_writable", lambda p: False)
    path, message = launcher.folder_step_status(str(tmp_path / "A"))
    assert "права администратора" in message and "UAC" in message
    assert launcher.folder_step_status("rel")[0] is None


# ---------------------------------------------------------------- the wizard logic (no Tk here)

def test_wizard_flow_goes_welcome_folder_install_done(tmp_path):
    flow = launcher.WizardFlow(tmp_path / "Studio")
    assert flow.page == launcher.PAGE_WELCOME
    flow.next_from_welcome()
    assert flow.page == launcher.PAGE_FOLDER
    flow.folder_text = str(tmp_path / "Chosen")
    assert flow.submit_folder() is True
    assert flow.page == launcher.PAGE_INSTALL and flow.target == tmp_path / "Chosen"
    flow.install_finished(None)
    assert flow.page == launcher.PAGE_DONE and flow.error == ""


def test_wizard_flow_keeps_the_user_on_the_folder_page_with_a_bad_path(tmp_path):
    flow = launcher.WizardFlow(tmp_path)
    flow.next_from_welcome()
    flow.folder_text = "relative/path"
    assert flow.submit_folder() is False
    assert flow.page == launcher.PAGE_FOLDER and "полный путь" in flow.error


def test_wizard_flow_returns_to_folder_page_after_a_failed_install(tmp_path):
    flow = launcher.WizardFlow(tmp_path)
    flow.next_from_welcome()
    flow.folder_text = str(tmp_path / "X")
    flow.submit_folder()
    flow.install_finished("нет места на диске")
    assert flow.page == launcher.PAGE_FOLDER and flow.error == "нет места на диске"


def test_wizard_flow_back_only_goes_from_folder_to_welcome(tmp_path):
    flow = launcher.WizardFlow(tmp_path)
    flow.next_from_welcome()
    flow.back()
    assert flow.page == launcher.PAGE_WELCOME
    flow.back()
    assert flow.page == launcher.PAGE_WELCOME


def test_wizard_flow_result_carries_the_choices(tmp_path):
    flow = launcher.WizardFlow(tmp_path)
    flow.folder_text = str(tmp_path / "Studio")
    flow.desktop = False
    flow.start_menu = True
    flow.launch = False
    flow.submit_folder()
    assert flow.result() == launcher.WizardResult(tmp_path / "Studio", False, True, False)


def test_wizard_flow_refuses_to_build_a_result_without_a_folder(tmp_path):
    with pytest.raises(launcher.InstallError):
        launcher.WizardFlow(tmp_path).result()


def test_browse_result_puts_the_program_inside_the_picked_folder(tmp_path):
    flow = launcher.WizardFlow(tmp_path)
    assert flow.browse_result(str(tmp_path / "D")) == str(tmp_path / "D" / "FlowBatchStudio")


def test_wizard_flow_hint_follows_the_typed_folder(tmp_path, monkeypatch):
    flow = launcher.WizardFlow(tmp_path)
    flow.folder_text = str(tmp_path / "ok")
    assert "без прав администратора" in flow.hint()
    monkeypatch.setattr(launcher, "folder_writable", lambda p: False)
    assert "права администратора" in flow.hint()


# ---------------------------------------------------------------- copying the program

def test_install_files_copies_code_exe_and_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "bundle_dir", lambda: _bundle(tmp_path / "meipass"))
    source = tmp_path / "Downloads" / "FlowBatchStudio.exe"
    source.parent.mkdir()
    source.write_bytes(b"exe bytes")
    target = tmp_path / "Program" / "FlowBatchStudio"
    monkeypatch.setattr(launcher, "run_hidden", lambda *a, **k: pytest.fail("no icacls without --grant-users"))
    launcher.install_files(target, source, grant_users=False)
    assert (target / "FlowBatchStudio.exe").read_bytes() == b"exe bytes"
    assert (target / "run.py").is_file() and (target / "flowbatch" / "__init__.py").is_file()
    assert not (target / "DATA").exists()
    marker = json.loads((target / launcher.INSTALL_MARKER).read_text(encoding="utf-8"))
    assert marker == {"version": launcher.APP_VERSION, "exe": "FlowBatchStudio.exe"}


def test_install_files_in_place_does_not_copy_the_exe_onto_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "bundle_dir", lambda: _bundle(tmp_path / "meipass"))
    target = tmp_path / "Here"
    target.mkdir()
    exe = target / "FlowBatchStudio.exe"
    exe.write_bytes(b"same")
    launcher.install_files(target, exe, grant_users=False)
    assert exe.read_bytes() == b"same"


def test_install_files_without_bundle_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "bundle_dir", lambda: None)
    with pytest.raises(launcher.InstallError):
        launcher.install_files(tmp_path / "x", tmp_path / "a.exe", grant_users=False)


def test_grant_users_modify_uses_the_users_sid_and_recurses(tmp_path, monkeypatch):
    seen: list = []
    monkeypatch.setattr(launcher, "run_hidden",
                        lambda argv, timeout=60: seen.append(list(argv)) or SimpleNamespace(returncode=0))
    launcher.grant_users_modify(tmp_path)
    assert seen == [["icacls", str(tmp_path), "/grant", "*S-1-5-32-545:(OI)(CI)M", "/T", "/C"]]


def test_grant_users_modify_failure_is_an_install_error(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "run_hidden", lambda argv, timeout=60: SimpleNamespace(returncode=5))
    with pytest.raises(launcher.InstallError, match="код 5"):
        launcher.grant_users_modify(tmp_path)


def test_run_install_job_returns_zero_and_one_and_logs_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "bundle_dir", lambda: _bundle(tmp_path / "meipass"))
    source = tmp_path / "a.exe"
    source.write_bytes(b"x")
    assert launcher.run_install_job(tmp_path / "ok", source, grant_users=False) == 0
    monkeypatch.setattr(launcher, "bundle_dir", lambda: None)
    assert launcher.run_install_job(tmp_path / "bad", source, grant_users=False) == 1
    log = (tmp_path / "bad" / "logs" / launcher.LAUNCHER_LOG).read_text(encoding="utf-8")
    assert "installation failed" in log


def test_install_program_in_a_writable_folder_copies_in_process(tmp_path, monkeypatch):
    calls: dict = {}
    def record_job(target, source, grant_users):
        calls["job"] = (target, source, grant_users)
        return 0

    monkeypatch.setattr(launcher, "run_install_job", record_job)
    monkeypatch.setattr(launcher, "run_elevated", lambda argv: pytest.fail("no UAC in a writable folder"))
    monkeypatch.setattr(launcher, "register_uninstall", lambda exe, folder: calls.setdefault("reg", (exe, folder)))
    monkeypatch.setattr(launcher, "create_shortcut", lambda target, working, link: calls.setdefault("lnk", []).append(link) or True)
    monkeypatch.setattr(launcher, "known_folder", lambda name: tmp_path / name)
    target = tmp_path / "Studio"
    launcher.install_program(launcher.WizardResult(target, True, True, True), tmp_path / "a.exe")
    assert calls["job"] == (target, tmp_path / "a.exe", False)
    assert calls["reg"] == (target / "FlowBatchStudio.exe", target)
    assert calls["lnk"] == [tmp_path / "Desktop" / "FlowBatch Studio.lnk", tmp_path / "Programs" / "FlowBatch Studio.lnk"]


def test_install_program_in_a_protected_folder_elevates_the_copy(tmp_path, monkeypatch):
    argv_seen: list = []
    monkeypatch.setattr(launcher, "folder_writable", lambda path: False)
    monkeypatch.setattr(launcher, "run_elevated", lambda argv: argv_seen.append(list(argv)) or 0)
    monkeypatch.setattr(launcher, "register_uninstall", lambda exe, folder: None)
    monkeypatch.setattr(launcher, "create_shortcut", lambda *a: True)
    monkeypatch.setattr(launcher, "known_folder", lambda name: tmp_path / name)
    target = tmp_path / "Program Files" / "FlowBatchStudio"
    source = tmp_path / "Downloads" / "FlowBatchStudio.exe"
    launcher.install_program(launcher.WizardResult(target, False, False, False), source)
    assert argv_seen == [[str(source), "--install-job", "--target", str(target), "--source", str(source), "--grant-users"]]


def test_install_program_reports_a_failed_elevated_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "folder_writable", lambda path: False)
    monkeypatch.setattr(launcher, "run_elevated", lambda argv: 1)
    target = tmp_path / "Program Files" / "FlowBatchStudio"
    with pytest.raises(launcher.InstallError, match="не удалось установить"):
        launcher.install_program(launcher.WizardResult(target, True, True, True), tmp_path / "a.exe")


def test_install_program_survives_a_failed_shortcut_and_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "run_install_job", lambda *a, **k: 0)
    monkeypatch.setattr(launcher, "folder_writable", lambda path: True)
    def denied(exe, folder):
        raise OSError("denied")

    monkeypatch.setattr(launcher, "register_uninstall", denied)
    monkeypatch.setattr(launcher, "create_shortcut", lambda *a: False)
    monkeypatch.setattr(launcher, "known_folder", lambda name: tmp_path / name)
    launcher.install_program(launcher.WizardResult(tmp_path / "S", True, True, True), tmp_path / "a.exe")


def test_run_elevated_is_windows_only():
    if sys.platform == "win32":
        pytest.skip("only checked on non-Windows hosts")
    with pytest.raises(launcher.InstallError, match="только в Windows"):
        launcher.run_elevated(["x.exe", "--install-job"])


# ---------------------------------------------------------------- registry and shortcuts

def test_register_uninstall_writes_the_add_remove_programs_entry(tmp_path, monkeypatch):
    calls = _fake_winreg(monkeypatch)
    exe = tmp_path / "FlowBatchStudio.exe"
    launcher.register_uninstall(exe, tmp_path)
    assert calls["created"] == [("HKCU", launcher.UNINSTALL_KEY, 0x20006)]
    values = {name: value for name, _kind, value in calls["set"]}
    assert values["DisplayName"] == "FlowBatch Studio"
    assert values["DisplayVersion"] == launcher.APP_VERSION
    assert values["UninstallString"] == f'"{exe}" --uninstall'
    assert values["InstallLocation"] == str(tmp_path)
    assert values["NoModify"] == 1 and values["NoRepair"] == 1


def test_unregister_uninstall_removes_the_key_and_ignores_absence(tmp_path, monkeypatch):
    calls = _fake_winreg(monkeypatch)
    launcher.unregister_uninstall()
    assert calls["deleted"] == [("HKCU", launcher.UNINSTALL_KEY)]
    _fake_winreg(monkeypatch, fail_delete=True)
    launcher.unregister_uninstall()  # no exception


def test_known_folder_reads_shell_folders_and_falls_back(tmp_path, monkeypatch):
    _fake_winreg(monkeypatch, shell_folders={"Desktop": str(tmp_path / "Рабочий стол")})
    assert launcher.known_folder("Desktop") == tmp_path / "Рабочий стол"
    _fake_winreg(monkeypatch, shell_folders={})
    assert launcher.known_folder("Desktop") == Path.home() / "Desktop"
    monkeypatch.setitem(sys.modules, "winreg", None)  # import fails outside Windows
    assert launcher.known_folder("Programs").name == "Programs"


def test_remove_shortcuts_deletes_both_links(tmp_path, monkeypatch):
    desktop = tmp_path / "Desktop"
    programs = tmp_path / "Programs"
    desktop.mkdir()
    programs.mkdir()
    for folder in (desktop, programs):
        (folder / launcher.SHORTCUT_NAME).write_bytes(b"lnk")
    monkeypatch.setattr(launcher, "known_folder", lambda name: desktop if name == "Desktop" else programs)
    launcher.remove_shortcuts()
    assert not (desktop / launcher.SHORTCUT_NAME).exists()
    assert not (programs / launcher.SHORTCUT_NAME).exists()
    launcher.remove_shortcuts()  # missing links are fine


def test_shortcut_script_writes_the_link_with_icon_and_working_folder(tmp_path):
    target = Path(r"C:\Users\O'Neil\AppData\Local\FlowBatchStudio\FlowBatchStudio.exe")
    link = Path(r"C:\Users\O'Neil\Desktop\FlowBatch Studio.lnk")
    script = launcher.shortcut_script(target, target.parent, link)
    assert "WScript.Shell" in script and "CreateShortcut('C:\\Users\\O''Neil\\Desktop\\FlowBatch Studio.lnk')" in script
    assert "TargetPath = 'C:\\Users\\O''Neil\\AppData" in script
    assert "IconLocation" in script and "WorkingDirectory" in script
    assert script.rstrip().endswith("$link.Save()")


def test_create_shortcut_is_skipped_outside_windows(tmp_path):
    assert launcher.create_shortcut(tmp_path / "a.exe", tmp_path, tmp_path / "x.lnk") is False


# ---------------------------------------------------------------- uninstall

def test_remove_install_dir_refuses_folders_without_our_marker(tmp_path, monkeypatch):
    popen_calls: list = []
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *a, **k: popen_calls.append(a))
    assert launcher.remove_install_dir(tmp_path) is False
    assert popen_calls == []


def test_remove_install_dir_schedules_a_cmd_that_deletes_the_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    program = tmp_path / "Program Files" / "FlowBatchStudio"
    program.mkdir(parents=True)
    (program / launcher.INSTALL_MARKER).write_text("{}", encoding="utf-8")
    started: list = []

    class FakePopen:
        def __init__(self, argv, **kwargs):
            started.append((list(argv), kwargs))

    monkeypatch.setattr(launcher.subprocess, "Popen", FakePopen)
    assert launcher.remove_install_dir(program) is True
    argv, kwargs = started[0]
    assert argv[0] == "cmd.exe" and argv[1] == "/c" and argv[2].endswith(".cmd")
    script = Path(argv[2]).read_text(encoding="utf-8")
    assert "ping -n 4 127.0.0.1" in script
    assert f'rd /s /q "{program}"' in script
    assert kwargs["creationflags"] == launcher.CREATE_NO_WINDOW


def _uninstall_setup(monkeypatch, tmp_path, answers, has_marker=True, writable=True):
    install_dir = tmp_path / "Studio"
    install_dir.mkdir()
    if has_marker:
        (install_dir / launcher.INSTALL_MARKER).write_text("{}", encoding="utf-8")
    exe = install_dir / "FlowBatchStudio.exe"
    exe.write_bytes(b"exe")
    log: dict = {"messages": [], "calls": []}
    remaining = list(answers)

    def fake_message(title, text, yes_no=False):
        log["messages"].append(text)
        return remaining.pop(0) if yes_no else True

    monkeypatch.setattr(launcher, "show_message", fake_message)
    monkeypatch.setattr(launcher, "stop_running_studio", lambda *a, **k: log["calls"].append("stop"))
    monkeypatch.setattr(launcher, "remove_shortcuts", lambda: log["calls"].append("shortcuts"))
    monkeypatch.setattr(launcher, "unregister_uninstall", lambda: log["calls"].append("registry"))
    monkeypatch.setattr(launcher, "folder_writable", lambda path: writable)
    monkeypatch.setattr(launcher, "remove_install_dir", lambda folder: log["calls"].append(("remove", folder)) or True)
    monkeypatch.setattr(launcher, "run_elevated", lambda argv: log["calls"].append(("elevated", list(argv))) or 0)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / "FlowBatchStudioData").mkdir(parents=True)
    return exe, install_dir, log


def test_uninstall_keeps_projects_when_the_user_says_no(tmp_path, monkeypatch):
    exe, install_dir, log = _uninstall_setup(monkeypatch, tmp_path, answers=[True, False])
    assert launcher.run_uninstall(exe) == 0
    assert log["calls"] == ["stop", "shortcuts", "registry", ("remove", install_dir)]
    assert (tmp_path / "home" / "FlowBatchStudioData").exists()


def test_uninstall_deletes_projects_when_the_user_says_yes(tmp_path, monkeypatch):
    exe, _install_dir, _log = _uninstall_setup(monkeypatch, tmp_path, answers=[True, True])
    assert launcher.run_uninstall(exe) == 0
    assert not (tmp_path / "home" / "FlowBatchStudioData").exists()


def test_uninstall_does_nothing_when_the_first_question_is_declined(tmp_path, monkeypatch):
    exe, _install_dir, log = _uninstall_setup(monkeypatch, tmp_path, answers=[False])
    assert launcher.run_uninstall(exe) == 0
    assert log["calls"] == []


def test_uninstall_refuses_a_folder_that_is_not_ours(tmp_path, monkeypatch):
    exe, install_dir, log = _uninstall_setup(monkeypatch, tmp_path, answers=[True, False], has_marker=False)
    assert launcher.run_uninstall(exe) == 1
    assert ("remove", install_dir) not in log["calls"]
    assert any("не похожа" in text for text in log["messages"])


def test_uninstall_from_a_protected_folder_asks_for_the_elevated_helper(tmp_path, monkeypatch):
    exe, install_dir, log = _uninstall_setup(monkeypatch, tmp_path, answers=[True, False], writable=False)
    assert launcher.run_uninstall(exe) == 0
    assert ("elevated", [str(exe), "--remove-dir-job", "--target", str(install_dir)]) in log["calls"]


def test_stop_running_studio_asks_for_a_confirmed_shutdown(monkeypatch):
    ports = iter([8765, None])
    monkeypatch.setattr(launcher, "find_running_studio", lambda *a, **k: next(ports))
    sent: list = []
    monkeypatch.setattr(launcher, "post_shutdown", lambda port, *, confirm, timeout=1.5: sent.append((port, confirm)))
    launcher.stop_running_studio(wait_sec=2)
    assert sent == [(8765, True)]


# ---------------------------------------------------------------- the entry point routing

def test_main_install_job_passes_the_arguments_to_the_copy(tmp_path, monkeypatch):
    seen: list = []
    monkeypatch.setattr(launcher, "run_install_job", lambda target, source, grant: seen.append((target, source, grant)) or 0)
    code = launcher.main(["--install-job", "--target", str(tmp_path / "T"), "--source", str(tmp_path / "a.exe"), "--grant-users"])
    assert code == 0
    assert seen == [(tmp_path / "T", tmp_path / "a.exe", True)]


def test_main_install_job_without_arguments_fails(monkeypatch):
    monkeypatch.setattr(launcher, "run_install_job", lambda *a: pytest.fail("needs --target and --source"))
    assert launcher.main(["--install-job"]) == 1


def test_main_remove_dir_job_calls_the_helper(tmp_path, monkeypatch):
    seen: list = []
    monkeypatch.setattr(launcher, "remove_install_dir", lambda folder: seen.append(folder) or True)
    assert launcher.main(["--remove-dir-job", "--target", str(tmp_path)]) == 0
    assert seen == [tmp_path]


def test_main_uninstall_outside_the_installed_program_says_so(monkeypatch):
    messages: list = []
    monkeypatch.setattr(launcher, "show_message", lambda title, text, yes_no=False: messages.append(text))
    monkeypatch.setattr(launcher, "is_frozen", lambda: False)
    assert launcher.main(["--uninstall"]) == 1
    assert messages and "установленной" in messages[0]


def test_main_without_program_next_to_exe_runs_the_wizard(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "is_frozen", lambda: True)
    monkeypatch.setattr(launcher, "bundle_dir", lambda: _bundle(tmp_path / "meipass"))
    monkeypatch.setattr(launcher, "find_running_studio", lambda *a, **k: None)
    seen: list = []
    monkeypatch.setattr(launcher, "run_setup_wizard", lambda exe: seen.append(exe) or 42)
    assert launcher.main([]) == 42
    assert seen and seen[0] == Path(sys.executable).resolve()


def test_setup_wizard_cancelled_does_not_install_or_start(monkeypatch):
    class Cancelled:
        def __init__(self, flow, installer):
            pass

        def run(self):
            return None

    monkeypatch.setattr(launcher, "InstallWizard", Cancelled)
    monkeypatch.setattr(launcher, "install_program", lambda *a: pytest.fail("cancelled: nothing to install"))
    monkeypatch.setattr(launcher, "start_detached", lambda *a, **k: pytest.fail("cancelled: nothing to start"))
    assert launcher.run_setup_wizard(Path("/x/FlowBatchStudio.exe")) == 1


def test_setup_wizard_starts_the_installed_copy_when_asked(tmp_path, monkeypatch):
    class Finished:
        def __init__(self, flow, installer):
            self.installer = installer

        def run(self):
            return launcher.WizardResult(tmp_path / "Studio", True, True, True)

    started: list = []
    monkeypatch.setattr(launcher, "InstallWizard", Finished)
    monkeypatch.setattr(launcher, "install_program", lambda result, exe, confirm_stop=None: None)
    monkeypatch.setattr(launcher, "start_detached", lambda exe, cwd, args=(): started.append((exe, cwd, list(args))))
    assert launcher.run_setup_wizard(tmp_path / "FlowBatchStudio.exe") == 0
    assert started == [(tmp_path / "Studio" / "FlowBatchStudio.exe", tmp_path / "Studio", ["--first-run"])]


def test_setup_wizard_without_a_display_installs_with_defaults(tmp_path, monkeypatch):
    class NoDisplay:
        def __init__(self, flow, installer):
            raise RuntimeError("no display")

    installed: list = []
    started: list = []
    monkeypatch.setattr(launcher, "InstallWizard", NoDisplay)
    monkeypatch.setattr(launcher, "default_install_dir", lambda: tmp_path / "Default")
    monkeypatch.setattr(launcher, "install_program", lambda result, exe, confirm_stop=None: installed.append(result))
    monkeypatch.setattr(launcher, "start_detached", lambda exe, cwd, args=(): started.append(exe))
    assert launcher.run_setup_wizard(tmp_path / "FlowBatchStudio.exe") == 0
    assert installed == [launcher.WizardResult(tmp_path / "Default", True, True, True)]
    assert started == [tmp_path / "Default" / "FlowBatchStudio.exe"]


# ---------------------------------------------------------------- build script and version

def test_build_script_does_not_request_admin_for_the_whole_exe():
    text = (ROOT / "build_exe.bat").read_text(encoding="ascii")
    assert "--uac-admin" not in text and "--uac-uiaccess" not in text  # UAC is asked only for the folder copy


def test_uninstall_entry_uses_the_flag_main_understands():
    assert launcher.UNINSTALL_KEY.endswith("\\FlowBatchStudio")
    parser_source = (ROOT / "flowbatch" / "launcher.py").read_text(encoding="utf-8")
    assert '"--uninstall"' in parser_source and "--install-job" in parser_source
