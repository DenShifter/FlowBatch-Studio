from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_UI = PROJECT_ROOT / "webui" / "index.html"
SERVER = PROJECT_ROOT / "flowbatch" / "web_server.py"


def test_auto_mode_and_single_storage_folder_controls_exist_in_ui():
    ui = WEB_UI.read_text(encoding="utf-8")
    for element_id in ("autoPanel", "autoStatePill", "autoSteps", "autoMessage", "autoStart", "autoStop",
                       "storageDirPath", "storageDirNote", "pickStorageDir", "resetStorageDir"):
        assert f'id="{element_id}"' in ui, element_id
    for function in ("startAutoPipeline", "stopAutoPipeline", "renderPipeline", "renderStorageDir",
                     "pickStorageDir", "resetStorageDir", "renderOptionsFromForm"):
        assert f"function {function}(" in ui, function
    assert "renderPipeline(data.pipeline)" in ui
    assert "renderStorageDir(data.data_dir)" in ui
    # the old separate temporary-folder field and its save button must be gone
    assert 'id="tempDir"' not in ui and 'id="saveTempDir"' not in ui and 'id="dataDir"' not in ui
    assert "startTask('render',renderOptionsFromForm())" in ui


def test_auto_mode_posts_to_the_routes_the_server_defines():
    ui = WEB_UI.read_text(encoding="utf-8")
    server = SERVER.read_text(encoding="utf-8")
    for route in ("/api/pipeline/start", "/api/pipeline/stop", "/api/data-dir/pick", "/api/voice/plan"):
        assert route in ui, route
    for route in ("/api/pipeline", "/api/pipeline/start", "/api/pipeline/stop", "/api/data-dir/pick"):
        assert f'"{route}"' in server, route
