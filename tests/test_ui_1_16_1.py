"""1.16.1: zoom without pixel shake (strict centre, monotone zoom, 4x supersampling at 1080p with lanczos),
scene thumbnails with ETag cache-busting, the Chatterbox language/voice grid, round scene badges,
full-frame lightbox, and the orange banners shown only while something is missing."""
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

import pytest

from flowbatch.renderer import ZOOM_SOURCE_MAX_WIDTH, ZOOM_SUPERSAMPLE, _zoom_supersample, zoom_motion
from flowbatch.web_server import FlowBatchHandler, WebState

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "webui" / "index.html"


# ---------------------------------------------------------------- zoom: no shake
def test_1080p_gets_4x_supersampling_and_720p_keeps_4x():
    assert ZOOM_SUPERSAMPLE == 4
    assert ZOOM_SOURCE_MAX_WIDTH == 7680
    assert _zoom_supersample(1920) == 4  # 7680 px source: the step of zoompan is 0.25 output px
    assert _zoom_supersample(1280) == 4  # 5120 px source


@pytest.mark.parametrize("preset", ["standard", "cinematic_tight", "dynamic_alternating"])
def test_zoom_expressions_have_no_rounding_functions(preset):
    for scene_index in range(4):
        z, x, y = zoom_motion(preset, scene_index, frames=300, zoom_value=0.08)
        for expression in (z, x, y):
            assert "trunc" not in expression and "round" not in expression and "floor" not in expression


def test_standard_preset_centres_exactly_and_zoom_is_monotone():
    z, x, y = zoom_motion("standard", 0, frames=300, zoom_value=0.08)
    assert x == "iw/2-(iw/zoom/2)"
    assert y == "ih/2-(ih/zoom/2)"
    values = [eval(z, {"min": min, "max": max}, {"on": frame}) for frame in range(300)]
    assert values[0] == pytest.approx(1.0)
    assert values[-1] == pytest.approx(1.08, abs=1e-6)
    assert all(b >= a - 1e-12 for a, b in zip(values, values[1:]))  # never goes back: no jumps


# ---------------------------------------------------------------- thumbnails: ETag cache-busting
def _get(port, path, headers=None):
    try:
        with urlopen(Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})) as response:
            return response.status, dict(response.headers), response.read()
    except HTTPError as error:
        return error.code, dict(error.headers or {}), b""


def test_picture_is_served_with_an_etag_and_304_until_it_is_regenerated(tmp_path):
    state = WebState(tmp_path / "workspace")
    picture = state.assets_dir / "images_flow" / "scene_001.jpg"
    picture.parent.mkdir(parents=True, exist_ok=True)
    picture.write_bytes(b"\xff\xd8\xff first")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_port
        path = "/api/project-asset?path=" + quote("images_flow/scene_001.jpg")
        status, headers, body = _get(port, path)
        assert status == 200 and body == b"\xff\xd8\xff first"
        etag = headers["ETag"]
        assert headers["Content-Type"] == "image/jpeg"
        assert _get(port, path, {"If-None-Match": etag})[0] == 304  # unchanged: no bytes sent

        picture.write_bytes(b"\xff\xd8\xff regenerated and longer")  # the same file name, new content
        status, headers, body = _get(port, path, {"If-None-Match": etag})
        assert status == 200 and body == b"\xff\xd8\xff regenerated and longer"
        assert headers["ETag"] != etag
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_server_builds_the_tag_from_mtime_and_size():
    source = (ROOT / "flowbatch" / "web_server.py").read_text(encoding="utf-8")
    assert 'etag = f\'"{stat.st_mtime_ns:x}-{stat.st_size:x}"\'' in source
    assert 'self.headers.get("If-None-Match") == etag' in source
    assert "self.send_response(304)" in source


# ---------------------------------------------------------------- page
def test_scene_list_uses_16x9_thumbnails_with_a_placeholder_and_no_full_rebuild():
    html = PAGE.read_text(encoding="utf-8")
    assert "setVoiceListHtml(photoList,scenes.map(scene=>{" in html  # rebuilt only when the HTML changed
    assert ".scene-thumb-btn{display:block;flex:none;width:96px;height:54px" in html
    assert ".scene-thumb-btn img{display:block;width:96px;height:54px;object-fit:cover}" in html
    assert "border:1px solid var(--line);border-radius:6px;overflow:hidden" in html
    assert "scene-thumb-empty" in html
    assert "#flowSceneList .manual-row{grid-template-columns:40px 96px minmax(0,1fr) auto}" in html
    assert 'data-full="/api/project-asset?path=${encodeURIComponent(scene.image_path)}"' in html
    assert 'src="/api/project-asset?path=${encodeURIComponent(scene.image_path)}"' in html


def test_lightbox_opens_on_click_and_closes_on_outside_click_or_escape():
    html = PAGE.read_text(encoding="utf-8")
    assert 'id="imageLightbox" hidden' in html and 'id="imageLightboxImg"' in html
    assert "closest?.('.scene-thumb-btn')" in html
    assert "event.key==='Escape'" in html
    assert ".img-lightbox{position:fixed;inset:0;z-index:9000" in html


def test_chatterbox_languages_wrap_and_voices_sit_in_two_columns_under_them():
    html = PAGE.read_text(encoding="utf-8")
    assert "#localVoiceLanguages .lang-chips,[data-lang-list] .lang-chips{display:flex;flex-wrap:wrap" in html
    assert "#localVoiceRows{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))" in html
    assert "@media (max-width:760px){#localVoiceRows{grid-template-columns:1fr}}" in html
    # DOM order: languages, then the voice rows, then the start button
    languages = html.index('data-lang-list="local"')
    rows = html.index('id="localVoiceRows"')
    start = html.index('id="localVoiceStart"')
    assert languages < rows < start


def test_scene_badge_is_a_full_round_40_px_circle():
    html = PAGE.read_text(encoding="utf-8")
    assert ".voice-num{width:40px;height:40px;border-radius:50%;line-height:1;padding:0;box-sizing:border-box;flex:none}" in html


def test_orange_banners_show_only_while_something_is_missing():
    html = PAGE.read_text(encoding="utf-8")
    assert "setHint('hintExtensionFlow',!!state&&!ext&&(state.scenes||[]).some(scene=>!scene.image));" in html
    assert "setHint('hintExtensionVoice',!!state&&!ext&&(voiceMissingTracks==null||voiceMissingTracks>0));" in html
    # the voice count is stored where the queue is rendered, and the banner is refreshed right after
    assert "voiceMissingTracks=missing;renderDownloadHints();" in html
    assert "renderLists(state.scenes)" in html
