"""1.15.52: the real cause of a Chatterbox failure is reported (exception chain, full traceback), the model
process gets only its own venv (no PYTHONPATH of the parent, no stray torch\\lib on PATH, no script folder
on sys.path), and the import of LlamaModel and chatterbox is checked explicitly."""
import io
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from flowbatch import chatterbox_engine as engine
from flowbatch import chatterbox_worker as worker
from flowbatch import local_tts


# ---- 1. the exception chain is unwrapped and reported --------------------------------------------

def _wrapped_like_transformers():
    """The shape transformers' lazy modules raise: a generic message `from` the real error."""
    try:
        try:
            raise ImportError("cannot import name 'X' from 'torch.utils'")
        except ImportError as root:
            raise ModuleNotFoundError(
                "Could not import module 'LlamaModel'. Are this object's requirements defined correctly?"
            ) from root
    except ModuleNotFoundError as exc:
        return exc


def test_exception_chain_follows_the_explicit_cause_to_the_root():
    chain = worker.exception_chain(_wrapped_like_transformers())
    assert [type(item).__name__ for item in chain] == ["ModuleNotFoundError", "ImportError"]


def test_describe_error_puts_the_root_cause_into_the_short_message_and_the_full_traceback_into_detail():
    message, detail = worker.describe_error(_wrapped_like_transformers())
    assert "LlamaModel" in message
    assert "cannot import name 'X' from 'torch.utils'" in message  # the real reason is visible at once
    assert message.count("Причина:") == 1
    assert "cannot import name 'X'" in detail  # the traceback text carries the whole chain
    assert "The above exception was the direct cause" in detail


def test_implicit_context_is_followed_when_there_is_no_explicit_cause():
    try:
        try:
            raise RuntimeError("root in context")
        except RuntimeError:
            raise ValueError("outer without from")
    except ValueError as exc:
        message, _ = worker.describe_error(exc)
    assert "root in context" in message


def test_a_self_referencing_chain_terminates():
    loop = RuntimeError("loop")
    loop.__cause__ = loop
    assert len(worker.exception_chain(loop)) == 1


def test_detail_includes_the_package_versions_when_an_import_check_failed():
    error = worker.ImportCheckError("Не загружается torch.")
    error.versions = {"torch": "2.6.0+cpu", "transformers": "5.2.0"}
    try:
        raise error from RuntimeError("c10.dll failed")
    except worker.ImportCheckError as exc:
        _, detail = worker.describe_error(exc)
    assert "transformers=5.2.0" in detail and "torch=2.6.0+cpu" in detail


# ---- 2. the explicit import check (LlamaModel and chatterbox) ------------------------------------

def _fake_modules(monkeypatch, *, broken: str | None = None):
    """Stand-ins for the packages, so the check runs without the real ones (the test env has no torch)."""
    names = ["torch", "torchaudio", "transformers", "transformers.models", "transformers.models.llama",
             "transformers.models.llama.modeling_llama", "chatterbox", "chatterbox.mtl_tts"]
    for name in names:
        module = types.ModuleType(name)
        module.LlamaModel = object
        module.ChatterboxMultilingualTTS = object
        monkeypatch.setitem(sys.modules, name, module)
    if broken is not None:
        monkeypatch.setitem(sys.modules, broken, None)  # `import` of this name now fails


def test_import_check_passes_when_every_step_imports(monkeypatch):
    _fake_modules(monkeypatch)
    versions = worker.check_imports()
    assert set(versions) == set(worker.VERSION_PACKAGES)


def test_import_check_names_llama_model_and_keeps_the_real_cause(monkeypatch):
    _fake_modules(monkeypatch, broken="transformers.models.llama.modeling_llama")
    with pytest.raises(worker.ImportCheckError) as info:
        worker.check_imports()
    assert "LlamaModel" in str(info.value)
    assert isinstance(info.value.__cause__, ImportError)  # the import failure itself is preserved
    assert set(info.value.versions) == set(worker.VERSION_PACKAGES)


def test_import_check_names_chatterbox_when_only_it_fails(monkeypatch):
    _fake_modules(monkeypatch, broken="chatterbox.mtl_tts")
    with pytest.raises(worker.ImportCheckError) as info:
        worker.check_imports()
    assert "chatterbox" in str(info.value)


def test_check_op_replies_with_versions_and_fake_mode_skips_the_imports(monkeypatch, capsys):
    monkeypatch.setattr(worker, "FAKE", True)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"op": "check"}\n{"op": "quit"}\n'))
    original = sys.stdout
    try:
        assert worker.main() == 0
    finally:
        sys.stdout = original
    reply = json.loads(capsys.readouterr().out.strip().splitlines()[0])
    assert reply == {"ok": True, "versions": {"fake": True}}


def test_a_failed_load_reply_carries_the_message_and_the_traceback(monkeypatch, capsys):
    def boom(self):
        try:
            raise ImportError("DLL load failed while importing torch")
        except ImportError as root:
            raise ModuleNotFoundError("Could not import module 'LlamaModel'.") from root

    monkeypatch.setattr(worker, "FAKE", False)
    monkeypatch.setattr(worker.Engine, "load", boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"op": "load"}\n{"op": "quit"}\n'))
    original = sys.stdout
    try:
        worker.main()
    finally:
        sys.stdout = original
    reply = json.loads(capsys.readouterr().out.strip().splitlines()[0])
    assert reply["ok"] is False
    assert "LlamaModel" in reply["error"] and "DLL load failed while importing torch" in reply["error"]
    assert "DLL load failed while importing torch" in reply["detail"]


# ---- 3. the model process gets only its own environment ------------------------------------------

def test_worker_env_drops_the_parent_pythonpath_and_pythonhome(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/stale/transformers-4.46")
    monkeypatch.setenv("PYTHONHOME", "/other/python")
    env = engine.worker_env({"FLOWBATCH_CHATTERBOX_FAKE": "1"})
    assert "PYTHONPATH" not in env and "PYTHONHOME" not in env
    assert env["PYTHONNOUSERSITE"] == "1"
    assert env["HF_HOME"] == str(engine.MODEL_CACHE)
    assert env["FLOWBATCH_CHATTERBOX_FAKE"] == "1"


def test_search_path_loses_other_torch_libs_but_keeps_the_engine_venv(monkeypatch):
    monkeypatch.setattr(engine.os, "pathsep", ";")  # the Windows separator, so the test runs the same on Linux
    engine_lib = str(engine.ENGINE_DIR / "venv" / "Lib" / "site-packages" / "torch" / "lib")
    value = os.pathsep.join([
        "C:\\Windows\\System32",
        "C:\\Python\\Lib\\site-packages\\torch\\lib",
        "D:\\word_align\\torch\\lib\\",
        "/opt/tools/bin",
        engine_lib,
    ])
    cleaned = engine._clean_search_path(value).split(";")
    assert "C:\\Windows\\System32" in cleaned
    assert "/opt/tools/bin" in cleaned
    assert engine_lib in cleaned
    assert "C:\\Python\\Lib\\site-packages\\torch\\lib" not in cleaned
    assert "D:\\word_align\\torch\\lib\\" not in cleaned


def test_worker_command_starts_with_dash_P_and_dash_s_and_the_worker_script():
    command = engine.worker_command(Path("/venv/bin/python"))
    assert command[0] == "/venv/bin/python"
    assert "-P" in command and "-s" in command and "-u" in command  # no script folder, no user site
    assert command[-1] == str(engine.WORKER_SCRIPT)


def test_the_model_process_starts_with_the_isolated_command_and_answers(monkeypatch):
    """A real child process with the same flags and environment; fake mode keeps it light."""
    monkeypatch.setenv("PYTHONPATH", "/stale/transformers-4.46")
    worker_proc = engine.ChatterboxWorker(
        Path("/unused"), command=engine.worker_command(Path(sys.executable)),
        env_extra={"FLOWBATCH_CHATTERBOX_FAKE": "1"},
    )
    try:
        assert worker_proc.device == "fake"
    finally:
        worker_proc.close()


# ---- 4. the detail reaches the caller, and the journal ------------------------------------------

def _script_worker(tmp_path: Path, reply: dict) -> list[str]:
    script = tmp_path / "fake_worker.py"
    line = json.dumps(reply, ensure_ascii=False)
    script.write_text(
        "import sys\n"
        "sys.stdin.readline()\n"
        f"print({line!r}, flush=True)\n",  # a Python string literal holding the JSON text
        encoding="utf-8",
    )
    return [sys.executable, "-u", str(script)]


def test_a_failed_load_raises_with_the_detail_from_the_model_process(tmp_path):
    command = _script_worker(tmp_path, {
        "ok": False,
        "error": "Не загружается LlamaModel из transformers. Причина: ImportError: root",
        "detail": "Traceback (most recent call last):\nImportError: root\n",
    })
    with pytest.raises(engine.ChatterboxError) as info:
        engine.ChatterboxWorker(Path("/unused"), command=command, load_timeout=20)
    assert "LlamaModel" in str(info.value)
    assert info.value.detail.startswith("Traceback")


def test_install_records_the_full_failure_in_the_journal_and_leaves_no_marker(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    python = engine.venv_python(ws)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("", encoding="utf-8")  # the venv exists, so the install skips creating it
    pip_calls = []
    monkeypatch.setattr(engine.ChatterboxInstall, "_pip", lambda self, python, *args: pip_calls.append(args))

    def failing_verify(python, timeout=900):
        raise engine.ChatterboxError("Не загружается LlamaModel из transformers.", detail="TRACE-LINE")

    monkeypatch.setattr(engine, "verify_engine", failing_verify)
    journal = []
    install = engine.ChatterboxInstall(on_error=lambda source, message, details: journal.append((source, message, details)))
    install._run(ws)

    assert install.snapshot()["state"] == "error"
    assert journal and journal[0][0] == "Chatterbox" and "LlamaModel" in journal[0][1]
    assert journal[0][2] == "TRACE-LINE"
    assert not engine.installed(ws)  # a failed check must not leave a marker that says "installed"
    flat = [item for call in pip_calls for item in call]
    assert "transformers==5.2.0" in flat and "chatterbox-tts==0.1.7" in flat


def test_a_local_voice_failure_is_written_to_the_journal_with_its_traceback():
    journal = []
    job = local_tts.LocalVoiceJob(on_error=lambda source, message, details: journal.append((source, message, details)))

    def build_items():
        return [(1, "text", Path("/unused/001.wav"))], ""

    def load(voice_key):
        raise engine.ChatterboxError("Не загружается LlamaModel.", detail="FULL-TRACEBACK-TEXT")

    job.start_tracks([("en", "voice", build_items, load)])
    deadline = time.time() + 20
    while job.running() and time.time() < deadline:
        time.sleep(0.05)
    assert job.snapshot()["state"] == "error"
    assert journal[0][0] == "Chatterbox"
    assert journal[0][1].startswith("Ошибка локальной озвучки:")
    assert journal[0][2] == "FULL-TRACEBACK-TEXT"


def test_a_crash_with_code_minus_nine_says_it_was_probably_memory():
    fake = engine.ChatterboxWorker.__new__(engine.ChatterboxWorker)  # no child process needed for this check
    fake._proc = types.SimpleNamespace(wait=lambda timeout=None: None, returncode=-9)
    fake._stderr_tail = ["Fetching 6 files: 100%"]
    error = fake._crashed()
    assert "код -9" in str(error) and "оперативной памяти" in str(error)
    assert error.detail == "Fetching 6 files: 100%"
