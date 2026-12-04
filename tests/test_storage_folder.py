from pathlib import Path

import pytest

import flowbatch.web_server as web_server
from flowbatch.web_server import WebState

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_everything_goes_into_one_storage_folder(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.create_project("Один")
    folder = tmp_path / "bigdisk"
    state.set_data_dir(str(folder))

    assert state.projects_root == folder.resolve() / "projects"
    status = state.data_dir_status()
    assert status["folder"] == str(folder.resolve())
    # intermediate render files stay inside the project folder: no second storage location
    assert state.render_work_dirs() == (None, None)
    assert "temp_dir" not in state.state_snapshot()


def test_storage_folder_is_restored_after_restart(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.create_project("Сохранённый")
    folder = tmp_path / "data-here"
    state.set_data_dir(str(folder))

    restarted = WebState(tmp_path / "workspace")
    assert restarted.data_dir_status()["folder"] == str(folder.resolve())
    assert any(item["name"] == "Сохранённый" for item in restarted.project_list())


def test_picked_folder_is_saved_and_projects_move(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    state.create_project("Из диалога")
    chosen = tmp_path / "picked"
    monkeypatch.setattr(web_server, "choose_folder_dialog", lambda initial="": str(chosen))

    result = state.pick_storage_dir()

    assert result["cancelled"] is False
    assert state.projects_root == chosen.resolve() / "projects"
    assert (state.projects_root / state.current_slug).is_dir()
    assert any(item["name"] == "Из диалога" for item in state.project_list())
    assert WebState(tmp_path / "workspace").data_dir_status()["folder"] == str(chosen.resolve())


def test_cancelled_picker_changes_nothing(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    before = state.projects_root
    monkeypatch.setattr(web_server, "choose_folder_dialog", lambda initial="": "")

    result = state.pick_storage_dir()

    assert result["cancelled"] is True
    assert state.projects_root == before
    assert state.data_dir_status()["path"] == ""


def test_picker_is_blocked_while_flow_queue_is_live(tmp_path, monkeypatch):
    state = WebState(tmp_path / "workspace")
    with state.flow_lock:
        state.flow_status = "running"
        state.flow_current = {"number": 1, "prompt": "active"}
    monkeypatch.setattr(web_server, "choose_folder_dialog", lambda initial="": str(tmp_path / "other"))
    with pytest.raises(RuntimeError, match="очередь Flow"):
        state.pick_storage_dir()


def test_picker_reports_a_missing_dialog_clearly(tmp_path, monkeypatch):
    class Broken:
        returncode = 1
        stdout = b""
        stderr = b"ModuleNotFoundError: No module named '_tkinter'"

    monkeypatch.setattr("subprocess.run", lambda *a, **k: Broken())
    with pytest.raises(ValueError, match="tkinter"):
        web_server.choose_folder_dialog(str(tmp_path))


def test_damaged_settings_file_is_kept_not_overwritten(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "settings.json").write_text("{не json", encoding="utf-8")

    state = WebState(workspace)
    state.set_ffmpeg_path("")  # a save after the damage must not destroy the evidence

    backups = list(workspace.glob("settings.broken-*.json"))
    assert backups, "the damaged file must be kept as a copy"
    assert backups[0].read_text(encoding="utf-8") == "{не json"


def test_settings_writes_do_not_erase_each_other(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.set_data_dir(str(tmp_path / "folder"))
    state._write_telegram_settings({"token": "x"})
    settings = web_server.json.loads((tmp_path / "workspace" / "settings.json").read_text(encoding="utf-8"))
    assert settings["data_dir"] == str(tmp_path / "folder")
    assert settings["telegram"] == {"token": "x"}


def test_storage_route_exists_and_old_temp_route_is_gone():
    server = (PROJECT_ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")
    assert '"/api/data-dir/pick"' in server
    assert '"/api/temp-dir"' not in server
