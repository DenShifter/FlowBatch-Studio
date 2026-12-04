"""Each scene's voice file is served from the project folder so the page can play it; nothing else is served."""
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

from flowbatch.web_server import FlowBatchHandler, WebState

PAGE = __import__("pathlib").Path(__file__).resolve().parents[1] / "webui" / "index.html"


def _get(port, path):
    try:
        with urlopen(f"http://127.0.0.1:{port}{path}") as response:
            return response.status, response.headers.get("Content-Type"), response.read()
    except HTTPError as error:
        return error.code, None, b""


def test_scene_audio_is_served_only_from_the_project_assets_folder(tmp_path):
    state = WebState(tmp_path / "workspace")
    scene_audio = state.assets_dir / "audio_ai_studio" / "en" / "001.wav"
    scene_audio.parent.mkdir(parents=True, exist_ok=True)
    scene_audio.write_bytes(b"RIFF0000WAVEfmt demo")
    (state.assets_dir / "notes.txt").write_text("secret", encoding="utf-8")
    outside = tmp_path / "outside.wav"
    outside.write_bytes(b"outside")

    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_port
        status, content_type, body = _get(port, "/api/project-asset?path=" + quote("audio_ai_studio/en/001.wav"))
        assert status == 200 and body == b"RIFF0000WAVEfmt demo"
        assert content_type and content_type.startswith("audio/")
        assert _get(port, "/api/project-asset?path=" + quote("notes.txt"))[0] == 404
        assert _get(port, "/api/project-asset?path=" + quote("../outside.wav"))[0] == 404
        assert _get(port, "/api/project-asset?path=" + quote("/etc/passwd"))[0] == 404
        assert _get(port, "/api/project-asset?path=" + quote("audio_ai_studio/en/missing.wav"))[0] == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_page_builds_players_and_does_not_rebuild_identical_list():
    html = PAGE.read_text(encoding="utf-8")
    assert "function voicePlayersHtml(scene)" in html
    assert "/api/project-asset?path=${encodeURIComponent(item.path)}" in html
    assert "${voicePlayersHtml(scene)}" in html
    assert "function setVoiceListHtml(box,html){if(box.dataset.renderedHtml===html)return;" in html
    assert "setVoiceListHtml(voiceList,voiceHtml)" in html
