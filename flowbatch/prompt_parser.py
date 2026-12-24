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
    r"^\s*(?:narration|voice[- ]?over|озвучка|озвучення|диктор(?:ський\s+текст)?|spreker|verteller|sprecher(?:text)?)"
    r"(?:\s+(?:excerpt|fragment|text|текст))?"
    r"(?:\s*\((?P<lang>[^)]*)\))?\s*[:：—-]\s*(?P<text>.*?)\s*$",
    re.I,
)
_FULL_NARRATION_LANG_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ru",
        re.compile(
            r"^\s*(?:#{1,6}\s*)?(?:\*{1,2})?(?:\d{1,2}\s*[.)]\s*)?"
            r"(?:полный\s+русский\s+текст\s+озвучки|full\s+russian\s+(?:voice[- ]?over|narration)(?:\s+text)?)\b.*$",
            re.I,
        ),
    ),
    (
        "nl",
        re.compile(
            r"^\s*(?:#{1,6}\s*)?(?:\*{1,2})?(?:\d{1,2}\s*[.)]\s*)?"
            r"(?:полный\s+(?:нидерландский|голландский)\s+текст\s+озвучки|"
            r"volledige\s+nederlandse\s+(?:voice[- ]?over|inspreektekst|tekst)|"
            r"full\s+dutch\s+(?:voice[- ]?over|narration)(?:\s+text)?)\b.*$",
            re.I,
        ),
    ),
    (
        "de",
        re.compile(
            r"^\s*(?:#{1,6}\s*)?(?:\*{1,2})?(?:\d{1,2}\s*[.)]\s*)?"
            r"(?:полный\s+немецкий\s+текст\s+озвучки|"
            r"vollst[aä]ndiger\s+deutscher\s+(?:sprechertext|voice[- ]?over(?:-text)?|text)|"
            r"full\s+german\s+(?:voice[- ]?over|narration)(?:\s+text)?)\b.*$",
            re.I,
        ),
    ),
    (
        "uk",
        re.compile(
            r"^\s*(?:#{1,6}\s*)?(?:\*{1,2})?(?:\d{1,2}\s*[.)]\s*)?"
            r"(?:полный\s+украинский\s+текст\s+озвучки|"
            r"повний\s+український\s+текст\s+(?:озвучення|озвучки|диктора)|"
            r"full\s+ukrainian\s+(?:voice[- ]?over|narration)(?:\s+text)?)\b.*$",
            re.I,
        ),
    ),
)
_NARRATION_BLOCK_END_RE = re.compile(
    r"^\s*(?:"
    r"(?:image|visual)\s+prompt|prompt(?:\s+(?:for\s+)?(?:image|photo))?|промпт(?:\s+(?:для\s+)?(?:изображени[яе]|фото|зображення))?|"
    r"описание изображения|опис зображення|visual description|монтаж|editing(?:\s+notes?)?|"
    r"текст на экране|текст на екрані|on[- ]screen text|screen text|"
    r"narration|voice[- ]?over|озвучка|озвучення|диктор(?:ський\s+текст)?|spreker|verteller|sprecher(?:text)?|scene|сцена|"
    r"music|sound(?:\s+effects?)?|sfx"
    r")\b(?:\s*\([^)]*\))?(?:\s*[-—–]\s*(?:english|en|английский|англ\.?|russian|ru|русский|рус\.?|ukrainian|uk|ua|украинский|українська|укр\.?|dutch|nl|nederlands|нидерландский|german|de|deutsch|немецкий)\s*)?\s*[:：—-]|"
    r"\s*(?:#{1,6}\s*)?\d{1,2}\.\s+(?:полный\s+(?:русский|украинский|нидерландский|голландский|немецкий)\s+текст\s+озвучки|повний\s+український\s+текст\s+(?:озвучення|озвучки)|расч[её]т\s+хронометража|розрахунок\s+хронометражу|последовательный\s+список\s+промптов|инструкци(?:я|и)\s+по\s+(?:генерации|монтажу)|финальный\s+контроль\s+качества|итоговые\b)",
    re.I,
)
_FULL_RU_SECTION_HEADER_RE = _FULL_NARRATION_LANG_PATTERNS[0][1]
_NEXT_MAJOR_SECTION_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\*{1,2})?(?:\d{1,2}\s*[.)]\s+)?"
    r"(?:расч[её]т\s+хронометража|розрахунок\s+хронометражу|последовательный\s+список\s+промптов|"
    r"инструкци(?:я|и)\s+по\s+(?:генерации|монтажу)|финальный\s+контроль\s+качества|"
    r"итоговые\b|полный\s+(?:английский|english|русский|украинский|нидерландский|голландский|немецкий)\s+текст\b|"
    r"повний\s+український\s+текст\b|"
    r"volledige\s+nederlandse\b|vollst[aä]ndiger\s+deutscher\b|full\s+(?:russian|ukrainian|dutch|german|english)\s+(?:voice[- ]?over|narration)\b)|"
    r"^\s*(?:#{1,6}\s*)?(?:\*{1,2})?\d{1,2}\s*[.)]\s+[A-ZА-ЯЁЄІЇҐÄÖÜß\s]{6,}",
    re.I,
)
_CHARACTER_BIBLE_HEADER_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\*{1,2})?(?:\d{1,2}\s*[.)]\s*)?"
    r"(?:character\s+design\s+bible|character\s+bible|библия\s+(?:дизайна\s+)?персонаж(?:а|ей)|дизайн\s+персонаж(?:а|ей))\b.*$",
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


def _normalize_label_lang(raw_lang: str | None) -> str:
    tag = (raw_lang or "").strip().casefold()
    if re.search(r"\b(?:nl|nld|dut|dutch|nederlands|нидерланд(?:ский)?|голланд(?:ский)?)\b", tag):
        return "nl"
    if re.search(r"\b(?:de|deu|ger|german|deutsch|немец(?:кий)?|нем\.?)\b", tag):
        return "de"
    if re.search(r"\b(?:ru|rus|russian|рус(?:ский)?)\b", tag):
        return "ru"
    if re.search(r"\b(?:en|eng|english|англ(?:ийский)?)\b", tag):
        return "en"
    if re.search(r"\b(?:uk|ua|ukr|ukrainian|укр(?:аїнськ\w*|аинский)?)\b", tag):
        return "uk"
    if re.search(r"\b(?:fr|fra|fre|french|français|francais|франц(?:узский)?)\b", tag):
        return "fr"
    if re.search(r"\b(?:es|spa|spanish|español|espanol|исп(?:анский)?)\b", tag):
        return "es"
    if re.search(r"\b(?:it|ita|italian|italiano|итал(?:ьянский)?)\b", tag):
        return "it"
    if re.search(r"\b(?:pt|por|portuguese|português|portugues|порт(?:угальский)?)\b", tag):
        return "pt"
    if re.search(r"\b(?:pl|pol|polish|polski|польск(?:ий)?)\b", tag):
        return "pl"
    return ""


def _matches_any_full_narration_header(line: str) -> str | None:
    for code, pattern in _FULL_NARRATION_LANG_PATTERNS:
        if pattern.match(line):
            return code
    return None


def extract_narrations_by_language(text: str) -> dict[str, str]:
    """Extract tagged (`Озвучка (EN):`, `Озвучка (RU):`, `Озвучка (NL):`, `Озвучка (DE):`, `Voiceover (NL/DE):`)
    and untagged narration blocks from a scene."""
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").splitlines()
    found: dict[str, str] = {}
    for index, line in enumerate(lines):
        labeled = _NARRATION_LABEL_RE.match(line)
        if not labeled:
            continue
        lang_key = _normalize_label_lang(labeled.group("lang")) or "default"
        parts = [labeled.group("text").strip()] if labeled.group("text").strip() else []
        for candidate in lines[index + 1:]:
            stripped = candidate.strip()
            if _NARRATION_BLOCK_END_RE.match(candidate) or _matches_any_full_narration_header(candidate):
                break
            if not stripped:
                continue
            parts.append(stripped)
        value = re.sub(r"\s+", " ", " ".join(parts)).strip().strip("“”\"'«»")
        if value and lang_key not in found:
            found[lang_key] = value

    if not found:
        match = _NARRATION_RE.search(text) or _NARRATION_FALLBACK_RE.search(text)
        if match:
            val = re.sub(r"\s+", " ", match.group("text")).strip().strip("“”\"'«»")
            if val:
                found["default"] = val
    return found


def extract_narration(text: str, *, language: str | None = None) -> str:
    """Extract narration from inline or multi-line production-package labels.

    Supports ``Озвучка (EN/RU/NL/DE):``, ``Voiceover (NL/DE):``, and multi-line forms.
    When an explicit ``language`` is requested (``"ru"``, ``"nl"``, ``"de"``, etc.), returns
    only that explicit language block; otherwise prefers EN/untagged narration and falls back
    to native RU/NL/DE when the script is non-English-only.
    """
    blocks = extract_narrations_by_language(text)
    if language:
        code = str(language).strip().lower()
        if code == "en":
            return blocks.get("en") or blocks.get("default", "")
        return blocks.get(code, "")
    for key in ("en", "default", "ru", "nl", "de", "uk", "fr", "es", "it", "pt", "pl"):
        if blocks.get(key):
            return blocks[key]
    return ""


def extract_full_narration_block(text: str, language: str = "ru") -> tuple[str, dict[int, str]]:
    """Extract a trailing summary narration section for `language` (`ru`, `nl`, or `de`), e.g.:
      - `5. ПОЛНЫЙ РУССКИЙ ТЕКСТ ОЗВУЧКИ`
      - `5. ПОЛНЫЙ НИДЕРЛАНДСКИЙ ТЕКСТ ОЗВУЧКИ` / `VOLLEDIGE NEDERLANDSE VOICE-OVER`
      - `5. ПОЛНЫЙ НЕМЕЦКИЙ ТЕКСТ ОЗВУЧКИ` / `VOLLSTÄNDIGER DEUTSCHER SPRECHERTEXT`
    Returns `(raw_full_text, scene_number_map)`.
    """
    code = str(language or "ru").strip().lower()
    header_re = next((pat for c, pat in _FULL_NARRATION_LANG_PATTERNS if c == code), None)
    if header_re is None:
        return "", {}

    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if header_re.match(line):
            start_idx = idx + 1
            break
    if start_idx is None:
        return "", {}

    collected: list[str] = []
    for line in lines[start_idx:]:
        other_lang = _matches_any_full_narration_header(line)
        if (other_lang and other_lang != code) or _NEXT_MAJOR_SECTION_RE.match(line):
            break
        if re.match(r"^\s*[-=_]{8,}\s*$", line):
            continue
        collected.append(line)

    raw_block = "\n".join(collected).strip()
    if not raw_block:
        return "", {}

    numbered_map: dict[int, list[str]] = {}
    current_num: int | None = None
    scene_marker_re = re.compile(
        r"^\s*(?:\[\s*)?(?:сцена|scene|szene|sc[eè]ne|кадр)?\s*#?\s*0*(?P<n>\d{1,6})\s*(?:\]|\)|\.|:|—|–|-)\s*(?P<rest>.*)$",
        re.I,
    )
    for line in collected:
        stripped = line.strip()
        if not stripped:
            continue
        m = scene_marker_re.match(stripped)
        if m and (m.group("rest") or re.match(r"^\s*\[?\s*(?:сцена|scene|szene|sc[eè]ne)\b", stripped, re.I)):
            current_num = int(m.group("n"))
            rest = m.group("rest").strip().strip("“”\"'«»")
            numbered_map.setdefault(current_num, [])
            if rest:
                numbered_map[current_num].append(rest)
        elif current_num is not None:
            numbered_map[current_num].append(stripped.strip("“”\"'«»"))

    resolved_numbered = {
        num: re.sub(r"\s+", " ", " ".join(parts)).strip()
        for num, parts in numbered_map.items()
        if " ".join(parts).strip()
    }
    return raw_block, resolved_numbered


def extract_full_russian_narration_block(text: str) -> tuple[str, dict[int, str]]:
    """Backward-compatible wrapper for `extract_full_narration_block(text, 'ru')`."""
    return extract_full_narration_block(text, "ru")


def extract_character_design_bible_prompt(text: str) -> str:
    """Extract an English character portrait / reference prompt from a `CHARACTER DESIGN BIBLE` section if present."""
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if _CHARACTER_BIBLE_HEADER_RE.match(line):
            start_idx = idx + 1
            break
    if start_idx is None:
        return ""

    section_lines: list[str] = []
    for line in lines[start_idx:]:
        if _SCENE_RE.match(line) or _matches_any_full_narration_header(line):
            break
        if re.match(r"^\s*(?:#{1,6}\s*)?(?:\*{1,2})?\d{1,2}\s*[.)]\s+\S+", line) and not re.match(
            r"^\s*\d{1,2}\s*[.)]\s*(?:protagonist|hero|main\s+character|lead|персонаж|герой)\b", line, re.I
        ):
            break
        if re.match(r"^\s*[-=_]{8,}\s*$", line):
            continue
        section_lines.append(line)

    raw_section = "\n".join(section_lines).strip()
    if not raw_section:
        return ""

    # Prefer an explicit portrait / reference prompt line inside CHARACTER DESIGN BIBLE if provided.
    explicit_prompt_re = re.compile(
        r"^\s*(?:character\s+(?:reference\s+)?prompt|portrait\s+prompt|reference\s+(?:image\s+)?prompt|"
        r"image\s+prompt(?:\s*[-—–]\s*english)?|промпт\s+(?:портрета|персонажа|референса))\s*[:：]\s*(?P<rest>.*)$",
        re.I,
    )
    for i, line in enumerate(section_lines):
        m = explicit_prompt_re.match(line)
        if m:
            parts = [m.group("rest").strip()] if m.group("rest").strip() else []
            for tail in section_lines[i + 1:]:
                if not tail.strip():
                    break
                if re.match(r"^\s*[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9 _/-]{1,36}\s*[:：]", tail):
                    break
                parts.append(tail.strip())
            candidate = re.sub(r"\s+", " ", " ".join(parts)).strip()
            if candidate:
                return candidate

    cleaned = [
        re.sub(r"^\s*[-*•]\s*", "", ln).strip()
        for ln in section_lines
        if ln.strip() and not re.match(r"^\s*(?:примечани|правил|важно|note)\b", ln.strip(), re.I)
    ]
    joined = re.sub(r"\s+", " ", " ".join(cleaned)).strip()
    if not joined:
        return ""
    return joined[:900]


def _strip_trailing_summary_sections(text: str) -> tuple[str, str]:
    """Split master text before any `ПОЛНЫЙ <ЯЗЫК> ТЕКСТ ОЗВУЧКИ` summary section so numbered paragraphs
    inside it are never misparsed as extra scene headers (`1. ...`, `2. ...`)."""
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for idx, line in enumerate(lines):
        if _matches_any_full_narration_header(line):
            return "\n".join(lines[:idx]), "\n".join(lines[idx:])
    return "\n".join(lines), ""


def native_narration_languages(scenes: list[SceneSpec]) -> list[str]:
    """Return non-English language codes (`ru`, `nl`, `de`, ...) that have explicit native narration in `scenes`."""
    codes: list[str] = []
    for code in ("ru", "nl", "de", "uk", "fr", "es", "it", "pt", "pl"):
        if any(bool(scene.native_narration(code)) for scene in scenes):
            codes.append(code)
    return codes


def has_native_narration(scenes: list[SceneSpec], language: str) -> bool:
    code = str(language or "").strip().lower()
    if not code:
        return False
    return any(bool(scene.native_narration(code)) for scene in scenes)


def has_native_russian_narration(scenes: list[SceneSpec]) -> bool:
    """Return True when at least one scene carries explicit native Russian narration (`Озвучка (RU):` or block 5)."""
    return has_native_narration(scenes, "ru")


def _set_scene_native_lang(scene: SceneSpec, code: str, text_val: str) -> None:
    val = str(text_val or "").strip()
    if not val:
        return
    scene.narration_by_lang[code] = val
    if code == "ru":
        scene.narration_ru = val
    elif code == "nl":
        scene.narration_nl = val
    elif code == "de":
        scene.narration_de = val
    elif code == "uk":
        scene.narration_uk = val


def _apply_full_narration_block(
    scenes: list[SceneSpec],
    code: str,
    raw_full: str,
    numbered_full: dict[int, str],
) -> None:
    if not raw_full:
        return
    if numbered_full:
        for scene in scenes:
            if not scene.native_narration(code) and scene.number in numbered_full:
                _set_scene_native_lang(scene, code, numbered_full[scene.number])
                if not scene.narration:
                    scene.narration = numbered_full[scene.number]
        return

    paragraphs = [
        re.sub(r"\s+", " ", chunk).strip().strip("“”\"'«»")
        for chunk in re.split(r"\n\s*\n+", raw_full)
        if chunk.strip()
    ]
    active_scenes = [s for s in scenes if (s.resolved_duration is None or s.resolved_duration > 0)]
    target_scenes = active_scenes if len(paragraphs) == len(active_scenes) else scenes
    if len(paragraphs) != len(target_scenes):
        single_lines = [
            line.strip().strip("“”\"'«»")
            for line in raw_full.splitlines()
            if line.strip()
        ]
        if len(single_lines) == len(active_scenes):
            paragraphs, target_scenes = single_lines, active_scenes
        elif len(single_lines) == len(scenes):
            paragraphs, target_scenes = single_lines, scenes
    if len(paragraphs) == len(target_scenes):
        for scene, para in zip(target_scenes, paragraphs):
            if not scene.native_narration(code):
                _set_scene_native_lang(scene, code, para)
            if not scene.narration:
                scene.narration = para
    elif len(scenes) == 1 and not scenes[0].native_narration(code):
        cleaned_single = re.sub(r"\s+", " ", raw_full).strip()
        _set_scene_native_lang(scenes[0], code, cleaned_single)
        if not scenes[0].narration:
            scenes[0].narration = cleaned_single


def parse_master_prompt(text: str) -> list[SceneSpec]:
    """Parse the scene headers used by FlowBatch and keep each scene's prompt body.

    Supported examples:
      SCENE 001 | 00:00–00:07 | 7 seconds
      1. scene_001.png | 00:00–00:07 | 7 sec
      001 — 7 sec
    Also extracts native `Озвучка (RU/NL/DE):` / `Voiceover (NL/DE):` and trailing
    `ПОЛНЫЙ РУССКИЙ / НИДЕРЛАНДСКИЙ / НЕМЕЦКИЙ ТЕКСТ ОЗВУЧКИ`.
    """
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    scene_part, full_tail = _strip_trailing_summary_sections(normalized)
    full_blocks = {
        code: extract_full_narration_block(full_tail or normalized, code)
        for code in ("ru", "nl", "de", "uk")
    }

    lines = scene_part.split("\n")
    headers: list[tuple[int, _Header]] = []
    for index, line in enumerate(lines):
        try:
            header = _parse_header(line)
        except ValueError as exc:
            raise ValueError(f"Строка {index + 1}: {exc}") from exc
        if header is not None:
            headers.append((index, header))

    if not headers:
        stripped = scene_part.strip() or normalized.strip()
        if not stripped:
            return []
        blocks = extract_narrations_by_language(stripped)
        by_lang = {k: v for k, v in blocks.items() if k not in {"default", "en"} and v}
        for code, (raw_b, num_b) in full_blocks.items():
            if code not in by_lang:
                cand = num_b.get(1) or raw_b.strip()
                if cand:
                    by_lang[code] = cand
        nar_primary = (
            blocks.get("en")
            or blocks.get("default")
            or by_lang.get("ru")
            or by_lang.get("nl")
            or by_lang.get("de")
            or by_lang.get("uk")
            or next(iter(by_lang.values()), "")
        )
        return [
            SceneSpec(
                number=1,
                prompt=stripped,
                narration=nar_primary,
                narration_ru=by_lang.get("ru", ""),
                narration_nl=by_lang.get("nl", ""),
                narration_de=by_lang.get("de", ""),
                narration_uk=by_lang.get("uk", ""),
                narration_by_lang=by_lang,
                source_line=1,
            )
        ]

    scenes: list[SceneSpec] = []
    for item_index, (line_index, header) in enumerate(headers):
        end_index = headers[item_index + 1][0] if item_index + 1 < len(headers) else len(lines)
        body = "\n".join(lines[line_index + 1:end_index]).strip()
        if header.body_prefix:
            body = (header.body_prefix + "\n" + body).strip()
        if not body:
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

        blocks = extract_narrations_by_language(body)
        by_lang = {k: v for k, v in blocks.items() if k not in {"default", "en"} and v}
        nar_primary = (
            blocks.get("en")
            or blocks.get("default")
            or by_lang.get("ru")
            or by_lang.get("nl")
            or by_lang.get("de")
            or by_lang.get("uk")
            or next(iter(by_lang.values()), "")
        )
        scenes.append(
            SceneSpec(
                number=header.number,
                prompt=body,
                start_sec=header.start_sec,
                end_sec=header.end_sec,
                duration_sec=effective_duration,
                narration=nar_primary,
                narration_ru=by_lang.get("ru", ""),
                narration_nl=by_lang.get("nl", ""),
                narration_de=by_lang.get("de", ""),
                narration_uk=by_lang.get("uk", ""),
                narration_by_lang=by_lang,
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

    for code, (raw_b, num_b) in full_blocks.items():
        _apply_full_narration_block(scenes, code, raw_b, num_b)

    return scenes


def load_master_prompt(path: str | Path) -> tuple[str, list[SceneSpec]]:
    file_path = Path(path)
    data = file_path.read_bytes()
    if file_path.suffix.lower() == ".docx":
        text = extract_docx_text(data)
    else:
        text = decode_master_text(data)
    return text, parse_master_prompt(text)
