from __future__ import annotations

import pytest

from flowbatch.web_server import WebState


def test_data_dir_moves_existing_projects_and_keeps_current_project(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.create_project("Легион")
    old_folder = state.projects_root / state.current_slug
    assert old_folder.is_dir()
    target = tmp_path / "bigdisk"

    result = state.set_data_dir(str(target))

    assert state.projects_root == target.resolve() / "projects"
    assert (state.projects_root / "Легион").is_dir()
    assert not old_folder.exists(), "files must be moved, not copied, so the system drive is freed"
    assert state.current_slug == "Легион"
    assert "Легион" in result["moved"] or any("Легион" in name for name in result["moved"])
    assert state.data_dir_status()["effective"] == str(state.projects_root)


def test_data_dir_survives_restart(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.create_project("Постоянный")
    target = tmp_path / "data"
    state.set_data_dir(str(target))

    restarted = WebState(tmp_path / "workspace")
    assert restarted.projects_root == target.resolve() / "projects"
    assert any(item["name"] == "Постоянный" for item in restarted.project_list())


def test_data_dir_is_blocked_while_flow_queue_is_live(tmp_path):
    state = WebState(tmp_path / "workspace")
    with state.flow_lock:
        state.flow_status = "running"
        state.flow_current = {"number": 1, "prompt": "active"}
    with pytest.raises(RuntimeError, match="очередь Flow"):
        state.set_data_dir(str(tmp_path / "other"))
    assert state.projects_root == (tmp_path / "workspace" / "projects")


def test_empty_path_returns_to_workspace_projects(tmp_path):
    state = WebState(tmp_path / "workspace")
    state.set_data_dir(str(tmp_path / "moved"))
    state.set_data_dir("")
    assert state.projects_root == (tmp_path / "workspace" / "projects")
