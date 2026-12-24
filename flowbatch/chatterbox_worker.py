"""Chatterbox child process: loads the model once and writes scenes on request.

Started by flowbatch/chatterbox_engine.py with the venv in <program folder>/tts_local/chatterbox/venv.
Protocol: one JSON object per line on stdin; one JSON reply per line on stdout.
  {"op": "check"}                      -> {"ok": true, "versions": {...}} (imports only, no model)
  {"op": "load"}                       -> {"ok": true, "device": "cuda" | "cpu", "versions": {...}}
  {"op": "prepare_stress"}              -> loads ruaccent (downloads its models once)
  {"op": "synth", "text": "...", "language": "ru", "reference": "path.wav", "path": "out.wav"}
  {"op": "quit"}

Library messages go to stderr, so they never break the protocol.
FLOWBATCH_CHATTERBOX_FAKE=1 replaces the model with silence (used by the tests).
"""

from __future__ import annotations

import importlib
import importlib.metadata
import json
import os
import sys
import traceback
import wave
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Appended, not prepended: the venv's own packages must win over anything else on the path (1.15.52).
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

from flowbatch.chatterbox_profiles import stress_to_accent  # noqa: E402  (standard library only)
from flowbatch.tts_normalizer import normalize_text_for_tts  # noqa: E402

FAKE = os.environ.get("FLOWBATCH_CHATTERBOX_FAKE") == "1"
# Half precision for the speech-token model on NVIDIA: about half the video memory and much faster on a 4 GB card.
# Checked on a GTX 1650 Ti: the sound was accepted. Set FLOWBATCH_CHATTERBOX_HALF=0 to turn it off.
HALF = os.environ.get("FLOWBATCH_CHATTERBOX_HALF", "1") == "1"
# Sampling temperature. 0.6 was chosen by ear over 0.8: steadier voice, less robotic sound.
TEMPERATURE = 0.6
FAKE_RATE = 24000


def _write_silence(path: str, seconds: float) -> None:
    frames = int(seconds * FAKE_RATE)
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(FAKE_RATE)
        wav.writeframes(b"\x00\x00" * frames)


MAX_CHAIN = 6  # how many nested exceptions are reported


def exception_chain(exc: BaseException) -> list[BaseException]:
    """The exception followed by the exceptions it wraps: the explicit `from` cause first, then the implicit context.

    transformers' lazy modules raise ModuleNotFoundError ("Could not import module 'LlamaModel'") `from` the
    real error, so the real reason is only in the chain.
    """
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < MAX_CHAIN:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return chain


def _one_line(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def describe_error(exc: BaseException) -> tuple[str, str]:
    """(short message for the page and the log, full traceback text including every chained exception)."""
    chain = exception_chain(exc)
    message = _one_line(chain[0]).rstrip(".?!")
    for inner in chain[1:]:
        message += f". Причина: {_one_line(inner).rstrip('.?!')}"
    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    versions = next((item.versions for item in chain if getattr(item, "versions", None)), None)
    if versions:
        detail += "Версии пакетов: " + ", ".join(f"{name}={value}" for name, value in versions.items()) + "\n"
    return message, detail


class ImportCheckError(RuntimeError):
    """A package the model needs does not import. The message names the package; the cause follows it."""


# Versions reported with every check, so a broken install can be compared with the pinned set.
VERSION_PACKAGES = ("torch", "torchaudio", "cffi", "soundfile", "transformers", "tokenizers", "safetensors", "numpy", "chatterbox-tts")


def package_versions() -> dict:
    versions = {}
    for name in VERSION_PACKAGES:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = "не установлен"
    return versions


# 1.15.53: a broken audio stack gets an instruction the user can act on (the installer reinstalls cffi and soundfile).
REINSTALL_HINT = (
    " Повреждена установка аудио-зависимостей. Нажмите «Установить Chatterbox» ещё раз "
    "или удалите папку tts_local\\chatterbox\\venv и установите заново."
)
AUDIO_STEP_LABELS = ("cffi (_cffi_backend)", "soundfile")


def check_imports() -> dict:
    """Import, one by one, what the model needs. The first failure names the package and keeps its cause."""
    steps = (
        ("torch", lambda: importlib.import_module("torch")),
        ("torchaudio", lambda: importlib.import_module("torchaudio")),
        ("cffi (_cffi_backend)", lambda: importlib.import_module("_cffi_backend")),
        ("soundfile", lambda: importlib.import_module("soundfile")),
        ("LlamaModel из transformers", lambda: getattr(
            importlib.import_module("transformers.models.llama.modeling_llama"), "LlamaModel")),
        ("chatterbox", lambda: getattr(importlib.import_module("chatterbox.mtl_tts"), "ChatterboxMultilingualTTS")),
    )
    for label, step in steps:
        try:
            step()
        except Exception as exc:
            error = ImportCheckError(f"Не загружается {label}." + (REINSTALL_HINT if label in AUDIO_STEP_LABELS else ""))
            error.versions = package_versions()  # shown in the traceback text, to compare with the pinned set
            raise error from exc
    return package_versions()


class Engine:
    def __init__(self) -> None:
        self.model = None
        self.stresser = None
        self.half = False
        self.versions: dict = {}

    def free_gb(self) -> float | None:
        if FAKE:
            return None
        import torch

        if not torch.cuda.is_available():
            return None
        free, _total = torch.cuda.mem_get_info()
        return round(free / 1024 ** 3, 2)

    def load(self) -> str:
        if FAKE:
            return "fake"
        self.versions = check_imports()  # 1.15.52: explicit import check before anything heavy starts
        import torch
        from chatterbox.mtl_tts import ChatterboxMultilingualTTS

        device = "cuda" if torch.cuda.is_available() else "cpu"
        self.model = ChatterboxMultilingualTTS.from_pretrained(device=device)
        if HALF and device == "cuda":
            self.model.t3.half()
            self.half = True
        return device

    def prepare_stress(self) -> None:
        """Load ruaccent with its full stress dictionary (`accents.json.gz`), homograph resolver, and `ё` restorer."""
        if FAKE or self.stresser is not None:
            return
        from ruaccent import RUAccent

        accent = RUAccent()
        try:
            # v1.16.7: `use_dictionary=True` enables ruaccent's full Russian stress dictionary
            # (`accents.json.gz` + `omographs.json.gz` + `yo_words.json.gz`) so scripts without manual
            # stress marks get exact dictionary stress instead of neural guessing.
            accent.load(omograph_model_size="turbo3.1", use_dictionary=True, tiny_mode=False)
        except Exception:  # noqa: BLE001 - offline cache fallback if full dictionary has not been downloaded yet
            accent.load(omograph_model_size="turbo3.1", use_dictionary=False, tiny_mode=False)
        self.stresser = accent

    def _stress(self, text: str) -> str:
        self.prepare_stress()
        return self.stresser.process_all(text)

    def synth(self, text: str, language: str, reference: str, path: str) -> float:
        text = normalize_text_for_tts(text, language=language)
        if language == "ru" and not FAKE:
            text = stress_to_accent(self._stress(text))
        if FAKE:
            seconds = max(0.5, len(text) * 0.06)
            _write_silence(path, seconds)
            return seconds
        import torch
        import torchaudio as ta

        torch.manual_seed(0)
        if self.half:
            if not reference:
                raise ValueError("Нет эталона голоса.")
            self.model.prepare_conditionals(reference, exaggeration=0.5)
            self.model.conds.t3.to(dtype=torch.float16)
            wav = self.model.generate(
                text, language_id=language, audio_prompt_path=None, cfg_weight=0.5, temperature=TEMPERATURE
            )
        else:
            wav = self.model.generate(
                text,
                language_id=language,
                audio_prompt_path=reference or None,
                cfg_weight=0.5,
                temperature=TEMPERATURE,
            )
        temporary = path + ".part.wav"
        ta.save(temporary, wav.cpu(), self.model.sr)
        os.replace(temporary, path)
        return wav.shape[-1] / self.model.sr


def main() -> int:
    # Keep the real stdout for replies; library prints go to stderr.
    reply_stream = sys.stdout
    sys.stdout = sys.stderr
    try:
        reply_stream.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    engine = Engine()

    def reply(payload: dict) -> None:
        reply_stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
        reply_stream.flush()

    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            reply({"ok": False, "error": "Неожиданный запрос."})
            continue
        op = message.get("op")
        try:
            if op == "quit":
                break
            if op == "check":
                # 1.15.52: import check only, no model: used right after install and before a batch.
                versions = {"fake": True} if FAKE else check_imports()
                reply({"ok": True, "versions": versions})
            elif op == "load":
                device = engine.load()
                reply({"ok": True, "device": device, "free_gb": engine.free_gb(), "versions": engine.versions})
            elif op == "prepare_stress":
                engine.prepare_stress()
                reply({"ok": True})
            elif op == "synth":
                seconds = engine.synth(
                    str(message.get("text") or ""),
                    str(message.get("language") or "en"),
                    str(message.get("reference") or ""),
                    str(message.get("path") or ""),
                )
                reply({"ok": True, "seconds": round(seconds, 3)})
            else:
                reply({"ok": False, "error": "Неизвестная команда."})
        except Exception as exc:  # the page shows the message; the process keeps running
            # 1.15.52: the message names the real cause; the full traceback goes to the error journal.
            message, detail = describe_error(exc)
            reply({"ok": False, "error": message, "detail": detail})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
