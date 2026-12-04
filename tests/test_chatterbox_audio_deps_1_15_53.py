"""1.15.53: cffi (_cffi_backend) and soundfile are checked by name, a broken copy gets a reinstall instruction,
the installer reinstalls them with --force-reinstall --no-cache-dir, and a venv made by another Python version
is rebuilt instead of reused."""
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from flowbatch import chatterbox_engine as engine
from flowbatch import chatterbox_worker as worker


def _fake_modules(monkeypatch, *, broken: str | None = None):
    names = ["torch", "torchaudio", "_cffi_backend", "soundfile", "transformers", "transformers.models",
             "transformers.models.llama", "transformers.models.llama.modeling_llama", "chatterbox",
             "chatterbox.mtl_tts"]
    for name in names:
        module = types.ModuleType(name)
        module.LlamaModel = object
        module.ChatterboxMultilingualTTS = object
        monkeypatch.setitem(sys.modules, name, module)
    if broken is not None:
        monkeypatch.setitem(sys.modules, broken, None)  # importing this name now fails


# ---- the import check -----------------------------------------------------------------------------

def test_a_broken_cffi_is_named_with_the_reinstall_instruction(monkeypatch):
    _fake_modules(monkeypatch, broken="_cffi_backend")
    with pytest.raises(worker.ImportCheckError) as info:
        worker.check_imports()
    message = str(info.value)
    assert "cffi" in message and "_cffi_backend" in message
    assert "Установить Chatterbox" in message and "venv" in message
    assert "LlamaModel" not in message  # the audio step is checked first, so it is the reported cause


def test_a_broken_soundfile_is_named_with_the_reinstall_instruction(monkeypatch):
    _fake_modules(monkeypatch, broken="soundfile")
    with pytest.raises(worker.ImportCheckError) as info:
        worker.check_imports()
    assert "soundfile" in str(info.value) and "Установить Chatterbox" in str(info.value)


def test_a_broken_llama_import_keeps_its_own_message_without_the_audio_hint(monkeypatch):
    _fake_modules(monkeypatch, broken="transformers.models.llama.modeling_llama")
    with pytest.raises(worker.ImportCheckError) as info:
        worker.check_imports()
    assert "LlamaModel" in str(info.value)
    assert "аудио-зависимостей" not in str(info.value)


def test_cffi_and_soundfile_are_in_the_version_report():
    assert "cffi" in worker.VERSION_PACKAGES and "soundfile" in worker.VERSION_PACKAGES


def test_the_audio_packages_are_pinned_in_the_installer_list():
    assert engine.AUDIO_PACKAGES == ["cffi", "soundfile"]


# ---- the marker and the Python version ------------------------------------------------------------

def _make_venv_python(workspace: Path) -> Path:
    python = engine.venv_python(workspace)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("", encoding="utf-8")
    return python


def _write_marker(data: dict) -> Path:
    marker = engine.ENGINE_DIR / engine.MARKER_NAME
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps(data), encoding="utf-8")
    return marker


def test_installed_is_true_for_the_same_python_version(tmp_path):
    _make_venv_python(tmp_path)
    _write_marker({"chatterbox_tts": "0.1.7", "python": engine._this_python()})
    assert engine.installed(tmp_path)


def test_installed_is_false_when_the_venv_was_made_by_another_python_version(tmp_path):
    _make_venv_python(tmp_path)
    _write_marker({"chatterbox_tts": "0.1.7", "python": "3.7"})
    assert not engine.installed(tmp_path)


def test_a_marker_from_before_1_15_53_without_the_python_field_is_still_installed(tmp_path):
    _make_venv_python(tmp_path)
    _write_marker({"chatterbox_tts": "0.1.7", "installed": 1.0})
    assert engine.installed(tmp_path)


def test_a_marker_that_is_not_json_is_not_installed(tmp_path):
    _make_venv_python(tmp_path)
    marker = engine.ENGINE_DIR / engine.MARKER_NAME
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{broken", encoding="utf-8")
    assert not engine.installed(tmp_path)


def _fake_venv_creation(monkeypatch):
    """`python -m venv <dir>` creates the interpreter file only; the rest is not needed for these checks."""
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if len(args) >= 4 and args[1:3] == ["-m", "venv"]:
            target = Path(args[3])
            python = target / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(engine.subprocess, "run", fake_run)
    return calls


def _run_install(monkeypatch, workspace: Path):
    pip_calls = []
    monkeypatch.setattr(engine.ChatterboxInstall, "_pip", lambda self, python, *args: pip_calls.append(list(args)))
    monkeypatch.setattr(engine, "verify_engine", lambda python, timeout=900: {"cffi": "2.1.1"})
    install = engine.ChatterboxInstall(on_error=lambda *args: None)
    install._run(workspace)
    return install, pip_calls


def test_install_reinstalls_cffi_and_soundfile_without_cache_after_the_normal_packages(tmp_path, monkeypatch):
    _fake_venv_creation(monkeypatch)
    install, pip_calls = _run_install(monkeypatch, tmp_path)
    assert install.snapshot()["state"] == "done"
    forced = [call for call in pip_calls if "--force-reinstall" in call]
    assert forced == [["--force-reinstall", "--no-cache-dir", "cffi", "soundfile"]]
    # the reinstall comes after the packages that depend on them
    assert pip_calls.index(forced[0]) > next(i for i, call in enumerate(pip_calls) if "chatterbox-tts==0.1.7" in call)


def test_install_writes_the_python_version_into_the_marker(tmp_path, monkeypatch):
    _fake_venv_creation(monkeypatch)
    _run_install(monkeypatch, tmp_path)
    data = json.loads((engine.ENGINE_DIR / engine.MARKER_NAME).read_text(encoding="utf-8"))
    assert data["python"] == engine._this_python()
    assert engine.installed(tmp_path)


def test_install_rebuilds_a_venv_made_by_another_python_version(tmp_path, monkeypatch):
    stale = engine.venv_python(tmp_path).parent / "stale-marker-from-old-python"
    _make_venv_python(tmp_path)
    stale.write_text("old", encoding="utf-8")
    _write_marker({"chatterbox_tts": "0.1.7", "python": "3.7"})
    calls = _fake_venv_creation(monkeypatch)

    install, _ = _run_install(monkeypatch, tmp_path)

    assert not stale.exists()  # the old venv folder was removed, not reused
    assert any(call[1:3] == ["-m", "venv"] for call in calls)  # and a new one was created
    assert install.snapshot()["state"] == "done"


def test_install_keeps_a_venv_made_by_the_same_python_version(tmp_path, monkeypatch):
    keep = engine.venv_python(tmp_path).parent / "kept-file"
    _make_venv_python(tmp_path)
    keep.write_text("keep", encoding="utf-8")
    _write_marker({"chatterbox_tts": "0.1.7", "python": engine._this_python()})
    calls = _fake_venv_creation(monkeypatch)

    _run_install(monkeypatch, tmp_path)

    assert keep.exists()
    assert not any(call[1:3] == ["-m", "venv"] for call in calls)  # no new venv


# ---- the reinstall button in the web page ----------------------------------------------------------

WEB_UI = Path(__file__).resolve().parents[1] / "webui" / "index.html"


def test_the_page_offers_a_reinstall_button_when_the_engine_is_installed():
    html = WEB_UI.read_text(encoding="utf-8")
    assert "Переустановить Chatterbox" in html
    # the installed branch wires the same button to the install endpoint (not only the not-installed one)
    installed_branch = html.split("}else{\n    // 1.15.53", 1)[1].split("\n  }\n", 1)[0]
    assert "localVoiceInstall" in installed_branch and "installLocalVoice" in installed_branch
    assert "Голоса и профили остаются" in installed_branch


def test_the_page_scripts_are_valid_javascript():
    import re
    import shutil
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed here")
    html = WEB_UI.read_text(encoding="utf-8")
    scripts = re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", html, flags=re.S)
    assert scripts
    for index, block in enumerate(scripts):
        path = Path(os.environ.get("TMPDIR", "/tmp")) / f"webui_script_{index}.js"
        path.write_text(block, encoding="utf-8")
        result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr[-500:]
