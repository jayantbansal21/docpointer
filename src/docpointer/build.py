"""Copies the selected words into values and marks each value that a person must check."""

import re
import unicodedata
from datetime import date
from decimal import Decimal

from .ocr import CJK
from .types import Box, FieldResult, FieldSpec, Word

# "$" and "¥" and "kr" belong to more than one currency.
_CODES = {
    "$": "$", "¥": "¥", "円": "¥", "元": "¥", "kr": "kr", "€": "EUR", "£": "GBP", "₹": "INR",
    "Rs": "INR", "Rs.": "INR",
    "₩": "KRW", "₱": "PHP", "₺": "TRY", "₽": "RUB", "₴": "UAH", "₪": "ILS", "₫": "VND", "฿": "THB",
    "₦": "NGN", "zł": "PLN", "Kč": "CZK", "US$": "USD", "C$": "CAD", "CA$": "CAD", "A$": "AUD",
    "AU$": "AUD", "NZ$": "NZD", "HK$": "HKD", "S$": "SGD", "SG$": "SGD", "R$": "BRL",
}  # fmt: skip
_DOLLARS = {"$", "USD", "CAD", "AUD", "NZD", "SGD", "HKD", "TWD"}
_SHARED = [_DOLLARS, {"¥", "JPY", "CNY"}, {"kr", "SEK", "NOK", "DKK"}]
_LETTER_CODES = (
    "AED ARS AUD BDT BGN BHD BRL CAD CHF CLP CNY COP CZK DKK EGP EUR GBP HKD HUF IDR ILS INR JPY KES KRW KWD "
    "LKR MXN MYR NGN NOK NPR NZD OMR PEN PHP PKR PLN QAR RON RUB SAR SEK SGD THB TRY TWD UAH USD VND ZAR"
).split()
_MARKS = re.compile(
    r"(?<![^\W\d_])(?:(?:US|CA|AU|NZ|HK|SG|C|A|S|R)\$|Rs\.?|kr|zł|Kč|"
    + "|".join(_LETTER_CODES)
    + r")(?![^\W\d_])"
    r"|[$€£¥₹₩₱₺₽₴₪₫฿₦円元]"
)
_ONE_GROUP = re.compile(r"\d{1,3}([.,])\d{3}")
_NUMBER = re.compile(
    r"\d{1,3}(?P<group>[,.' ’])\d{3}(?:(?P=group)\d{3})*(?:(?!(?P=group))[.,]\d{1,4})?"  # 1,234.56
    r"|\d{1,2}(?:,\d{2})+,\d{3}(?:\.\d{1,2})?"  # 12,34,567.00
    r"|\d+(?:[.,]\d{1,4})?"  # 1234.56
    r"|\.\d{1,2}"  # .50
)
_PART_OF_NUMBER = re.compile(r"^[-−–+(]?[$€£¥₹]?[\d.,]*[)]?-?$|^(?:CR|DR|OD)$")
_MONTHS = [
    names.split()
    for names in (
        "jan january janvier januar enero gennaio janeiro januari",
        "feb february fevrier februar febrero febbraio fevereiro februari",
        "mar march mars marz marzo marco maart",
        "apr april avril abril aprile",
        "may mai mayo maggio maio mei",
        "jun june juin juni junio giugno junho",
        "jul july juillet juli julio luglio julho",
        "aug august aout agosto augustus",
        "sep september septembre septiembre settembre setembro",
        "oct october octobre oktober octubre ottobre outubro",
        "nov november novembre noviembre novembro",
        "dec december decembre dezember diciembre dicembre dezembro",
    )
]
_EMPTY = re.compile(r"\s*(?:n/a|n\.a\.|null|[-–—]+)\s*", re.I)
_PERIOD = re.compile(r"(.+?)\s+(?:-|–|—|to|until)\s+(.+)", re.I)
_TIME = re.compile(r"[\s,T]+(?:at\s+)?\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?$", re.I)
_PLAIN = str.maketrans(
    {"’": "'", "‘": "'", "“": '"', "”": '"', "‐": "-", "‑": "-", "–": "-", "—": "-", "−": "-"}
)


def build_fields(
    words: list[Word],
    fields: list[FieldSpec],
    selected: list[list[int]],
    second: list[str | None],
    check_below: float,
) -> list[FieldResult]:
    by_id = {word.id: word for word in words}
    # "Due date: n/a" is a field without a value.
    selected = [[] if _is_empty(ids, by_id) else ids for ids in selected]
    second = [
        _trim(value, field.kind) if value else None for field, value in zip(fields, second, strict=True)
    ]
    second = [None if not value or _EMPTY.fullmatch(value) else value for value in second]
    results = [_build(f, ids, by_id, check_below) for f, ids in zip(fields, selected, strict=True)]
    for result, value in zip(results, second, strict=True):
        _compare(result, value, by_id)
    _check_total(results, words)
    return results


def _is_empty(ids: list[int], by_id: dict[int, Word]) -> bool:
    return bool(
        _EMPTY.fullmatch(" ".join(by_id[i].text for i in sorted(set(ids)) if i in by_id).rstrip(" ,;"))
    )


def _build(field: FieldSpec, ids: list[int], by_id: dict[int, Word], check_below: float) -> FieldResult:
    empty = FieldResult(
        name=field.name, kind=field.kind, value=None, word_ids=[], page=None, box=None, score=None,
        second_value=None, status="not_found", reasons=[],
    )  # fmt: skip
    if not ids:
        return empty
    if any(i not in by_id for i in ids):
        reason = "The model pointed to a word that is not on the page."
        return empty.model_copy(update={"status": "check", "reasons": [reason]})

    chosen = [by_id[i] for i in sorted(set(ids))]
    value = _trim(_join(chosen), field.kind)
    reasons = [
        f"The OCR is not sure about “{word.text}” (score {word.score:.2f})."
        for word in chosen
        if word.score < check_below
    ]
    if len({word.page for word in chosen}) > 1:
        reasons.append("The words are on different pages.")
    elif _has_gap(chosen):
        reasons.append("The words are not next to each other.")
    if field.kind in ("money", "number"):
        if to_number(value) is None:
            reasons.append(
                "This does not have the format of a number. For text or a unit, use the kind “text”."
            )
        if _has_loose_part(chosen, by_id, field.kind):
            reasons.append("The word next to this value can be a part of it.")
    if field.kind == "date" and not is_date(value):
        reasons.append("This does not have the format of a date.")

    page = chosen[0].page
    boxes = [word.box for word in chosen if word.page == page]
    return FieldResult(
        name=field.name,
        kind=field.kind,
        value=value,
        word_ids=[word.id for word in chosen],
        page=page,
        box=Box(
            x0=min(b.x0 for b in boxes),
            y0=min(b.y0 for b in boxes),
            x1=max(b.x1 for b in boxes),
            y1=max(b.y1 for b in boxes),
        ),
        score=min(word.score for word in chosen),
        second_value=None,
        status="check" if reasons else "ok",
        reasons=reasons,
    )


def _join(chosen: list[Word]) -> str:
    """Put a space between two words. Chinese and Japanese characters that touch get no space."""
    text = chosen[0].text
    for before, word in zip(chosen, chosen[1:], strict=False):
        near = word.box.x0 - before.box.x1 < 0.4 * (word.box.y1 - word.box.y0)
        touch = word.id == before.id + 1 and _same_line(before, word) and near
        text += word.text if touch and CJK.search(before.text[-1] + word.text[0]) else " " + word.text
    return text


def _trim(value: str, kind: str) -> str:
    """Remove the marks of the sentence around a value, for example the comma in "order PX-7719, of 4 May"."""
    text = value.strip(" ,;·") or value
    if kind != "text":  # a text can end with a point, for example "Ltd." or "No. 5."
        text = _trim_end(text)
    if kind == "date" and (inside := re.fullmatch(r"\(\s*([^()]*[^()\s])\s*\)", text)):
        text = inside[1]
    return text


def _trim_end(text: str) -> str:
    """Remove the point of the sentence, and a bracket that has no first part."""
    text = re.sub(r"([\d%)]|\b[A-Z]{3})\.$", r"\1", text)
    if text.endswith(")") and "(" not in text:
        text = text[:-1].rstrip() or text
    return text


def _compare(result: FieldResult, second: str | None, by_id: dict[int, Word]) -> None:
    result.second_value = second
    if same_value(result.value, second, result.kind) and not _lost_currency(result, second):
        return
    if result.kind == "text" and result.value and second and _trim_end(result.value) == _trim_end(second):
        result.value = _trim_end(second)  # one read has the point of the sentence, and the other has not
        return
    chosen = [by_id[i] for i in result.word_ids]
    if result.kind == "text" and second and chosen and _same_lines(chosen, second):
        return
    result.reads_agree = False
    result.status = "check"
    if second is None:
        result.reasons.append("The second read did not find this value.")
    else:
        result.reasons.append(f"The second read found “{second}”.")


def same_value(a: str | None, b: str | None, kind: str) -> bool:
    """Compare two reads. Case does not matter, and a space matters only between two digits.

    For money and numbers, "1,234.50" and "1234.5" are the same. A sign, a percent mark or a different
    currency is a difference.
    """
    if a is None or b is None:
        return a is b
    if kind == "date" and bool(_TIME.search(a)) != bool(_TIME.search(b)):
        a, b = _TIME.sub("", a), _TIME.sub("", b)  # one read can include the time of the date
    if _without_spaces(a) == _without_spaces(b):
        return True
    if kind not in ("money", "number"):
        return False
    number = to_number(a)
    if number is None or number != to_number(b) or ("%" in a) != ("%" in b):
        return False
    # "0042" and "42" are different identifiers. "DR" can be a sign.
    if _zeros(a) != _zeros(b) or a.rstrip().endswith("DR") != b.rstrip().endswith("DR"):
        return False
    return not _different_currency(a, b) and not _different_mark(a, b)


def _zeros(text: str) -> str:
    match = re.search(r"\d+", text)
    return re.match(r"0*(?=\d)", match[0])[0] if match else ""  # type: ignore[index]


def _without_spaces(text: str) -> str:
    """Remove differences that are not an error: spaces, case, and the form of a quote or a dash."""
    text = unicodedata.normalize("NFC", text).translate(_PLAIN).casefold().strip().rstrip(",; ")
    text = re.sub(r"^\((.*%)\)$", r"\1", text)
    # "1 12 2026" and "11 2 2026" are different dates, so a space between digits stays.
    return re.sub(r"(?<!\d)\s+|\s+(?!\d)", "", re.sub(r"\s+", " ", text))


def _same_lines(chosen: list[Word], second: str) -> bool:
    """True when the only difference is a comma or a semicolon that the second read put between two lines."""
    lines: list[list[str]] = []
    for i, word in enumerate(chosen):
        if i and _same_line(chosen[i - 1], word):
            lines[-1].append(word.text)
        else:
            lines.append([word.text])
    parts = [_without_spaces(" ".join(line)) for line in lines]
    if not all(parts):
        return False
    pattern = re.escape(parts[0])
    for left, right in zip(parts, parts[1:], strict=False):
        pattern += ("[,; ]+" if left[-1].isdigit() and right[0].isdigit() else "[,; ]*") + re.escape(right)
    return re.fullmatch(pattern, _without_spaces(second)) is not None


def _different_currency(a: str, b: str) -> bool:
    """True when both reads show a currency and the two do not agree. "$" agrees with "USD" and "CAD"."""
    left, right = ({_CODES.get(m, m) for m in _MARKS.findall(t)} for t in (a, b))
    if not left or not right or left & right:
        return False
    both = left | right
    # Only the shared mark agrees with a code. "USD" and "CAD" do not agree.
    return not any(both <= group and both & {"$", "¥", "kr"} for group in _SHARED)


def _lost_currency(result: FieldResult, second: str | None) -> bool:
    """True when only the second read shows a currency. The OCR or the selection can lose a "€"."""
    if result.kind != "money" or not result.value or not second:
        return False
    return bool(_MARKS.search(second)) and not _MARKS.search(result.value)


def _different_mark(a: str, b: str) -> bool:
    """True for "1.234" and "1,234" or "1234". The point can be a decimal mark that one read lost."""
    found = [_ONE_GROUP.fullmatch(_MARKS.sub("", t).strip(" -−–+()%CDRO")) for t in (a, b)]
    marks = [m[1] if m else None for m in found]
    return "." in marks and marks[0] != marks[1]


def _same_line(a: Word, b: Word) -> bool:
    overlap = min(a.box.y1, b.box.y1) - max(a.box.y0, b.box.y0)
    return a.page == b.page and overlap > 0.5 * min(a.box.y1 - a.box.y0, b.box.y1 - b.box.y0)


def _has_gap(chosen: list[Word]) -> bool:
    """True when a word that the model did not select is between two selected words of one line."""
    pairs = zip(chosen, chosen[1:], strict=False)
    return any(b.id - a.id > 1 and _same_line(a, b) for a, b in pairs)


def _has_loose_part(chosen: list[Word], by_id: dict[int, Word], kind: str) -> bool:
    """True when a digit group, a sign, a currency or a credit mark touches the value but is not selected."""
    first, last = chosen[0], chosen[-1]
    before, after = by_id.get(first.id - 1), by_id.get(last.id + 1)
    # A space in a number is narrow. Half of the line height separates it from a column gap.
    near = 0.5 * (first.box.y1 - first.box.y0)
    if before and _same_line(before, first) and first.box.x0 - before.box.x1 < near:
        # In "May 6, 2027", the comma does not join the day and the year.
        apart = before.text.endswith(",") and not re.match(r"\d{3}(?!\d)", first.text)
        if (_PART_OF_NUMBER.match(before.text) and not apart) or (
            kind == "money" and _MARKS.fullmatch(before.text)
        ):
            return True
    if after and _same_line(last, after) and after.box.x0 - last.box.x1 < near:
        currency = kind == "money" and _MARKS.fullmatch(after.text)
        return bool(_PART_OF_NUMBER.match(after.text) or currency)
    return False


def to_number(text: str) -> Decimal | None:
    """Read a printed number. Return None when the format is not clear, for example "2.260.50"."""
    # "5,900/-" is an Indian price. A star after a price is a note.
    body = re.sub(r"(?<=\d)\s*(?:/-|\*+)$", "", _MARKS.sub(" ", text).strip())
    negative = False
    if body.endswith(("CR", "DR", "OD")):  # OD: an overdraft, a balance below zero
        negative, body = not body.endswith("DR"), body[:-2].strip()
    if body.startswith("(") and body.endswith(")"):
        # Brackets around a percent, for example "Tax (8%)", are not a minus sign.
        negative, body = not body.endswith("%)"), body[1:-1].strip()
    signs = re.match(r"^([-−–+]?)\s*(.*?)\s*([-−–]?)$", body, re.S)
    if signs is None or (signs[1] and signs[3]):
        return None
    negative = negative or signs[1] in ("-", "−", "–") or bool(signs[3])
    match = _NUMBER.fullmatch(signs[2].removesuffix("%").strip())
    if not match:
        return None
    digits = match[0]
    cut = max(digits.rfind("."), digits.rfind(","))
    separators = [c for c in digits if not c.isdigit()]
    # The last mark is a group mark in "1,234", but not in "0.125" or "1,234.567".
    is_group = cut >= 0 and digits[cut] == match["group"] and not digits.startswith("0")
    if cut >= 0 and not is_group and not (len(set(separators)) == 1 and len(separators) > 1):
        whole, decimals = digits[:cut], digits[cut + 1 :]
    else:
        whole, decimals = digits, ""
    number = Decimal(re.sub(r"\D", "", whole) + (f".{decimals}" if decimals else ""))
    return -number if negative else number


def is_date(text: str) -> bool:
    """True for a date, a month with a year, and a period such as "April 1 - June 30, 2028"."""
    period = _PERIOD.fullmatch(text.strip())
    if period and is_date(period[2]):
        year = re.findall(r"\d{4}", period[2])
        return is_date(period[1]) or bool(year and is_date(f"{period[1]} {year[-1]}"))
    clean = re.sub(r"(\d)(?:st|nd|rd|th|er)\b", r"\1", _TIME.sub("", text.strip()), flags=re.I)
    clean = "".join(c for c in unicodedata.normalize("NFD", clean.lower()) if not unicodedata.combining(c))
    parts = [p for p in re.split(r"[\s,./年月日-]+", clean) if p and p not in ("de", "del", "of")]
    if len(parts) > 2 and parts[0][:3] in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
        parts = parts[1:]
    if len(parts) == 2:
        parts.insert(0, "1")  # "March 2027" has no day
        if not re.fullmatch(r"\d{4}", parts[2]) or parts[1].isdecimal():
            return False
    if len(parts) != 3:
        return False
    named = [p for p in parts if p.isalpha()]
    numbers = [int(p) for p in parts if p.isdecimal()]
    if len(named) == 1 and len(numbers) == 2:
        month = _month(named[0])
        if month is None:
            return False
        orders = [(numbers[1], month, numbers[0]), (numbers[0], month, numbers[1])]
    elif len(numbers) == 3:
        a, b, c = numbers
        orders = [(a, b, c), (c, b, a), (c, a, b)]
    else:
        return False
    return any(_valid(*order) for order in orders)


def _month(name: str) -> int | None:
    """Find the month of a full name, or of a short form with 3 letters or more."""
    for month, names in enumerate(_MONTHS, start=1):
        if len(name) >= 3 and any(n.startswith(name) or (len(n) == 3 and name.startswith(n)) for n in names):
            return month
    return None


def _valid(year: int, month: int, day: int) -> bool:
    if 0 <= year < 100:
        year += 2000
    try:
        return 1900 <= date(year, month, day).year <= 2100
    except (ValueError, OverflowError):
        return False


def _check_total(results: list[FieldResult], words: list[Word]) -> None:
    """Compare subtotal + tax with the total, when the document has the three values.

    One or two printed amounts, for example freight and a discount, can explain a difference.
    """
    found: dict[str, FieldResult] = {}
    for result in results:
        name = re.sub(r"[^a-z]+", "", result.name.lower())
        role = {"vat": "tax", "gst": "tax", "salestax": "tax", "totaldue": "total", "grandtotal": "total"}
        found[role.get(name, name)] = result
    parts = [found.get(name) for name in ("subtotal", "tax", "total")]
    if any(p is None or p.value is None or "%" in p.value for p in parts):
        return
    rows = [p for p in parts if p is not None]
    numbers = [to_number(p.value or "") for p in rows]
    if None in numbers:
        return
    subtotal, tax, total = (n for n in numbers if n is not None)
    difference = abs(subtotal + tax - total)
    printed = {abs(n) for word in words if (n := to_number(word.text)) is not None}
    # Two amounts can agree by chance, so only amounts with decimals count.
    amounts = {n for n in printed if n.as_tuple().exponent == -2} - {abs(subtotal), abs(tax), abs(total)}
    pairs = {abs(a + sign * b) for a in amounts for b in amounts if a != b for sign in (1, -1)}
    if difference and difference not in printed | pairs:
        for row in rows:
            row.status = "check"
            row.reasons.append(
                "Subtotal plus tax is not the total, and no printed amount explains the difference."
            )
