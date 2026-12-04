from __future__ import annotations

import re
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from .models import SceneSpec

_TIME = r"\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d+)?"
_TIME_RANGE_RE = re.compile(rf"(?P<start>{_TIME})\s*[–—-]\s*(?P<end>{_TIME})")
_SCENE_RE = re.compile(
    r"^\s*(?:SCENE|СЦЕНА)\s+(?P<n>\d{1,6})(?:\s*(?:\||[—–:-])\s*(?P<rest>.*))?\s*$",
    re.I,
)
_NUMBERED_RE = re.compile(r"^\s*(?P<n>\d{1,6})\s*[.)]\s*(?P<rest>.*)$")
_FILE_TIMING_RE = re.compile(
    rf"^\s*(?P<file>[^|]+?)\s*\|\s*(?P<range>{_TIME}\s*[–—-]\s*{_TIME})\s*(?:\|\s*(?P<tail>.*))?$",
    re.I,
)
_SIMPLE_DURATION_RE = re.compile(
    r"^\s*(?:кадр\s*)?(?P<n>\d{1,6})(?:\.[a-z0-9]+)?\s*(?:[-–—:=;,|\t ]+)\s*"
    r"(?P<duration>\d+(?:[.,]\d+)?)\s*(?:сек(?:унд[аы]?)?|seconds?|sec|s)?\s*$",
    re.I,
)
_DURATION_RE = re.compile(r"(?P<duration>\d+(?:[.,]\d+)?)\s*(?:сек(?:унд[аы]?)?|seconds?|sec|s)\b", re.I)
_NARRATION_RE = re.compile(
    r"narration\s+(?:fragment|excerpt)(?:\s+text)?\b[\s\S]{0,100}?[“\"](?P<text>[^”\"]{1,1500})[”\"]",
    re.I,
)
_NARRATION_FALLBACK_RE = re.compile(
    r"(?:narration|voiceover|озвучк[аи])\s*(?:excerpt|fragment|текст)?\s*[:—-]\s*[“\"](?P<text>[^”\"]{1,1500})[”\"]",
    re.I,
)
_NARRATION_LABEL_RE = re.compile(
    r"^\s*(?:narration|voice[- ]?over|озвучка)(?:\s+(?:excerpt|fragment|text))?(?:\s*\([^)]*\))?\s*[:：—-]\s*(?P<text>.*?)\s*$",
    re.I,
)
_NARRATION_BLOCK_END_RE = re.compile(
    r"^\s*(?:"
    r"(?:image|visual)\s+prompt|prompt(?:\s+(?:for\s+)?(?:image|photo))?|промпт(?:\s+(?:для\s+)?(?:изображени[яе]|фото))?|"
    r"описание изображения|visual description|монтаж|editing(?:\s+notes?)?|"
    r"текст на экране|on[- ]screen text|screen text|"
    r"narration|voice[- ]?over|озвучка|scene|сцена|"
    r"music|sound(?:\s+effects?)?|sfx"
    r")\b(?:\s*\([^)]*\))?(?:\s*[-—–]\s*(?:english|en|английский|англ\.?)\s*)?\s*[:：—-]",
    re.I,
)


@dataclass(slots=True)
class _Header:
    number: int
    start_sec: float | None = None
    end_sec: float | None = None
    duration_sec: float | None = None
    body_prefix: str = ""


def decode_master_text(data: bytes) -> str:
    """Decode UTF-8/UTF-16 text and common Windows Cyrillic TXT exports."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16").replace("\x00", "")
    for encoding in ("utf-8-sig", "cp1251", "cp1252"):
        try:
            return data.decode(encoding).replace("\x00", "")
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace").replace("\x00", "")


def extract_docx_text(data: bytes) -> str:
    """Extract document paragraphs (including table cells) from an OOXML DOCX."""
    if len(data) > 30 * 1024 * 1024:
        raise ValueError("DOCX мастер-промпт превышает лимит 30 МБ.")
    try:
        with zipfile.ZipFile(BytesIO(data)) as document:
            info = document.getinfo("word/document.xml")
            if info.file_size > 50 * 1024 * 1024:
                raise ValueError("DOCX содержит слишком большой document.xml.")
            xml_data = document.read("word/document.xml")
    except (KeyError, zipfile.BadZipFile, OSError) as exc:
        raise ValueError("Не удалось прочитать DOCX. Нужен обычный файл Word .docx.") from exc
    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError as exc:
        raise ValueError("В DOCX повреждена структура документа.") from exc

    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs: list[str] = []
    for paragraph in root.iter(f"{namespace}p"):
        parts: list[str] = []
        for node in paragraph.iter():
            if node.tag == f"{namespace}t":
                parts.append(node.text or "")
            elif node.tag == f"{namespace}tab":
                parts.append("\t")
            elif node.tag in {f"{namespace}br", f"{namespace}cr"}:
                parts.append("\n")
        paragraphs.append("".join(parts).strip())
    text = "\n".join(paragraphs).strip()
    if not text:
        raise ValueError("В DOCX не найден текст мастер-промпта.")
    return text


def parse_timestamp(value: str) -> float:
    """Parse HH:MM:SS, MM:SS, or a decimal number of seconds."""
    value = value.strip().replace(",", ".")
    parts = value.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"Некорректный таймкод: {value!r}") from exc
    if len(nums) == 1:
        return nums[0]
    if len(nums) == 2:
        minutes, seconds = nums
        if seconds >= 60:
            raise ValueError(f"В таймкоде секунды должны быть меньше 60: {value!r}")
        return minutes * 60 + seconds
    if len(nums) == 3:
        hours, minutes, seconds = nums
        if minutes >= 60 or seconds >= 60:
            raise ValueError(f"Некорректные минуты/секунды в таймкоде: {value!r}")
        return hours * 3600 + minutes * 60 + seconds
    raise ValueError(f"Неподдерживаемый таймкод: {value!r}")


def _number_from_filename(text: str) -> int | None:
    match = re.search(r"(?:scene|сцена)[_\s-]*0*(\d{1,6})", text, re.I)
    if not match:
        match = re.search(r"(?:^|\D)(\d{1,6})(?:\D|$)", text)
    return int(match.group(1)) if match else None


def _duration_from_tail(tail: str) -> float | None:
    if not tail:
        return None
    match = _DURATION_RE.search(tail)
    if match:
        return float(match.group("duration").replace(",", "."))
    # Flow storyboards often omit the unit in the third pipe-delimited field.
    first = tail.split("|", 1)[0].strip()
    if re.fullmatch(r"\d+(?:[.,]\d+)?", first):
        return float(first.replace(",", "."))
    return None


def _parse_header(line: str) -> _Header | None:
    scene_match = _SCENE_RE.match(line)
    numbered_match = _NUMBERED_RE.match(line)
    explicit_number: int | None = None
    rest = ""

    if scene_match:
        explicit_number = int(scene_match.group("n"))
        rest = scene_match.group("rest") or ""
    elif numbered_match:
        explicit_number = int(numbered_match.group("n"))
        rest = numbered_match.group("rest") or ""
    else:
        # Also accept "scene_001.png | 00:00–00:07 | 7 sec" without a leading list number.
        file_match = _FILE_TIMING_RE.match(line)
        if file_match:
            explicit_number = _number_from_filename(file_match.group("file"))
            if explicit_number is None:
                return None
            rest = line
        else:
            simple = _SIMPLE_DURATION_RE.match(line)
            if simple:
                return _Header(
                    number=int(simple.group("n")),
                    duration_sec=float(simple.group("duration").replace(",", ".")),
                )
            return None

    # A time range may be in the remainder of a scene header or in a filename/timing row.
    range_match = _TIME_RANGE_RE.search(rest)
    if range_match:
        start_sec = parse_timestamp(range_match.group("start"))
        end_sec = parse_timestamp(range_match.group("end"))
        if end_sec < start_sec:
            raise ValueError(f"В строке тайминга конец раньше начала: {line.strip()}")
        after_range = rest[range_match.end():].lstrip(" |\t")
        reported = _duration_from_tail(after_range)
        if reported is None and "|" in rest:
            reported = _duration_from_tail(rest.split("|", 2)[-1])
        return _Header(
            number=explicit_number,
            start_sec=start_sec,
            end_sec=end_sec,
            duration_sec=reported if reported is not None else end_sec - start_sec,
        )

    # A numbered row such as "001 — 7 sec" uses a duration from zero-based accumulation.
    simple = _SIMPLE_DURATION_RE.match(line)
    if simple:
        return _Header(
            number=int(simple.group("n")),
            duration_sec=float(simple.group("duration").replace(",", ".")),
        )
    return None


def extract_narration(text: str) -> str:
    """Extract narration from inline or multi-line production-package labels.

    Both ``Озвучка (EN): words here`` and the common heading/body form
    ``Озвучка (EN):\\nwords on the following lines`` are supported. Collection
    stops at the next known scene-section heading so visual prompts and editing
    notes can never leak into TTS.
    """
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").splitlines()
    for index, line in enumerate(lines):
        labeled = _NARRATION_LABEL_RE.match(line)
        if not labeled:
            continue
        parts = [labeled.group("text").strip()] if labeled.group("text").strip() else []
        for candidate in lines[index + 1:]:
            stripped = candidate.strip()
            if _NARRATION_BLOCK_END_RE.match(candidate):
                break
            if not stripped:
                continue
            parts.append(stripped)
        value = re.sub(r"\s+", " ", " ".join(parts)).strip().strip("“”\"'«»")
        if value:
            return value

    match = _NARRATION_RE.search(text) or _NARRATION_FALLBACK_RE.search(text)
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group("text")).strip().strip("“”\"'«»")


def parse_master_prompt(text: str) -> list[SceneSpec]:
    """Parse the scene headers used by FlowBatch and keep each scene's prompt body.

    Supported examples:
      SCENE 001 | 00:00–00:07 | 7 seconds
      1. scene_001.png | 00:00–00:07 | 7 sec
      001 — 7 sec
    """
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    headers: list[tuple[int, _Header]] = []
    for index, line in enumerate(lines):
        try:
            header = _parse_header(line)
        except ValueError as exc:
            raise ValueError(f"Строка {index + 1}: {exc}") from exc
        if header is not None:
            headers.append((index, header))

    if not headers:
        stripped = normalized.strip()
        if not stripped:
            return []
        # A free-form prompt remains usable for a one-scene project; a duration is required
        # later before rendering, so the user gets an actionable validation message.
        return [SceneSpec(number=1, prompt=stripped, source_line=1)]

    scenes: list[SceneSpec] = []
    for item_index, (line_index, header) in enumerate(headers):
        end_index = headers[item_index + 1][0] if item_index + 1 < len(headers) else len(lines)
        body = "\n".join(lines[line_index + 1:end_index]).strip()
        if header.body_prefix:
            body = (header.body_prefix + "\n" + body).strip()
        if not body:
            # If the header itself contains additional text after the timing fields,
            # keep that tail as the prompt rather than silently losing it.
            raw = lines[line_index]
            parts = raw.split("|")
            if len(parts) > 3:
                body = " | ".join(parts[3:]).strip()
        effective_duration = header.duration_sec
        warnings: list[str] = []
        if header.start_sec is not None and header.end_sec is not None:
            range_duration = header.end_sec - header.start_sec
            if range_duration <= 0:
                warnings.append("Таймкод сцены имеет нулевую длительность; уточните конец перед рендером.")
            if effective_duration is not None and abs(effective_duration - range_duration) > 0.05:
                warnings.append(
                    f"В строке указано {effective_duration:g} с, но по таймкодам выходит {range_duration:g} с; использованы таймкоды."
                )
            effective_duration = range_duration
        scenes.append(
            SceneSpec(
                number=header.number,
                prompt=body,
                start_sec=header.start_sec,
                end_sec=header.end_sec,
                duration_sec=effective_duration,
                narration=extract_narration(body),
                source_line=line_index + 1,
                warnings=warnings,
            )
        )

    scenes.sort(key=lambda scene: scene.number)
    seen: set[int] = set()
    for scene in scenes:
        if scene.number in seen:
            raise ValueError(f"Номер сцены {scene.number} встречается больше одного раза.")
        seen.add(scene.number)
    return scenes


def load_master_prompt(path: str | Path) -> tuple[str, list[SceneSpec]]:
    file_path = Path(path)
    data = file_path.read_bytes()
    if file_path.suffix.lower() == ".docx":
        text = extract_docx_text(data)
    else:
        text = decode_master_text(data)
    return text, parse_master_prompt(text)
