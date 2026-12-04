"""Test-only: the local voice-over engine writes into a temporary folder, never into the program folder."""
import os
import tempfile

import pytest

os.environ.setdefault("FLOWBATCH_TTS_DIR", tempfile.mkdtemp(prefix="flowbatch-tts-tests-"))


@pytest.fixture(autouse=True)
def _tts_in_its_own_folder(tmp_path, monkeypatch):
    from flowbatch import chatterbox_engine as engine

    root = tmp_path / "tts_local"
    monkeypatch.setattr(engine, "ENGINE_ROOT", root)
    monkeypatch.setattr(engine, "ENGINE_DIR", root / "chatterbox")
    monkeypatch.setattr(engine, "MODEL_CACHE", root / "huggingface")
