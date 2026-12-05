"""1.16.0 part 4 (UI): montage in two columns with four tabs and a sticky side, compact action buttons,
scene thumbnails, Chatterbox card in Downloads, three service columns, wrapped error journal, collapsed log repeats,
the skipped-scenes notice with its button. Structure is checked with a real HTML parser, not by string position."""
import threading
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

from flowbatch.web_server import FlowBatchHandler, WebState

PAGE = Path(__file__).resolve().parents[1] / "webui" / "index.html"
VOID = {"input", "br", "img", "hr", "meta", "link", "source", "area", "col", "embed", "wbr", "param", "track"}


class _Tree(HTMLParser):
    """Records, for every element id, the chain of ids and classes of its ancestors, and the page section it sits in."""

    def __init__(self):
        super().__init__()
        self.stack = []  # (tag, id, classes, page_id)
        self.ancestors = {}  # element id -> set of ancestor ids / classes
        self.page_of = {}  # element id -> page section id
        self.page = None

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        element_id = data.get("id", "")
        classes = set((data.get("class") or "").split())
        if tag == "section" and "page" in classes:
            self.page = element_id
        if element_id:
            above = set()
            data_pane = data.get("data-montage-pane")
            for _tag, parent_id, parent_classes, _page in self.stack:
                if parent_id:
                    above.add(parent_id)
                above |= parent_classes
            self.ancestors[element_id] = above
            self.page_of[element_id] = self.page
        if tag not in VOID:
            pane = data.get("data-montage-pane")
            self.stack.append((tag, element_id, classes | ({f"pane:{pane}"} if pane else set()), self.page))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        while self.stack:
            top = self.stack.pop()
            if top[0] == tag:
                break


def _tree():
    parser = _Tree()
    parser.feed(PAGE.read_text(encoding="utf-8"))
    return parser


def _get(port, path):
    try:
        with urlopen(f"http://127.0.0.1:{port}{path}") as response:
            return response.status, response.headers.get("Content-Type"), response.read()
    except HTTPError as error:
        return error.code, None, b""


def test_scene_pictures_are_served_from_the_project_assets_folder_only(tmp_path):
    state = WebState(tmp_path / "workspace")
    picture = state.assets_dir / "images_flow" / "scene_001.jpg"
    picture.parent.mkdir(parents=True, exist_ok=True)
    picture.write_bytes(b"\xff\xd8\xff demo")
    (state.assets_dir / "notes.txt").write_text("secret", encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), FlowBatchHandler)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_port
        status, content_type, body = _get(port, "/api/project-asset?path=" + quote("images_flow/scene_001.jpg"))
        assert status == 200 and body == b"\xff\xd8\xff demo"
        assert content_type == "image/jpeg"
        assert _get(port, "/api/project-asset?path=" + quote("notes.txt"))[0] == 404
        assert _get(port, "/api/project-asset?path=" + quote("../outside.jpg"))[0] == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_montage_has_four_tabs_in_order_and_a_two_column_layout():
    html = PAGE.read_text(encoding="utf-8")
    tabs = ["Субтитры", "Кадрирование и хук", "Музыка и звук", "Видео и кодек"]
    positions = [html.index(f'data-montage-tab="{key}">{label}</button>') for key, label in zip(
        ["sub", "frame", "music", "video"], tabs)]
    assert positions == sorted(positions)
    assert html.count('data-montage-pane="') == 4
    assert ".montage-grid{grid-template-columns:minmax(0,1.55fr) minmax(270px,.8fr)" in html
    assert ".montage-side{position:sticky;top:12px" in html


def test_montage_controls_sit_in_the_right_tab_and_assembly_in_the_sticky_column():
    tree = _tree()
    expected_pane = {
        "subtitleStyle": "sub", "subtitleColor": "sub", "subtitleAdvanced": "sub",
        "framingPreset": "frame", "hookEnabled": "frame", "aspectRatio": "frame", "autoShorts": "frame", "zoomRange": "frame",
        "bgMusicEnabled": "music", "bgMusicPreset": "music", "bgMusicTrack": "music", "bgMusicVolume": "music",
        "duckingEnabled": "music", "loudnormEnabled": "music", "bgMusicFile": "music", "bgMusicPreview": "music",
        "outroFile": "video", "outroDuration": "video", "transitionRange": "video",
        "transitionMode": "video", "audioPadTailRange": "video", "resolution": "video",
        "fps": "video", "renderEncoder": "video", "renderThreads": "video",
    }
    for element_id, pane in expected_pane.items():
        assert f"pane:{pane}" in tree.ancestors[element_id], element_id
    # assembly and the render button sit in the sticky side column, outside the settings panel
    for element_id in ["renderStart", "renderProgress", "renderImageStatus", "renderVideoCountBox"]:
        assert "montage-side" in tree.ancestors[element_id], element_id
        assert "montage-settings" not in tree.ancestors[element_id], element_id
    # the preview (aside) is in the same side column
    aside_ids = [key for key, value in tree.ancestors.items() if "montage-side" in value]
    assert "renderStart" in aside_ids
    assert "montage-main" in tree.ancestors["subtitleStyle"] and "montage-settings" in tree.ancestors["subtitleStyle"]


def test_compact_action_buttons_are_220_to_340_wide_and_42_high():
    html = PAGE.read_text(encoding="utf-8")
    assert ".action-btn{height:42px;min-width:220px;max-width:340px" in html
    for button_id in ["renderStart", "voiceQueueStart", "localVoiceStart", "quickRender", "flowQueueStart"]:
        start = html.index(f'id="{button_id}"')
        tag = html[html.rindex("<button", 0, start):start]
        assert "action-btn" in tag, button_id


def test_chatterbox_card_moved_to_downloads_and_voice_tab_points_there():
    tree = _tree()
    assert tree.page_of["localVoiceSetup"] == "page-downloads"
    assert "dlChatterbox" in tree.ancestors["localVoiceSetup"]
    assert "localVoicePanel" not in tree.ancestors["localVoiceSetup"]
    assert tree.page_of["localVoiceSetupHint"] == "page-voice"


def test_three_service_columns_and_wrapped_error_journal_css():
    html = PAGE.read_text(encoding="utf-8")
    assert "#page-settings .settings-grid{grid-template-columns:repeat(3,minmax(0,1fr))}" in html
    last = html.rindex("#errorJournalText{")
    rule = html[last:html.index("}", last)]
    assert "word-break:break-word" in rule and "overflow-x:hidden" in rule and "white-space:pre-wrap" in rule
    assert "white-space:pre;overflow:auto" not in html[last:]


def test_journal_collapses_repeated_lines_and_scene_list_shows_pictures():
    html = PAGE.read_text(encoding="utf-8")
    assert "function collapseLogLines(lines)" in html
    assert "collapseLogLines(logs.slice(-55))" in html
    assert 'class="log-repeat"' in html
    assert 'class="scene-thumb" loading="lazy"' in html
    assert "src=\"/api/project-asset?path=${encodeURIComponent(scene.image_path)}\"" in html


def test_skipped_scenes_notice_clears_the_skip_list_and_flow_shows_requeue_badge():
    html = PAGE.read_text(encoding="utf-8")
    assert "function renderVoiceSkipped(skipped)" in html
    assert "renderVoiceSkipped(data.voice_queue?.skipped_scenes)" in html
    assert "api('/api/voice/skipped/clear'" in html
    assert 'id="voiceSkippedClear"' in html
    tree = _tree()
    assert tree.page_of["voiceSkippedBox"] == "page-voice"
    assert tree.page_of["flowRequeueBadge"] == "page-photos"
    server = Path(__file__).resolve().parents[1] / "flowbatch" / "web_server.py"
    assert '"/api/voice/skipped/clear"' in server.read_text(encoding="utf-8")
