import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VOICE = (ROOT / "chrome_extension" / "voice_content.js").read_text(encoding="utf-8")

NODE_HARNESS = r"""
const vm = require("vm");
const [, , source, mode] = process.argv;
const panel = { open: true };
const clicks = [];
const keys = [];
const closeBtn = { tag: "close", text: "close", isConnected: true, getBoundingClientRect: () => ({ top: 30, left: 1500, width: 20, height: 20 }) };
const searchField = { isConnected: true, placeholder: "Search voices", getBoundingClientRect: () => ({ top: 200, left: 1200, width: 300, height: 30 }) };
const context = {
  console, setTimeout,
  window: { innerWidth: 1568 },
  document: {
    activeElement: null,
    body: { dispatchEvent(e) { keys.push(e.key); if (mode === "escape" && e.type === "keyup") panel.open = false; } },
  },
  KeyboardEvent: class { constructor(type, init) { this.type = type; Object.assign(this, init); } },
  host: { contains: () => false },
  sleep: async () => {},
  isVisible: el => !!el && el.isConnected !== false,
  label: el => String((el && (el.placeholder || el.text)) || "").toLowerCase(),
  deepAll: sel => (sel.startsWith("input") ? (panel.open ? [searchField] : []) : (panel.open && mode === "button" ? [closeBtn] : [])),
  clickAiStudioElement: async el => { clicks.push(el.tag); if (el.tag === "close" && mode === "button") panel.open = false; },
};
vm.createContext(context);
vm.runInContext(source, context);
Promise.resolve(vm.runInContext("closeSpeakerSettingsPanel()", context))
  .then(() => console.log(JSON.stringify({ err: null, open: panel.open, clicks, keys })),
        e => console.log(JSON.stringify({ err: e.message, open: panel.open, clicks, keys })));
"""


def _slice(source: str, start: str, end: str) -> str:
    a = source.index(start)
    return source[a:source.index(end, a + 1)]


def test_launcher_leaves_port_choice_to_run_py_so_a_blocked_8765_can_fall_back():
    # 1.16.2: run.bat is gone; FlowBatchStudio.exe starts the server without forcing --port,
    # so run.py defaults to 8765 and falls back to the next free port when Windows blocks it.
    assert not (ROOT / "run.bat").exists()
    launcher_src = (ROOT / "flowbatch" / "launcher.py").read_text(encoding="utf-8")
    assert '"--no-open"' in launcher_src and '"--port"' not in launcher_src
    from flowbatch.web_server import LOCAL_PORTS
    assert LOCAL_PORTS[0] == 8765


def test_select_voice_closes_speaker_panel_before_the_picker_is_used():
    body = _slice(VOICE, "  async function selectVoice(voiceName) {", "  function findGenerateButton(input) {")
    assert body.count("closeSpeakerSettingsPanel()") >= 2
    assert body.index("closeSpeakerSettingsPanel()") < body.index("clickAiStudioElement(picker)")
    assert "Speaker settings" in VOICE


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the DOM stub check")
@pytest.mark.parametrize("mode", ["button", "escape"])
def test_open_speaker_panel_is_closed_by_close_button_or_escape(tmp_path, mode):
    source = _slice(VOICE, "  function speakerSettingsOpen() {", "  // The voice row inside the open panel")
    harness = tmp_path / "harness.js"
    harness.write_text(NODE_HARNESS, encoding="utf-8")
    result = subprocess.run(["node", str(harness), source, mode], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout.strip().splitlines()[-1])
    assert data["err"] is None and data["open"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the DOM stub check")
def test_stuck_speaker_panel_is_reported_before_run_is_clicked(tmp_path):
    source = _slice(VOICE, "  function speakerSettingsOpen() {", "  // The voice row inside the open panel")
    harness = tmp_path / "harness.js"
    harness.write_text(NODE_HARNESS, encoding="utf-8")
    result = subprocess.run(["node", str(harness), source, "stuck"], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout.strip().splitlines()[-1])
    assert data["open"] is True
    assert data["err"] and "Speaker settings" in data["err"] and "Run не отправлялся" in data["err"]
