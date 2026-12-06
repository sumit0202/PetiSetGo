"""Receiving arithmetic, validation and utterance helpers.

The server owns units, arithmetic and consent checks. The model proposes field
patches; nothing here trusts a total that the model computed.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass

UNIT_ALIASES: dict[str, set[str]] = {
    "crate": {"crate", "crates", "peti", "petiyan", "petiyaan", "karet", "caret", "kret", "क्रेट", "पेटी"},
    "kg": {"kg", "kgs", "kilo", "kilos", "kilogram", "kilograms", "किलो"},
    "bag": {"bag", "bags", "bori", "boriyan", "बोरी"},
    "box": {"box", "boxes", "dabba", "dabbe", "डिब्बा"},
}


def normalize_unit(raw: str | None) -> str | None:
    if raw is None:
        return None
    token = raw.strip().lower()
    for unit, aliases in UNIT_ALIASES.items():
        if token == unit or token in aliases:
            return unit
    return token or None


@dataclass(frozen=True)
class Totals:
    expected: int
    delivered: int
    damaged: int
    available: int
    held: int
    missing: int
    over: int

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    blocking: bool = True

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def compute_totals(expected: int, delivered: int, damaged: int) -> Totals:
    """available = delivered - damaged; held = damaged; missing = expected - delivered (under-delivery only)."""
    if not (is_count(expected) and is_count(delivered) and is_count(damaged)):
        raise ValueError("counts must be nonnegative integers")
    if damaged > delivered:
        raise ValueError("damaged cannot exceed delivered")
    return Totals(
        expected=expected,
        delivered=delivered,
        damaged=damaged,
        available=delivered - damaged,
        held=damaged,
        missing=max(expected - delivered, 0),
        over=max(delivered - expected, 0),
    )


def validate_counts(expected: int, delivered: int | None, damaged: int | None) -> list[Issue]:
    issues: list[Issue] = []
    for name, value in (("delivered", delivered), ("damaged", damaged)):
        if value is not None and not is_count(value):
            issues.append(Issue("invalid_count", f"{name} must be a whole, nonnegative number of units"))
    if issues:
        return issues
    if delivered is not None and damaged is not None and damaged > delivered:
        issues.append(Issue("damage_exceeds_delivery", "Damaged units cannot exceed delivered units"))
    if delivered is not None and delivered > expected:
        issues.append(
            Issue(
                "over_delivery",
                f"{delivered} delivered is more than the {expected} ordered; a supervisor must review before posting",
                blocking=False,
            )
        )
    return issues


def missing_fields(delivered: int | None, damaged: int | None) -> list[str]:
    return [name for name, value in (("delivered", delivered), ("damaged", damaged)) if value is None]


def readback_lines(po: str, item: str, item_hi: str, unit: str, totals: Totals) -> dict[str, str]:
    """Short, number-exact lines the model is asked to speak. The model may paraphrase but not change numbers."""
    unit_en = unit if totals.delivered == 1 else f"{unit}s"
    english = (
        f"{po}, {item}: {totals.delivered} {unit_en} delivered, {totals.damaged} damaged. "
        f"{totals.available} available, {totals.held} held for inspection, {totals.missing} missing. "
        "Is that correct?"
    )
    hinglish = (
        f"{po}, {item_hi}: {totals.delivered} {unit} aaye, {totals.damaged} damaged. "
        f"{totals.available} available, {totals.held} inspection ke liye hold, {totals.missing} missing. "
        "Sahi hai?"
    )
    return {"english": english, "hinglish": hinglish}


# ---------------------------------------------------------------------------
# Utterance helpers: used by the server consent gate, the scripted rehearsal
# transport and benchmark scoring. Gemini interprets live speech itself.
# ---------------------------------------------------------------------------

_HINDI_NUMBERS: dict[str, int] = {
    "shunya": 0,
    "sifar": 0,
    "ek": 1,
    "do": 2,
    "teen": 3,
    "tin": 3,
    "char": 4,
    "chaar": 4,
    "paanch": 5,
    "panch": 5,
    "chhe": 6,
    "chhah": 6,
    "chah": 6,
    "che": 6,
    "saat": 7,
    "sat": 7,
    "aath": 8,
    "ath": 8,
    "nau": 9,
    "das": 10,
    "dus": 10,
    "gyarah": 11,
    "gyaarah": 11,
    "barah": 12,
    "baarah": 12,
    "terah": 13,
    "tehrah": 13,
    "chaudah": 14,
    "chodah": 14,
    "pandrah": 15,
    "pandra": 15,
    "solah": 16,
    "sola": 16,
    "satrah": 17,
    "satra": 17,
    "atharah": 18,
    "athara": 18,
    "attharah": 18,
    "unnees": 19,
    "unees": 19,
    "unnis": 19,
    "unis": 19,
    "bees": 20,
    "bis": 20,
    "ikkees": 21,
    "ekkees": 21,
    "baees": 22,
    "bais": 22,
    "teyees": 23,
    "teis": 23,
    "chaubees": 24,
    "chobis": 24,
    "pachchees": 25,
    "pachis": 25,
    "chhabbees": 26,
    "chabbis": 26,
    "sattaees": 27,
    "sattais": 27,
    "atthaees": 28,
    "athais": 28,
    "untees": 29,
    "untis": 29,
    "tees": 30,
    "tis": 30,
    "chalees": 40,
    "chalis": 40,
    "pachaas": 50,
    "pachas": 50,
    "sau": 100,
    "शून्य": 0,
    "एक": 1,
    "दो": 2,
    "तीन": 3,
    "चार": 4,
    "पांच": 5,
    "पाँच": 5,
    "छह": 6,
    "छः": 6,
    "सात": 7,
    "आठ": 8,
    "नौ": 9,
    "दस": 10,
    "ग्यारह": 11,
    "बारह": 12,
    "तेरह": 13,
    "चौदह": 14,
    "पंद्रह": 15,
    "सोलह": 16,
    "सत्रह": 17,
    "अठारह": 18,
    "उन्नीस": 19,
    "बीस": 20,
}

_ENGLISH_UNITS: dict[str, int] = {
    "zero": 0,
    "oh": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
_ENGLISH_TENS: dict[str, int] = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

AFFIRMATIVE_MARKERS = {
    "haan",
    "han",
    "haa",
    "haanji",
    "hanji",
    "ha",
    "yes",
    "yeah",
    "yep",
    "ok",
    "okay",
    "theek",
    "thik",
    "sahi",
    "correct",
    "right",
    "confirm",
    "confirmed",
    "post",
    "bilkul",
    "done",
    "chalega",
    "हाँ",
    "हां",
    "हा",
    "हाँजी",
    "ठीक",
    "सही",
    "पोस्ट",
    "बिल्कुल",
    "कन्फर्म",
}
NEGATIVE_MARKERS = {
    "nahi",
    "nahin",
    "nahee",
    "nai",
    "no",
    "nope",
    "not",
    "mat",
    "ruko",
    "ruk",
    "wait",
    "galat",
    "wrong",
    "change",
    "badlo",
    "cancel",
    "stop",
    "dont",
    "don't",
    "नहीं",
    "नही",
    "नहीँ",
    "मत",
    "रुको",
    "गलत",
}


def tokenize(text: str) -> list[str]:
    text = unicodedata.normalize("NFC", text).translate(_DEVANAGARI_DIGITS).lower()
    text = text.replace("-", " ")
    return [t for t in re.split(r"[^\w\u0900-\u097f']+", text) if t]


def word_number(token: str) -> int | None:
    if token.isdigit():
        return int(token)
    if token in _HINDI_NUMBERS:
        return _HINDI_NUMBERS[token]
    if token in _ENGLISH_UNITS:
        return _ENGLISH_UNITS[token]
    if token in _ENGLISH_TENS:
        return _ENGLISH_TENS[token]
    return None


# "kar do" / "de do" use "do" as a verb ("do it"), and "ek dum" / "ek second" are idioms, not counts.
_VERB_BEFORE_DO = {
    "kar",
    "karo",
    "de",
    "le",
    "likh",
    "daal",
    "bata",
    "post",
    "save",
    "bhej",
    "rakh",
    "chala",
    "कर",
    "दे",
}
_IDIOM_AFTER_EK = {"dum", "second", "minute", "min", "baar", "sec"}


def _is_idiom(tokens: list[str], i: int) -> bool:
    tok = tokens[i]
    if tok in {"do", "दो"} and i > 0 and tokens[i - 1] in _VERB_BEFORE_DO:
        return True
    return tok in {"ek", "एक"} and i + 1 < len(tokens) and tokens[i + 1] in _IDIOM_AFTER_EK


def extract_numbers(text: str) -> list[tuple[int, int]]:
    """Return (value, token_index) pairs, joining English 'twenty one' style compounds."""
    tokens = tokenize(text)
    out: list[tuple[int, int]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _ENGLISH_TENS and i + 1 < len(tokens) and tokens[i + 1] in _ENGLISH_UNITS:
            unit_val = _ENGLISH_UNITS[tokens[i + 1]]
            if 0 < unit_val < 10:
                out.append((_ENGLISH_TENS[tok] + unit_val, i))
                i += 2
                continue
        value = word_number(tok)
        if value is not None and tok != "oh" and not _is_idiom(tokens, i):
            out.append((value, i))
        i += 1
    return out


def extract_po_digits(text: str) -> str | None:
    """'PO one-zero-four-two' / 'PO 1042' / 'po ek shunya chaar do' -> '1042'."""
    tokens = tokenize(text)
    for idx, tok in enumerate(tokens):
        inline = re.fullmatch(r"po(\d+)", tok)
        if tok not in {"po", "p", "पीओ", "order"} and not inline:
            continue
        digits = inline.group(1) if inline else ""
        start = idx + 2 if tok == "p" and idx + 1 < len(tokens) and tokens[idx + 1] == "o" else idx + 1
        for nxt in tokens[start:]:
            if nxt.isdigit():
                digits += nxt
                continue
            value = word_number(nxt)
            if value is not None and value < 10:
                digits += str(value)
                continue
            if nxt in {"number", "no", "nambar", "नंबर"}:
                continue
            break
        if 3 <= len(digits) <= 8:
            return digits
    standalone = re.search(r"\b(\d{4})\b", text.translate(_DEVANAGARI_DIGITS))
    return standalone.group(1) if standalone else None


def classify_consent(text: str, readback_numbers: set[int] | None = None) -> str:
    """Return 'affirm', 'negative' or 'unclear' for a user turn that follows a completed read-back.

    A number that is not part of the read-back (for example "haan, chaar damaged") is treated
    as a possible correction rather than as consent.
    """
    tokens = tokenize(text)
    if not tokens:
        return "unclear"
    if any(t in NEGATIVE_MARKERS for t in tokens):
        return "negative"
    if readback_numbers is not None:
        for value, _ in extract_numbers(text):
            if value not in readback_numbers:
                return "unclear"
    if any(t in AFFIRMATIVE_MARKERS for t in tokens):
        return "affirm"
    return "unclear"
