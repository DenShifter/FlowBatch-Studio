"""Child process for the Piper voice (old option, kept for the tests; not shown in the app).

Piper calls a native espeak-ng library. On some Windows installs that library exits the whole
process when its data files cannot be read, which used to take the FlowBatch server down with it.
Running the voice here keeps the server alive: the parent sees the process end and shows an error.

Protocol: one JSON object per line on stdin (requests) and stdout (replies).
  {"op": "load", "engine": "piper", "model": path, "config": path}
  {"op": "synth", "text": str, "path": target.wav}   -> {"ok": true, "seconds": float}
  {"op": "quit"}
Anything the native code prints goes to stderr, never into the reply stream.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys
import wave

def _reply_stream():
    # Keep a private copy of the real stdout; native code writing to fd 1 is redirected to stderr.
    stream = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    return stream


def espeak_data_location(package_dir: str, cache_roots: list[str]) -> str:
    """Return a folder espeak-ng can open.

    The native espeak-ng library reads its files through ANSI paths. On Windows a profile folder with
    non-Latin letters (for example a Cyrillic user name) makes it fail with "phontab: No such file".
    Such a folder is copied once to an ASCII location and that copy is used instead.
    """
    source = os.path.join(package_dir, "espeak-ng-data")
    if source.isascii():
        return source
    last_error: Exception | None = None
    for root in cache_roots:
        target = os.path.join(root, "FlowBatchStudio", "espeak-ng-data")
        try:
            if not os.path.isfile(os.path.join(target, "phontab")):
                shutil.copytree(source, target, dirs_exist_ok=True)
            return target
        except OSError as exc:
            last_error = exc
    raise OSError(f"Не удалось скопировать данные espeak-ng в папку без кириллицы: {last_error}")


def _ascii_cache_roots() -> list[str]:
    if sys.platform != "win32":
        return [os.path.join(os.path.expanduser("~"), ".cache")]
    drive = os.environ.get("SystemDrive", "C:")
    return [
        os.environ.get("PROGRAMDATA", drive + "\\ProgramData"),
        os.environ.get("PUBLIC", drive + "\\Users\\Public"),
        drive + "\\",
    ]


def _prepare_espeak_data() -> None:
    """Point espeak-ng at the espeak data shipped inside the installed piper package."""
    spec = importlib.util.find_spec("piper")
    if not (spec and spec.origin):
        return
    package_dir = os.path.dirname(spec.origin)
    location = espeak_data_location(package_dir, _ascii_cache_roots())
    os.environ["ESPEAK_DATA_PATH"] = location
    try:
        from piper import espeakbridge
    except ImportError:
        return
    original_initialize = espeakbridge.initialize

    def initialize(path):
        # piper passes its own package path; swap in the ASCII copy when that path is not ASCII.
        return original_initialize(location if not str(path).isascii() else str(path))

    espeakbridge.initialize = initialize


def _use_utf8_streams() -> None:
    # The parent sends paths as UTF-8. On Windows a child reads stdin in the console code page (cp1251/cp866),
    # which turns "Данил" into "Р”Р°РЅРёР»" and the model file is then "not found".
    for stream in (sys.stdin, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> int:
    _use_utf8_streams()
    reply = _reply_stream()

    def send(payload: dict) -> None:
        reply.write(json.dumps(payload, ensure_ascii=False) + "\n")
        reply.flush()

    voice = None
    engine = "piper"
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            send({"ok": False, "error": "Неверный запрос к локальному голосу."})
            continue
        operation = request.get("op")
        try:
            if operation == "load":
                engine = str(request.get("engine") or "piper")
                if engine == "piper":
                    _prepare_espeak_data()
                    from piper import PiperVoice

                    voice = PiperVoice.load(str(request["model"]), str(request["config"]))
                else:
                    raise RuntimeError("Неизвестный движок локального голоса.")
                send({"ok": True})
            elif operation == "synth":
                if voice is None:
                    raise RuntimeError("Голос не загружен.")
                target = str(request["path"])
                temporary = target + ".tmp.wav"
                with wave.open(temporary, "wb") as wav_file:
                    voice.synthesize_wav(str(request["text"]), wav_file)
                with wave.open(temporary, "rb") as check:
                    frames = check.getnframes()
                    rate = check.getframerate() or 1
                if frames <= 0:
                    os.remove(temporary)
                    raise RuntimeError("Голос не выдал звук для этой сцены.")
                os.replace(temporary, target)
                send({"ok": True, "seconds": frames / rate})
            elif operation == "quit":
                send({"ok": True})
                return 0
            else:
                send({"ok": False, "error": "Неизвестная команда."})
        except Exception as exc:  # report and keep serving; the parent decides what to do
            send({"ok": False, "error": str(exc) or exc.__class__.__name__})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
