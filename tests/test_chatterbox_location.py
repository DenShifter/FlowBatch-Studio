"""Where the local voice-over lives (1.15.45): the program folder, moved once from the old places."""
import shutil
import tempfile
from pathlib import Path

from flowbatch import chatterbox_engine as engine
from flowbatch.web_server import WebState


def _point_engine_at(tmp: Path):
    saved = (engine.ENGINE_ROOT, engine.ENGINE_DIR, engine.MODEL_CACHE)
    engine.ENGINE_ROOT = tmp / "program" / "tts_local"
    engine.ENGINE_DIR = engine.ENGINE_ROOT / "chatterbox"
    engine.MODEL_CACHE = engine.ENGINE_ROOT / "huggingface"
    return saved


def test_migration_moves_the_old_engine_and_profiles_once():
    tmp = Path(tempfile.mkdtemp())
    saved = _point_engine_at(tmp)
    try:
        old = tmp / "data" / "tts_local" / "chatterbox"
        (old / "profiles" / "p1").mkdir(parents=True)
        (old / "profiles" / "p1" / "profile.json").write_text("{}", encoding="utf-8")
        assert engine.migrate_from_workspace(tmp / "data", old_hub=tmp / "nohub") == ["chatterbox"]
        assert (engine.ENGINE_DIR / "profiles" / "p1" / "profile.json").is_file()
        assert not old.exists()
        assert engine.migrate_from_workspace(tmp / "data", old_hub=tmp / "nohub") == []  # second start: nothing
    finally:
        engine.ENGINE_ROOT, engine.ENGINE_DIR, engine.MODEL_CACHE = saved
        shutil.rmtree(tmp, ignore_errors=True)


def test_chatterbox_models_move_from_the_user_cache_but_other_models_stay():
    tmp = Path(tempfile.mkdtemp())
    saved = _point_engine_at(tmp)
    try:
        hub = tmp / "home" / ".cache" / "huggingface" / "hub"
        (hub / "models--ResembleAI--chatterbox" / "snapshots").mkdir(parents=True)
        (hub / "models--other--model").mkdir(parents=True)
        moved = engine.migrate_from_workspace(tmp / "data", old_hub=hub)
        assert moved == ["models--ResembleAI--chatterbox"]
        assert (engine.MODEL_CACHE / "hub" / "models--ResembleAI--chatterbox" / "snapshots").is_dir()
        assert (hub / "models--other--model").is_dir()
    finally:
        engine.ENGINE_ROOT, engine.ENGINE_DIR, engine.MODEL_CACHE = saved
        shutil.rmtree(tmp, ignore_errors=True)


def test_web_state_keeps_the_voice_profiles_in_the_program_folder():
    tmp = Path(tempfile.mkdtemp())
    try:
        state = WebState(tmp / "workspace")
        assert state.local_tts_dir() == engine.ENGINE_ROOT
        assert state.chatterbox_store().profiles_dir == engine.ENGINE_DIR / "profiles"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
