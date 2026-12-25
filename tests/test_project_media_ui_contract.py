from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
UI_PATH = ROOT / "webui" / "index.html"
SERVER_PATH = ROOT / "flowbatch" / "web_server.py"


def test_generated_media_controls_stay_in_their_respective_tabs():
    ui = UI_PATH.read_text(encoding="utf-8")
    photos = ui.split('<section class="page" id="page-photos">', 1)[1].split('<section class="page" id="page-voice">', 1)[0]
    voice = ui.split('<section class="page" id="page-voice">', 1)[1].split('<section class="page" id="page-montage">', 1)[0]

    assert 'id="clearGeneratedPhotos"' in photos
    assert 'data-delete-generated-image="${number}"' in ui
    assert 'id="clearGeneratedAudio"' in voice
    assert 'data-delete-generated-audio="${number}"' in ui
    assert "deleteGeneratedMedia('images'" in ui
    assert "deleteGeneratedMedia('audio'" in ui
    assert "Загруженные вручную изображения не затрагиваются" in ui
    assert "Загруженные вручную файлы не затрагиваются" in ui


def test_project_controls_use_exact_name_confirmation_and_backend_scoping():
    ui = UI_PATH.read_text(encoding="utf-8")
    server = SERVER_PATH.read_text(encoding="utf-8")

    for element_id in ("projectSelect", "createProject", "deleteProject"):
        assert f'id="{element_id}"' in ui
    assert "window.prompt(`Для подтверждения введите точное имя проекта" in ui
    assert "confirmation!==project.name" in ui
    assert "'/api/project/create'" in ui and "'/api/project/delete'" in ui
    assert 'generated_dir = "images_flow" if kind == "images" else "audio_ai_studio"' in server
    assert 'shutil.rmtree(resolved)' in server
    assert "self._ensure_no_active_work()" in server
