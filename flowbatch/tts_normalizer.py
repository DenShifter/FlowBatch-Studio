"""Multilingual TTS text normalization & dictionary word-stress helper (v1.16.7).

Prepares clean narration text for neural and local TTS engines without requiring manual
stress marks or spelled-out numbers in the scenario:
  - Expands symbols (`%`, `№`, `§`, `°C`, `$`, `€`, `£`, `₴`, `₽`), common abbreviations
    (`г.`, `в.`, `вв.`, `тыс.`, `млн`, `млрд`, `р.`, `ст.`, `ст.-ст.`, `e.g.`, `dr.`, `z.B.`, `bijv.`),
    century/monarch Roman numerals (`XIX век`, `Петра I`, `21st century`, `XIX століття`),
    and cardinal/decimal numbers into natural spoken words via `num2words` across
    `ru`, `uk`, `en`, `de`, `nl`, `fr`, `es`, `it`, `pt`, `pl`, `ro`, `tr`, `ar`, `id`, `ja`, `ko`, `th`, `vi`.
  - Optionally applies dictionary-backed Ukrainian word stress (`ukrainian-word-stress` trie)
    with combining acute accents (`\u0301`) when available and requested.
"""

from __future__ import annotations

import functools
import re

# Language codes supported by `num2words` in FlowBatch Studio's voice catalog.
NUM2WORDS_LANG_MAP: dict[str, str] = {
    "en": "en",
    "ru": "ru",
    "uk": "uk",
    "de": "de",
    "nl": "nl",
    "fr": "fr",
    "es": "es",
    "it": "it",
    "pt": "pt_BR",
    "pl": "pl",
    "ro": "ro",
    "tr": "tr",
    "ar": "ar",
    "id": "id",
    "ja": "ja",
    "ko": "ko",
    "th": "th",
    "vi": "vi",
}

_SYMBOL_WORDS: dict[str, dict[str, str]] = {
    "%": {
        "ru": " процентов",
        "uk": " відсотків",
        "en": " percent",
        "de": " Prozent",
        "nl": " procent",
        "fr": " pour cent",
        "es": " por ciento",
        "it": " percento",
        "pt": " por cento",
        "pl": " procent",
        "ro": " la sută",
        "tr": " yüzde",
    },
    "‰": {
        "ru": " промилле",
        "uk": " проміле",
        "en": " per mille",
        "de": " Promille",
        "nl": " promille",
        "fr": " pour mille",
        "es": " por mil",
        "it": " per mille",
        "pt": " por mil",
        "pl": " promil",
    },
    "°C": {
        "ru": " градусов Цельсия",
        "uk": " градусів Цельсія",
        "en": " degrees Celsius",
        "de": " Grad Celsius",
        "nl": " graden Celsius",
        "fr": " degrés Celsius",
        "es": " grados Celsius",
        "it": " gradi Celsius",
        "pt": " graus Celsius",
        "pl": " stopni Celsjusza",
    },
}

_NUMBER_SIGN_WORD: dict[str, str] = {
    "ru": "номер ",
    "uk": "номер ",
    "en": "number ",
    "de": "Nummer ",
    "nl": "nummer ",
    "fr": "numéro ",
    "es": "número ",
    "it": "numero ",
    "pt": "número ",
    "pl": "numer ",
    "ro": "numărul ",
}

_DECIMAL_POINT_WORD: dict[str, str] = {
    "ru": " и ",
    "uk": " і ",
    "en": " point ",
    "de": " Komma ",
    "nl": " komma ",
    "fr": " virgule ",
    "es": " coma ",
    "it": " virgola ",
    "pt": " vírgula ",
    "pl": " przecinek ",
    "ro": " virgulă ",
    "tr": " virgül ",
}

# Context-safe abbreviations per language (applied with word-boundary awareness).
_ABBREVIATION_RULES: dict[str, tuple[tuple[re.Pattern[str], str], ...]] = {
    "ru": (
        (re.compile(r"\bдо\s+н\.\s*э\.", re.I), "до нашей эры"),
        (re.compile(r"\bн\.\s*э\.", re.I), "нашей эры"),
        (re.compile(r"\bт\.\s*е\.", re.I), "то есть"),
        (re.compile(r"\bт\.\s*к\.", re.I), "так как"),
        (re.compile(r"\bи\s+т\.\s*д\.", re.I), "и так далее"),
        (re.compile(r"\bи\s+т\.\s*п\.", re.I), "и тому подобное"),
        (re.compile(r"(?<=\d)\s*тыс\.(?!\s*[А-ЯЁA-Z])", re.I), " тысяч"),
        (re.compile(r"(?<=\d)\s*млн\.?(?!\w)", re.I), " миллионов"),
        (re.compile(r"(?<=\d)\s*млрд\.?(?!\w)", re.I), " миллиардов"),
        (re.compile(r"(?<=\d)\s*гг\.(?!\s*[А-ЯЁA-Z])"), " годов"),
        (re.compile(r"(?<=\d)\s*г\.(?!\s*[А-ЯЁA-Z])"), " года"),
        (re.compile(r"(?<!\w)(?P<prep>[ВвУу]|во)\s+(?P<roman>[IVXLCDM]{1,7})\s+в\.(?=\s*(?:[,.;:!?)]|$|[а-яёa-z]))"), r"\g<prep> \g<roman> веке"),
        (re.compile(r"(?<=[IVXLCDM])\s*вв\.(?=\s*(?:[,.;:!?)]|$|[а-яёa-z]))"), " веков"),
        (re.compile(r"(?<=[IVXLCDM])\s+в\.(?=\s*(?:[,.;:!?)]|$|[а-яёa-z]))"), " века"),
    ),
    "uk": (
        (re.compile(r"\bдо\s+н\.\s*е\.", re.I), "до нашої ери"),
        (re.compile(r"\bн\.\s*е\.", re.I), "нашої ери"),
        (re.compile(r"\bтобто\b", re.I), "тобто"),
        (re.compile(r"\bі\s+т\.\s*д\.", re.I), "і так далі"),
        (re.compile(r"\bі\s+т\.\s*ін\.", re.I), "і таке інше"),
        (re.compile(r"(?<=\d)\s*тис\.(?!\s*[А-ЯЄІЇҐA-Z])"), " тисяч"),
        (re.compile(r"(?<=\d)\s*млн\.?(?!\w)", re.I), " мільйонів"),
        (re.compile(r"(?<=\d)\s*млрд\.?(?!\w)", re.I), " мільярдів"),
        (re.compile(r"(?<=\d)\s*рр\.?(?=\s*(?:[,.;:!?)]|$|[а-яєіїґa-zА-ЯЄІЇҐA-Z]))"), " років"),
        (re.compile(r"(?<=\d)\s*р\.(?=\s*(?:[,.;:!?)]|$|[а-яєіїґa-zА-ЯЄІЇҐA-Z]))"), " року"),
        (re.compile(r"(?<!\w)(?P<prep>[УуВв])\s+(?P<roman>[IVXLCDM]{1,7})\s+ст\."), r"\g<prep> \g<roman> столітті"),
        (re.compile(r"(?<=[IVXLCDM])\s+ст\."), " століття"),
    ),
    "de": (
        (re.compile(r"\bz\.\s*B\."), "zum Beispiel"),
        (re.compile(r"\bd\.\s*h\.", re.I), "das heißt"),
        (re.compile(r"\bu\.\s*a\.", re.I), "unter anderem"),
        (re.compile(r"\bv\.\s*Chr\."), "vor Christus"),
        (re.compile(r"\bn\.\s*Chr\."), "nach Christus"),
        (re.compile(r"\bJh\."), "Jahrhundert"),
        (re.compile(r"(?<=\d)\s*Mio\.(?!\w)"), " Millionen"),
        (re.compile(r"(?<=\d)\s*Mrd\.(?!\w)"), " Milliarden"),
    ),
    "nl": (
        (re.compile(r"\bbijv\.", re.I), "bijvoorbeeld"),
        (re.compile(r"\bd\.w\.z\.", re.I), "dat wil zeggen"),
        (re.compile(r"\bo\.a\.", re.I), "onder andere"),
        (re.compile(r"\bv\.Chr\.", re.I), "voor Christus"),
        (re.compile(r"\bn\.Chr\.", re.I), "na Christus"),
    ),
    "en": (
        (re.compile(r"\be\.g\.,?", re.I), "for example,"),
        (re.compile(r"\bi\.e\.,?", re.I), "that is,"),
        (re.compile(r"\bvs\.(?=\s)", re.I), "versus"),
        (re.compile(r"\bMr\.(?=\s+[A-Z])"), "Mister"),
        (re.compile(r"\bMrs\.(?=\s+[A-Z])"), "Missus"),
        (re.compile(r"\bDr\.(?=\s+[A-Z])"), "Doctor"),
        (re.compile(r"\bSt\.(?=\s+[A-Z])"), "Saint"),
    ),
    "fr": (
        (re.compile(r"\bp\.\s*ex\.", re.I), "par exemple"),
        (re.compile(r"\bav\.\s*J\.-C\.", re.I), "avant Jésus-Christ"),
        (re.compile(r"\bapr\.\s*J\.-C\.", re.I), "après Jésus-Christ"),
    ),
    "es": (
        (re.compile(r"\bp\.\s*ej\.", re.I), "por ejemplo"),
        (re.compile(r"\ba\.\s*C\."), "antes de Cristo"),
        (re.compile(r"\bd\.\s*C\."), "después de Cristo"),
    ),
}

_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
_VALID_ROMAN_RE = re.compile(
    r"^M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$"
)

# Roman numerals accompanied by a century noun (`XIX век`, `XXI століття`, `XIXe siècle`, `19. Jahrhundert`)
# or following a capitalized ruler/pope name (`Пётр I`, `Карл V`, `Louis XIV`, `Іван IV`).
_CENTURY_ROMAN_RE = re.compile(
    r"\b(?P<roman>[IVXLCDM]{1,7})\s+(?P<noun>"
    r"век\w*|столети\w*|столітт\w*|вік\w*|century|centuries|"
    r"Jahrhundert\w*|eeuw|siècle\w*|siglo\w*|secolo|século|wiek\w*|secol\w*|yüzyıl\w*"
    r")\b"
)
_PRE_CENTURY_ROMAN_RE = re.compile(
    r"\b(?P<prep>в|во|у|із|з|до|от|с|к|на|in\s+the|im|in\s+de)\s+"
    r"(?P<roman>[IVXLCDM]{1,7})\s+(?P<noun>веке|века|веку|столетии|столітті|століття|віці)\b",
    re.I,
)
_MONARCH_ROMAN_RE = re.compile(
    r"(?P<name>\b[A-ZА-ЯЁЄІЇҐÄÖÜ][a-zа-яёєіїґäöüß'’-]{2,})\s+(?P<roman>I|II|III|IV|V|VI|VII|VIII|IX|X|XI|XII|XIII|XIV|XV|XVI|XVII|XVIII|XIX|XX)\b"
)

_EN_ORDINAL_NUMBER_RE = re.compile(r"\b(\d{1,4})(st|nd|rd|th)\b", re.I)
_DECIMAL_RE = re.compile(r"(?<!\w)(\d{1,9})[.,](\d{1,4})(?!\w|\.\d)")
_THOUSANDS_SEP_RE = re.compile(r"(?<=\d)[\u00a0\u202f ](?=\d{3}(?!\d))")
_RANGE_DASH_WORD: dict[str, str] = {
    "ru": " — ",
    "uk": " — ",
    "en": " to ",
    "de": " bis ",
    "nl": " tot ",
    "fr": " à ",
    "es": " a ",
    "it": " a ",
    "pt": " a ",
    "pl": " do ",
}
_NUMERIC_RANGE_RE = re.compile(r"\b(\d{1,4})\s*[–—-]\s*(\d{1,4})\b")
_PLAIN_INT_RE = re.compile(r"(?<![\w+])(\d{1,12})(?![\w+])")


def roman_to_int(token: str) -> int | None:
    s = (token or "").strip().upper()
    if not s or not _VALID_ROMAN_RE.match(s):
        return None
    total = 0
    prev = 0
    for ch in reversed(s):
        val = _ROMAN_VALUES.get(ch, 0)
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total if 1 <= total <= 3999 else None


def _num_to_words(value: int, lang: str, *, ordinal: bool = False) -> str:
    n2w_lang = NUM2WORDS_LANG_MAP.get(lang)
    if not n2w_lang:
        return str(value)
    try:
        import num2words

        if ordinal:
            try:
                return str(num2words.num2words(value, lang=n2w_lang, to="ordinal"))
            except (NotImplementedError, TypeError, ValueError):
                return str(num2words.num2words(value, lang=n2w_lang))
        return str(num2words.num2words(value, lang=n2w_lang))
    except Exception:  # noqa: BLE001 - graceful fallback if num2words is absent
        return str(value)


def _inflect_slavic_ordinal_locative(ordinal_nom: str, lang: str) -> str:
    """Turn nominative masculine ordinal (`девятнадцатый` / `дев'ятнадцятий`) into locative (`девятнадцатом` / `дев'ятнадцятому`)."""
    words = ordinal_nom.split()
    if not words:
        return ordinal_nom
    last = words[-1]
    if lang == "ru":
        if last.endswith(("ый", "ой")):
            words[-1] = last[:-2] + "ом"
        elif last.endswith("ий"):
            words[-1] = last[:-2] + "ем" if last.endswith("тий") else last[:-2] + "ом"
            if last == "третий":
                words[-1] = "третьем"
    elif lang == "uk":
        if last == "третій":
            words[-1] = "третьому"
        elif last.endswith("ий"):
            words[-1] = last[:-2] + "ому"
        elif last.endswith("ій"):
            words[-1] = last[:-2] + "ьому"
    return " ".join(words)


def _inflect_slavic_ordinal_genitive(ordinal_nom: str, lang: str) -> str:
    """Turn nominative masculine ordinal into genitive (`девятнадцатого` / `дев'ятнадцятого`)."""
    words = ordinal_nom.split()
    if not words:
        return ordinal_nom
    last = words[-1]
    if lang == "ru":
        if last == "третий":
            words[-1] = "третьего"
        elif last.endswith(("ый", "ой", "ий")):
            words[-1] = last[:-2] + "ого"
    elif lang == "uk":
        if last == "третій":
            words[-1] = "третього"
        elif last.endswith("ий"):
            words[-1] = last[:-2] + "ого"
        elif last.endswith("ій"):
            words[-1] = last[:-2] + "ього"
    return " ".join(words)


@functools.lru_cache(maxsize=1)
def _ukrainian_stressifier():
    """Load `ukrainian-word-stress` dictionary trie once if installed; return None otherwise."""
    try:
        from ukrainian_word_stress import Disambiguation, OnAmbiguity, Stressifier, StressSymbol

        return Stressifier(
            stress_symbol=StressSymbol.CombiningAcuteAccent,
            disambiguation=Disambiguation.Dictionary,
            on_ambiguity=OnAmbiguity.Skip,
        )
    except Exception:  # noqa: BLE001 - optional package
        return None


def apply_ukrainian_dictionary_stress(text: str) -> str:
    """Add combining acute stress marks (`\u0301`) to unambiguous Ukrainian dictionary words when `ukrainian-word-stress` is installed."""
    raw = str(text or "")
    if not raw.strip() or "\u0301" in raw:
        return raw
    stressifier = _ukrainian_stressifier()
    if stressifier is None:
        return raw
    try:
        return str(stressifier(raw))
    except Exception:  # noqa: BLE001
        return raw


def normalize_text_for_tts(
    text: str,
    language: str = "en",
    *,
    apply_uk_stress: bool = False,
) -> str:
    """Normalize numbers, dates/centuries, Roman numerals, abbreviations, and symbols into spoken words for `language`.

    Safe when words already contain stress marks or no digits/abbreviations are present.
    """
    raw = str(text or "")
    if not raw.strip():
        return ""
    lang = str(language or "en").strip().lower().split("-")[0].split("_")[0]

    out = raw

    # 1. Collapse thin/non-breaking thousands separators inside numbers (`10 000` -> `10000`)
    out = _THOUSANDS_SEP_RE.sub("", out)

    # 2. Expand language-specific abbreviations first (`XIX в.` -> `XIX века`, `1812 г.` -> `1812 года`, `z.B.` -> `zum Beispiel`)
    for pattern, replacement in _ABBREVIATION_RULES.get(lang, ()):
        out = pattern.sub(replacement, out)

    # 3. Expand symbols attached to numbers (`°C`, `%`, `‰`, `№ 5`)
    deg_word = _SYMBOL_WORDS["°C"].get(lang)
    if deg_word:
        out = re.sub(r"(?<=\d)\s*°\s*C\b", deg_word, out)
    pct_word = _SYMBOL_WORDS["%"].get(lang)
    if pct_word:
        out = re.sub(r"(?<=\d)\s*%", pct_word, out)
    perm_word = _SYMBOL_WORDS["‰"].get(lang)
    if perm_word:
        out = re.sub(r"(?<=\d)\s*‰", perm_word, out)
    num_sign = _NUMBER_SIGN_WORD.get(lang)
    if num_sign:
        out = re.sub(r"№\s*(?=\d)", num_sign, out)

    # 4. Prepositional century phrases in RU/UK (`в XIX веке` -> `в девятнадцатом веке`, `у XVII столітті` -> `у сімнадцятому столітті`)
    if lang in {"ru", "uk"}:
        def _replace_prep_century(match: re.Match[str]) -> str:
            val = roman_to_int(match.group("roman"))
            if val is None or val > 40:
                return match.group(0)
            ord_nom = _num_to_words(val, lang, ordinal=True)
            noun = match.group("noun")
            noun_low = noun.lower()
            if noun_low.endswith(("веке", "столетии", "столітті", "віці")):
                inflected = _inflect_slavic_ordinal_locative(ord_nom, lang)
            elif noun_low.endswith(("века", "століття")):
                inflected = _inflect_slavic_ordinal_genitive(ord_nom, lang)
            else:
                inflected = ord_nom
            return f"{match.group('prep')} {inflected} {noun}"

        out = _PRE_CENTURY_ROMAN_RE.sub(_replace_prep_century, out)

    # 5. Standalone century Roman numerals (`XIX век`, `XIX века`, `XXI століття`, `XIX century`)
    def _replace_century(match: re.Match[str]) -> str:
        val = roman_to_int(match.group("roman"))
        if val is None or val > 40:
            return match.group(0)
        noun = match.group("noun")
        ord_word = _num_to_words(val, lang, ordinal=True)
        if lang in {"ru", "uk"} and noun.lower().endswith(("века", "столетия", "століття", "віку")):
            # In Ukrainian `століття` is both nom. and gen., keep nominative unless preceded by genitive context;
            # for Russian `века`/`столетия` is unambiguously genitive singular.
            if lang == "ru":
                ord_word = _inflect_slavic_ordinal_genitive(ord_word, lang)
        return f"{ord_word} {noun}"

    out = _CENTURY_ROMAN_RE.sub(_replace_century, out)

    # 6. Monarch / dynasty Roman numerals (`Пётр I`, `Екатерина II` — masculine/nominative ordinal when safe, or cardinal in other languages)
    if lang in {"en", "de", "nl", "fr", "es", "it", "pt", "pl"}:
        def _replace_monarch(match: re.Match[str]) -> str:
            name = match.group("name")
            # Avoid false positives like "Scene I" or "Part II" when capitalized
            if name.lower() in {"scene", "part", "act", "chapter", "book", "volume", "table", "figure", "world"}:
                return match.group(0)
            val = roman_to_int(match.group("roman"))
            if val is None or val > 25:
                return match.group(0)
            ord_word = _num_to_words(val, lang, ordinal=True)
            if lang == "en":
                return f"{name} the {ord_word}"
            return f"{name} {ord_word}"

        out = _MONARCH_ROMAN_RE.sub(_replace_monarch, out)

    # 7. English explicit ordinals (`1st`, `2nd`, `3rd`, `21st`)
    if lang == "en":
        out = _EN_ORDINAL_NUMBER_RE.sub(
            lambda m: _num_to_words(int(m.group(1)), "en", ordinal=True),
            out,
        )

    # 8. Numeric ranges (`1914–1918` -> `1914 to 1918` / `1914 — 1918`) so TTS doesn't read a hyphen as minus
    range_sep = _RANGE_DASH_WORD.get(lang)
    if range_sep:
        out = _NUMERIC_RANGE_RE.sub(lambda m: f"{m.group(1)}{range_sep}{m.group(2)}", out)

    # 9. Decimal numbers (`3,5` / `3.5`)
    dec_sep = _DECIMAL_POINT_WORD.get(lang)
    if dec_sep and lang in NUM2WORDS_LANG_MAP:
        def _replace_decimal(match: re.Match[str]) -> str:
            whole = int(match.group(1))
            frac_str = match.group(2)
            whole_w = _num_to_words(whole, lang)
            # If fraction has leading zeros (`05`), read digit-by-digit
            if frac_str.startswith("0"):
                digits_w = " ".join(_num_to_words(int(ch), lang) for ch in frac_str)
                return f"{whole_w}{dec_sep}{digits_w}"
            frac_w = _num_to_words(int(frac_str), lang)
            return f"{whole_w}{dec_sep}{frac_w}"

        out = _DECIMAL_RE.sub(_replace_decimal, out)

    # 10. Plain cardinal integers (`42`, `1812`, `10000`) -> natural words in target language
    if lang in NUM2WORDS_LANG_MAP:
        def _replace_int(match: re.Match[str]) -> str:
            token = match.group(1)
            # Keep leading-zero time/code tokens like `007` untouched if >1 char and starts with 0
            if len(token) > 1 and token.startswith("0"):
                return token
            val = int(token)
            if lang == "en" and 1100 <= val <= 1999 and val % 100 != 0:
                # English historical years (`1812` -> `eighteen twelve`, `1905` -> `nineteen oh five`)
                try:
                    import num2words

                    return str(num2words.num2words(val, lang="en", to="year"))
                except Exception:  # noqa: BLE001
                    pass
            return _num_to_words(val, lang)

        out = _PLAIN_INT_RE.sub(_replace_int, out)

    # Normalize extra whitespace left by expansions while keeping line breaks
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in out.splitlines()]
    normalized = "\n".join(lines).strip()

    if lang == "uk" and apply_uk_stress:
        normalized = apply_ukrainian_dictionary_stress(normalized)

    return normalized
