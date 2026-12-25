"""1.15.19: subtitle preview on «Монтаж», the «Загрузки» tab, and tab hints that appear only while something is missing."""
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "webui" / "index.html").read_text(encoding="utf-8")


def page(page_id):
    start = UI.index(f'<section class="page" id="{page_id}">')
    nxt = UI.find('<section class="page', start + 10)
    return UI[start:nxt if nxt > 0 else len(UI)]


def test_downloads_tab_holds_every_download_and_connection_block():
    downloads = page("page-downloads")
    for element_id in ("dlFfmpeg", "refreshState", "ffmpegPath", "dlAlign", "wordAlignButton",
                       "dlExtension", "dlAiStudio", "dlLanguages", "downloadLanguageList"):
        assert f'id="{element_id}"' in downloads, element_id
    assert 'data-page="downloads"' in UI and 'id="navDownloadCount"' in UI


def test_other_tabs_no_longer_carry_permanent_download_panels():
    assert 'id="refreshState"' not in page("page-settings")
    assert "FFmpeg / libass</h3>" not in page("page-settings")
    assert 'id="wordAlignBox"' not in page("page-montage")
    assert "Подключить браузер</h2>" not in page("page-photos")
    assert "Подготовка AI Studio</h2>" not in page("page-voice")
    assert 'class="panel flow-setup-panel"' not in UI


def test_tabs_show_a_link_line_instead_of_the_download_block():
    montage, voice, photos = page("page-montage"), page("page-voice"), page("page-photos")
    for hint in ("hintFfmpeg", "hintAlign"):
        assert f'id="{hint}"' in montage and f'id="{hint}" hidden' in montage
    for hint in ("hintLanguages", "hintExtensionVoice"):
        assert f'id="{hint}" hidden' in voice
    assert 'id="hintExtensionFlow" hidden' in photos
    assert UI.count('data-goto-downloads="extension"') >= 2


def test_subtitle_preview_is_on_montage_with_live_controls():
    montage = page("page-montage")
    for element_id in ("subPreview", "subPreviewFrame", "subPreviewCaption", "subtitlePreviewText", "subtitlePreviewToggle"):
        assert f'id="{element_id}"' in montage, element_id
    assert "function renderSubtitlePreview()" in UI and "renderSubtitlePreview();" in UI.split("function updateSubtitleControlState(){", 1)[1][:80]
    assert "function subPreviewChunks(text)" in UI and "karaoke_groups" in UI  # mirrors the Python grouping rules


def test_language_choice_uses_chips_and_quick_actions():
    assert 'class="lang-chips"' in UI and "data-lang-quick=\"installed\"" in UI and "data-lang-quick=\"none\"" in UI
    assert "function renderDownloadLanguages()" in UI and "function installDelegation()" in UI
    assert "$('voiceLanguageList').addEventListener('click'" not in UI


def test_every_element_id_used_by_script_exists_in_markup():
    script = UI[UI.index("<script>") + len("<script>"): UI.rindex("</script>")]
    used = set(re.findall(r"\$\('([A-Za-z0-9_\-]+)'\)", script))
    missing = sorted(i for i in used if f'id="{i}"' not in UI)
    assert missing == []


def test_script_parses_when_node_is_available():
    node = shutil.which("node")
    if not node:
        return
    script = UI[UI.index("<script>") + len("<script>"): UI.rindex("</script>")]
    path = ROOT / "build_ui_check.js"
    path.write_text(script, encoding="utf-8")
    try:
        result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    finally:
        path.unlink(missing_ok=True)
