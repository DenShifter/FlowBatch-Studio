"""Optional word-level forced alignment for subtitles (MMS_FA from torchaudio).

The model is NOT part of the program download. It is installed only when the user presses the
button in the subtitle settings: the ~1.2 GB checkpoint goes into the storage folder chosen by the
user, and PyTorch (CPU build) is installed on demand.

License: the MMS forced-alignment weights are CC-BY-NC-4.0 (non-commercial use only). The UI shows it.

Accuracy note: the model emits one decision every 20 ms, so word boundaries are placed on that grid
(ASS output is additionally rounded to 10 ms). "Exact to the millisecond" is therefore not a claim
this module can make; it places each word from the text and the real speech, which removes the
drift that proportional timing accumulates over a scene.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
import urllib.request
from pathlib import Path
from typing import Callable, Sequence

MODEL_URL = "https://dl.fbaipublicfiles.com/mms/torchaudio/ctc_alignment_mling_uroman/model.pt"
MODEL_MIN_BYTES = 1_000_000_000  # the checkpoint is about 1.18 GB; anything smaller is a broken download
MODEL_SAMPLE_RATE = 16_000
LICENSE_NOTE = "Веса MMS: лицензия CC-BY-NC-4.0, только некоммерческое использование."
SIZE_NOTE = "Около 1,2 ГБ модели и около 200 МБ PyTorch (CPU). Занимает место в папке хранения."
TORCH_INDEX_URL = "https://download.pytorch.org/whl/cpu"

ProgressCallback = Callable[[str, float], None]

_model_lock = threading.Lock()
_model_cache: dict[str, object] = {}
_install_lock = threading.Lock()
_load_lock = threading.Lock()  # one thread loads the 1.2 GB checkpoint; the rest reuse it


class WordAlignError(RuntimeError):
    """Raised with a Russian, user-facing message."""


def model_file(models_dir: str | Path) -> Path:
    return Path(models_dir) / "mms_fa" / "model.pt"


def _import_status() -> tuple[bool, str]:
    """Check that the packages are installed without importing them (torch is heavy)."""
    import importlib.util

    missing = [name for name in ("torch", "torchaudio", "uroman") if importlib.util.find_spec(name) is None]
    if missing:
        return False, ", ".join(missing)
    return True, ""


def status(models_dir: str | Path) -> dict:
    path = model_file(models_dir)
    model_ready = path.is_file() and path.stat().st_size >= MODEL_MIN_BYTES
    deps_ready, missing = _import_status()
    if model_ready and deps_ready:
        state = "installed"
    elif _install_running():
        state = "downloading"
    else:
        state = "available"
    return {
        "state": state,
        "installed": state == "installed",
        "model_ready": model_ready,
        "deps_ready": deps_ready,
        "missing": missing,
        "license": LICENSE_NOTE,
        "size": SIZE_NOTE,
    }


_install_state: dict[str, object] = {"state": "idle", "error": "", "phase": "", "progress": 0.0}
_state_lock = threading.Lock()


def _install_running() -> bool:
    return _install_state.get("state") == "downloading"


def install_state() -> dict:
    with _state_lock:
        return dict(_install_state)


def start_install(models_dir: str | Path, log: Callable[[str], None] | None = None) -> bool:
    """Start the install in a background thread. Returns False when it is already running."""
    with _state_lock:
        if _install_running():
            return False
        _install_state.update(state="downloading", error="", phase="Подготовка", progress=0.0)

    def progress(phase: str, fraction: float) -> None:
        with _state_lock:
            _install_state.update(phase=phase, progress=round(float(fraction), 3))

    def worker() -> None:
        try:
            install(models_dir, progress)
        except Exception as exc:  # noqa: BLE001 - message is shown to the user
            if log:
                log(f"Выравнивание по тексту не установлено: {exc}")
            return
        if log:
            log("Выравнивание по тексту установлено. Субтитры будут выровнены по речи.")

    threading.Thread(target=worker, name="word-align-install", daemon=True).start()
    return True


def _download(url: str, target: Path, progress: ProgressCallback | None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".part")
    request = urllib.request.Request(url, headers={"User-Agent": "FlowBatchStudio"})
    with urllib.request.urlopen(request, timeout=60) as response, partial.open("wb") as handle:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            handle.write(chunk)
            done += len(chunk)
            if progress and total:
                progress("Скачиваю модель выравнивания", min(0.99, done / total))
    if partial.stat().st_size < MODEL_MIN_BYTES:
        partial.unlink(missing_ok=True)
        raise WordAlignError("Файл модели скачался не полностью. Проверьте интернет и повторите.")
    partial.replace(target)


def _install_torch() -> None:
    """Install PyTorch (CPU build) and the romanizer into the running Python environment."""
    base = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
    try:
        subprocess.run(
            base + ["torch", "torchaudio", "--index-url", TORCH_INDEX_URL],
            check=True, capture_output=True, text=True, timeout=1800,
        )
        subprocess.run(base + ["uroman"], check=True, capture_output=True, text=True, timeout=600)
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or exc.stdout or "").strip().splitlines()[-1:] or [""]
        raise WordAlignError(
            "Не удалось установить PyTorch для выравнивания. Проверьте интернет и место на диске. "
            + tail[0][:300]
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise WordAlignError("Установка PyTorch заняла слишком много времени. Повторите позже.") from exc
    import importlib

    importlib.invalidate_caches()
    register_torch_dlls()


def install(models_dir: str | Path, progress: ProgressCallback | None = None) -> None:
    """Blocking install: PyTorch if needed, then the model file. Run it in a worker thread."""
    with _install_lock:
        with _state_lock:
            _install_state.update(state="downloading", error="")
        try:
            if not _import_status()[0]:
                if progress:
                    progress("Устанавливаю PyTorch (CPU)", 0.0)
                _install_torch()
            if not (model_file(models_dir).is_file() and model_file(models_dir).stat().st_size >= MODEL_MIN_BYTES):
                _download(MODEL_URL, model_file(models_dir), progress)
            if not _import_status()[0]:
                raise WordAlignError("PyTorch установлен, но модуль не импортируется. Перезапустите программу.")
            with _model_lock:
                _model_cache.clear()
            with _state_lock:
                _install_state.update(state="installed", error="", phase="", progress=1.0)
        except Exception as exc:  # noqa: BLE001 - reported to the UI as a message
            with _state_lock:
                _install_state.update(state="error", error=str(exc) or "Не удалось установить выравнивание.")
            raise


def remove(models_dir: str | Path) -> None:
    path = model_file(models_dir).parent
    with _model_lock:
        _model_cache.clear()
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _load_model(models_dir: str | Path):
    key = str(model_file(models_dir))
    with _model_lock:
        if key in _model_cache:
            return _model_cache[key]
    with _load_lock:
        with _model_lock:
            if key in _model_cache:
                return _model_cache[key]
        return _load_model_once(models_dir, key)


def _load_model_once(models_dir: str | Path, key: str):
    if not status(models_dir)["installed"]:
        raise WordAlignError("Выравнивание по тексту не установлено. Нажмите «Установить» в настройках субтитров.")
    register_torch_dlls()
    import torch
    import torchaudio
    from torchaudio.pipelines._wav2vec2 import utils as wutils

    bundle = torchaudio.pipelines.MMS_FA
    # Memory-friendly load: map the checkpoint instead of reading 1.2 GB into RAM first.
    # Uses torchaudio's own helpers; if a future torchaudio drops them, the error says so.
    try:
        state = torch.load(key, mmap=True, weights_only=True, map_location="cpu")
        wutils._remove_aux_axes(state, bundle._remove_aux_axis)
        model = wutils._get_model(bundle._model_type, bundle._params)
        model.load_state_dict(state)
        model = wutils._extend_model(model, normalize_waveform=bundle._normalize_waveform, apply_log_softmax=True)
        model.eval()
    except Exception as exc:  # noqa: BLE001
        raise WordAlignError(
            "Не удалось загрузить модель выравнивания. Версия PyTorch/torchaudio может не подойти. "
            f"Подробности: {str(exc)[:200]}"
        ) from exc
    result = (model, bundle)
    with _model_lock:
        _model_cache[key] = result
    return result



# ---- 1.15.49: pronounceable forms, timing grid and DLL registration -----------------------------

FRAME_STEP = 0.01      # ASS timing grid: every boundary is rounded to 10 ms
MIN_WORD_SEC = 0.03    # a spoken word never shorter than 30 ms
SYMBOL_SEC = 0.05      # a token with no letters (dash, symbol) takes 40–60 ms, never zero
_dll_handles: list = []

_ONES_EN = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
            "fourteen fifteen sixteen seventeen eighteen nineteen").split()
_TENS_EN = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
_ONES_RU = ["ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"]
_TEENS_RU = ["десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать",
             "шестнадцать", "семнадцать", "восемнадцать", "девятнадцать"]
_TENS_RU = [None, None, "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят", "семьдесят",
            "восемьдесят", "девяносто"]
_HUNDREDS_RU = [None, "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот", "семьсот",
                "восемьсот", "девятьсот"]
_CURRENCY = {
    "en": {"$": "dollars", "€": "euros", "£": "pounds", "₴": "hryvnias", "₽": "rubles"},
    "ru": {"$": "долларов", "€": "евро", "£": "фунтов", "₴": "гривен", "₽": "рублей"},
}
_PERCENT = {"en": "percent", "ru": "процентов"}
_POINT = {"en": "point", "ru": "точка"}
_DIGITS = {"en": _ONES_EN, "ru": _ONES_RU}
_NUMBER_TOKEN = re.compile(r"^([$€£₴₽]?)([\d][\d,.]*)(%?)([^\W\d_]*)$")
_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}


def _language_key(language: str | None) -> str:
    # Ukrainian numerals are close to Russian ones for the aligner's purposes; English is the default.
    code = str(language or "en").lower().split("-")[0]
    return "ru" if code in {"ru", "uk"} else "en"


def _ru_plural(count: int, forms: tuple[str, str, str]) -> str:
    if 11 <= count % 100 <= 14:
        return forms[2]
    if count % 10 == 1:
        return forms[0]
    if 2 <= count % 10 <= 4:
        return forms[1]
    return forms[2]


def _ru_below_1000(number: int, feminine: bool = False) -> list[str]:
    words: list[str] = []
    hundreds, rest = divmod(number, 100)
    if hundreds:
        words.append(_HUNDREDS_RU[hundreds])
    tens, ones = divmod(rest, 10)
    if 10 <= rest < 20:
        words.append(_TEENS_RU[rest - 10])
    else:
        if tens >= 2:
            words.append(_TENS_RU[tens])
        if ones:
            if feminine and ones == 1:
                words.append("одна")
            elif feminine and ones == 2:
                words.append("две")
            else:
                words.append(_ONES_RU[ones])
    return words


def _int_words(number: int, language: str) -> list[str]:
    if number < 0:
        number = -number
    if number >= 10 ** 9:  # too long to spell reliably: every digit as its own word
        return [_DIGITS[language][int(digit)] for digit in str(number)]
    if language == "en":
        if number < 20:
            return [_ONES_EN[number]]
        if number < 100:
            tens, ones = divmod(number, 10)
            return [_TENS_EN[tens]] + ([_ONES_EN[ones]] if ones else [])
        if number < 1000:
            hundreds, rest = divmod(number, 100)
            return [_ONES_EN[hundreds], "hundred"] + (_int_words(rest, "en") if rest else [])
        for unit, name in ((10 ** 6, "million"), (1000, "thousand")):
            if number >= unit:
                head, rest = divmod(number, unit)
                return _int_words(head, "en") + [name] + (_int_words(rest, "en") if rest else [])
    if number == 0:
        return ["ноль"]
    words: list[str] = []
    for unit, forms, feminine in ((10 ** 6, ("миллион", "миллиона", "миллионов"), False),
                                  (1000, ("тысяча", "тысячи", "тысяч"), True)):
        if number >= unit:
            head, number = divmod(number, unit)
            words += _ru_below_1000(head, feminine) + [_ru_plural(head, forms)]
    words += _ru_below_1000(number)
    return words


def _number_words(value: str, language: str) -> list[str]:
    if "." in value:
        whole, fraction = value.split(".", 1)
        words = _int_words(int(whole or "0"), language)
        return words + [_POINT[language]] + [_DIGITS[language][int(digit)] for digit in fraction]
    return _int_words(int(value), language)


def _roman_value(token: str) -> int | None:
    if not re.fullmatch(r"[IVXLCDM]{2,}", token):
        return None
    total = 0
    for index, char in enumerate(token):
        value = _ROMAN_VALUES[char]
        nxt = _ROMAN_VALUES[token[index + 1]] if index + 1 < len(token) else 0
        total += -value if value < nxt else value
    return total if total > 0 and _roman_text(total) == token else None


def _roman_text(number: int) -> str:
    table = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"),
             (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]
    out = ""
    for value, symbol in table:
        while number >= value:
            out += symbol
            number -= value
    return out


def speakable(word: str, language: str | None = "en") -> str:
    """Pronounceable form of one token for the aligner (the displayed text is never changed).

    Numbers, decimals, currency, percent and Roman numerals become words. Plain words pass unchanged.
    """
    core = str(word or "")
    lang = _language_key(language)
    match = _NUMBER_TOKEN.match(core)
    if match:
        currency, digits, percent, rest = match.groups()
        if re.fullmatch(r"\d{1,3}(,\d{3})+", digits):
            digits = digits.replace(",", "")
        else:
            digits = digits.replace(",", ".")
        if re.fullmatch(r"\d+(\.\d+)?", digits):
            words = _number_words(digits, lang)
            if currency:
                words.append(_CURRENCY[lang][currency])
            if percent:
                words.append(_PERCENT[lang])
            if rest:
                words.append(rest)
            return " ".join(words)
    roman = _roman_value(core)
    if roman is not None:
        return " ".join(_int_words(roman, lang))
    return core


def _grid(value: float) -> float:
    return round(round(value / FRAME_STEP) * FRAME_STEP, 2)


def register_torch_dlls() -> list[str]:
    """Windows: make torch/lib visible to this process. Python 3.8+ no longer searches PATH for DLLs."""
    if os.name != "nt" or not hasattr(os, "add_dll_directory"):
        return []
    import importlib
    import importlib.util

    spec = importlib.util.find_spec("torch")
    if spec is None or not spec.origin:
        return []
    library = Path(spec.origin).parent / "lib"
    if not library.is_dir():
        return []
    _dll_handles.append(os.add_dll_directory(str(library)))  # keep the handle alive
    importlib.invalidate_caches()
    return [str(library)]


_NON_LATIN_OR_OTHER = re.compile(r"[^a-z]+")


def romanize_word(word: str, romanizer) -> str:
    """Return a lowercase a–z form of a word; empty when the word has no pronounceable letters."""
    text = unicodedata.normalize("NFKD", word)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    if re.search(r"[^\x00-\x7f]", text):
        try:
            text = romanizer.romanize_string(text)
        except Exception:  # noqa: BLE001 - keep the plain letters if uroman fails on one word
            pass
    return _NON_LATIN_OR_OTHER.sub("", text.lower())


_romanizer_cache: list[object] = []


def _romanizer():
    if not _romanizer_cache:
        from uroman import Uroman

        _romanizer_cache.append(Uroman())
    return _romanizer_cache[0]


def decode_audio(ffmpeg: str | Path, audio_path: str | Path) -> "object":
    """Decode any audio file to mono float32 at 16 kHz with FFmpeg (no torchcodec needed)."""
    import numpy as np

    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    try:
        completed = subprocess.run(
            [
                str(ffmpeg), "-hide_banner", "-loglevel", "error", "-i", str(audio_path),
                "-ac", "1", "-ar", str(MODEL_SAMPLE_RATE), "-f", "f32le", "-",
            ],
            capture_output=True, timeout=300, creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WordAlignError("Не удалось прочитать аудио сцены для выравнивания.") from exc
    if completed.returncode != 0 or not completed.stdout:
        raise WordAlignError("FFmpeg не смог прочитать аудио сцены для выравнивания.")
    return np.frombuffer(completed.stdout, dtype=np.float32).copy()


def align_words(
    models_dir: str | Path,
    audio,
    words: Sequence[str],
    duration: float | None = None,
    language: str | None = "en",
) -> list[tuple[float, float]]:
    """Return (start, end) seconds for each word in `words`, from the start of `audio`.

    `audio` is a float32 mono numpy array at 16 kHz. Words with no pronounceable letters
    (symbols, dashes) get a short 50 ms span after the previous word (see finalize_spans).
    """
    import numpy as np

    samples_check = np.asarray(audio, dtype=np.float32).reshape(-1)  # checked before the model loads
    if samples_check.size < MODEL_SAMPLE_RATE // 10:
        raise WordAlignError("Аудио сцены слишком короткое для выравнивания.")
    if float(np.max(np.abs(samples_check))) < 1e-4:  # digital silence: nothing to align against
        raise WordAlignError("В аудио сцены нет речи: выравнивание пропущено, тайминг по паузам.")

    import torch

    model, bundle = _load_model(models_dir)
    romanizer = _romanizer()
    cleaned = [romanize_word(speakable(word, language), romanizer) for word in words]
    usable = [index for index, text in enumerate(cleaned) if text]
    if not usable:
        raise WordAlignError("В тексте сцены нет слов, которые можно выровнять.")

    samples = np.asarray(audio, dtype=np.float32).reshape(-1)
    waveform = torch.from_numpy(samples).unsqueeze(0)

    tokenizer = bundle.get_tokenizer()
    aligner = bundle.get_aligner()
    with torch.inference_mode():
        emission, _ = model(waveform)
        tokens = tokenizer([cleaned[index] for index in usable])
        try:
            spans = aligner(emission[0], tokens)
        except RuntimeError as exc:
            raise WordAlignError(
                "Аудио слишком короткое для текста сцены: выравнивание не сошлось."
            ) from exc

    frames = emission.shape[1]
    seconds_per_frame = samples.size / frames / MODEL_SAMPLE_RATE
    limit = float(duration) if duration is not None else samples.size / MODEL_SAMPLE_RATE

    result: list[tuple[float, float] | None] = [None] * len(words)
    for index, word_spans in zip(usable, spans):
        start = word_spans[0].start * seconds_per_frame
        end = word_spans[-1].end * seconds_per_frame
        result[index] = (start, end)
    return finalize_spans(result, limit)


def finalize_spans(
    spans: Sequence[tuple[float, float] | None], limit: float
) -> list[tuple[float, float]]:
    """Make word spans a valid caption timeline inside [0, limit].

    1. Round every boundary to the 10 ms ASS grid.
    2. Keep the timeline monotonic: a word never starts before the previous one ends.
    3. Give each spoken word at least MIN_WORD_SEC; a token with no span (symbol, dash) gets SYMBOL_SEC
       right after the previous word instead of a zero-length span.
    4. Walk back from the end so no word runs past the scene (the last word cannot leave the audio).
    """
    limit = max(0.0, float(limit))
    rounded: list[tuple[float, float] | None] = []
    for span in spans:
        if span is None:
            rounded.append(None)
            continue
        start = _grid(min(limit, max(0.0, float(span[0]))))
        end = _grid(min(limit, max(0.0, float(span[1]))))
        rounded.append((start, end))

    output: list[list[float]] = []
    previous_end = 0.0
    for span in rounded:
        if span is None:
            start = previous_end
            end = min(limit, _grid(start + SYMBOL_SEC))
        else:
            start = max(span[0], previous_end)
            end = max(span[1], start)
            if end - start < MIN_WORD_SEC:
                end = _grid(start + MIN_WORD_SEC)
        output.append([start, end])
        previous_end = end

    for index in range(len(output) - 1, -1, -1):
        start, end = output[index]
        ceiling = output[index + 1][0] if index + 1 < len(output) else limit
        end = min(end, limit, ceiling)
        start = min(start, end)
        output[index] = [start, end]
    return [(float(start), float(end)) for start, end in output]


def align_scene(
    ffmpeg: str | Path,
    models_dir: str | Path,
    audio_path: str | Path,
    text: str,
    duration: float | None = None,
    language: str | None = "en",
) -> list[tuple[float, float]]:
    """Convenience wrapper: decode the scene audio and align the narration text."""
    words = re.sub(r"\s+", " ", str(text or "")).strip().split(" ")
    words = [word for word in words if word]
    if not words:
        return []
    audio = decode_audio(ffmpeg, audio_path)
    return align_words(models_dir, audio, words, duration, language)
