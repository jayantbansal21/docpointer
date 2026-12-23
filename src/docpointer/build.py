"""Copies the selected words into values and marks each value that a person must check."""

import re
from datetime import date
from decimal import Decimal

from .types import Box, FieldResult, FieldSpec, Word

_MARKS = re.compile(r"[$€£¥₹]|\b[A-Z]{3}\b|\bRs\.?")
_ONE_GROUP = re.compile(r"\d{1,3}([.,])\d{3}")
_NUMBER = re.compile(
    r"\d{1,3}(?P<group>[,.' ’])\d{3}(?:(?P=group)\d{3})*(?:(?!(?P=group))[.,]\d{1,4})?"  # 1,234.56
    r"|\d{1,2}(?:,\d{2})+,\d{3}(?:\.\d{1,2})?"  # 12,34,567.00
    r"|\d+(?:[.,]\d{1,4})?"  # 1234.56
)
_PART_OF_NUMBER = re.compile(r"^[-−–+(]?[$€£¥₹]?[\d.,]*[)]?-?$|^(?:CR|DR)$")
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def build_fields(
    words: list[Word],
    fields: list[FieldSpec],
    selected: list[list[int]],
    second: list[str | None],
    check_below: float,
) -> list[FieldResult]:
    by_id = {word.id: word for word in words}
    results = [_build(f, ids, by_id, check_below) for f, ids in zip(fields, selected, strict=True)]
    for result, value in zip(results, second, strict=True):
        _compare(result, value)
    _check_total(results, words)
    return results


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
    value = " ".join(word.text for word in chosen)
    reasons = [
        f"The OCR is not sure about “{word.text}” (score {word.score:.2f})."
        for word in chosen
        if word.score < check_below
    ]
    if len({word.page for word in chosen}) > 1:
        reasons.append("The words are on different pages.")
    elif _has_gap(chosen, by_id):
        reasons.append("The words are not next to each other.")
    if field.kind in ("money", "number"):
        if to_number(value) is None:
            reasons.append("This does not have the format of a number.")
        if _has_loose_part(chosen, by_id):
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


def _compare(result: FieldResult, second: str | None) -> None:
    result.second_value = second
    if same_value(result.value, second, result.kind):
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
    if _without_spaces(a) == _without_spaces(b):
        return True
    if kind not in ("money", "number"):
        return False
    number = to_number(a)
    if number is None or number != to_number(b) or ("%" in a) != ("%" in b):
        return False
    return not _different_currency(a, b) and not _different_mark(a, b)


def _without_spaces(text: str) -> str:
    # "1 12 2026" and "11 2 2026" are different dates, so a space between digits stays.
    return re.sub(r"(?<!\d)\s+|\s+(?!\d)", "", re.sub(r"\s+", " ", text.casefold()))


# "$" and "¥" belong to more than one currency.
_CODES = {"€": "EUR", "£": "GBP", "₹": "INR", "Rs": "INR", "Rs.": "INR", "¥": "¥", "$": "$"}


def _different_currency(a: str, b: str) -> bool:
    """True when both reads show a currency and the two do not agree. "$" agrees with "USD" and "CAD"."""
    left, right = ({_CODES.get(m, m) for m in _MARKS.findall(t)} for t in (a, b))
    if not left or not right or left & right:
        return False
    both = left | right
    if "$" in both and all(m == "$" or m.endswith("D") for m in both):
        return False
    return not ("¥" in both and both <= {"¥", "JPY", "CNY"})


def _different_mark(a: str, b: str) -> bool:
    """True for "1.234" and "1,234" or "1234". The point can be a decimal mark that one read lost."""
    found = [_ONE_GROUP.fullmatch(_MARKS.sub("", t).strip(" -−–+()%CDR")) for t in (a, b)]
    marks = [m[1] if m else None for m in found]
    return "." in marks and marks[0] != marks[1]


def _same_line(a: Word, b: Word) -> bool:
    overlap = min(a.box.y1, b.box.y1) - max(a.box.y0, b.box.y0)
    return a.page == b.page and overlap > 0.5 * min(a.box.y1 - a.box.y0, b.box.y1 - b.box.y0)


def _has_gap(chosen: list[Word], by_id: dict[int, Word]) -> bool:
    """True when a word that the model did not select is between two selected words of one line."""
    pairs = zip(chosen, chosen[1:], strict=False)
    return any(b.id - a.id > 1 and _same_line(a, b) for a, b in pairs)


def _has_loose_part(chosen: list[Word], by_id: dict[int, Word]) -> bool:
    """True when a digit group, a sign or a credit mark touches the value but is not selected."""
    first, last = chosen[0], chosen[-1]
    before, after = by_id.get(first.id - 1), by_id.get(last.id + 1)
    # A space in a number is narrow. Half of the line height separates it from a column gap.
    near = 0.5 * (first.box.y1 - first.box.y0)
    if before and _same_line(before, first) and first.box.x0 - before.box.x1 < near:
        if _PART_OF_NUMBER.match(before.text):
            return True
    if after and _same_line(last, after) and after.box.x0 - last.box.x1 < near:
        return bool(_PART_OF_NUMBER.match(after.text))
    return False


def to_number(text: str) -> Decimal | None:
    """Read a printed number. Return None when the format is not clear, for example "2.260.50"."""
    body = _MARKS.sub(" ", text).strip()
    negative = False
    if body.endswith(("CR", "DR")):
        negative, body = body.endswith("CR"), body[:-2].strip()
    if body.startswith("(") and body.endswith(")"):
        negative, body = True, body[1:-1].strip()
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
    clean = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", text.strip(), flags=re.I)
    parts = [p for p in re.split(r"[\s,./-]+", clean) if p]
    if parts and parts[0].lower()[:3] in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
        parts = parts[1:]
    if len(parts) != 3:
        return False
    named = [p for p in parts if p.isalpha()]
    numbers = [int(p) for p in parts if p.isdecimal()]
    if len(named) == 1 and len(numbers) == 2 and named[0].lower()[:3] in _MONTHS:
        month = _MONTHS.index(named[0].lower()[:3]) + 1
        orders = [(numbers[1], month, numbers[0]), (numbers[0], month, numbers[1])]
    elif len(numbers) == 3:
        a, b, c = numbers
        orders = [(a, b, c), (c, b, a), (c, a, b)]
    else:
        return False
    return any(_valid(*order) for order in orders)


def _valid(year: int, month: int, day: int) -> bool:
    if 0 <= year < 100:
        year += 2000
    try:
        return 1900 <= date(year, month, day).year <= 2100
    except (ValueError, OverflowError):
        return False


def _check_total(results: list[FieldResult], words: list[Word]) -> None:
    """Compare subtotal + tax with the total, when the document has the three values.

    A printed amount, for example freight or a discount, can explain a difference.
    """
    found: dict[str, FieldResult] = {}
    for result in results:
        name = re.sub(r"[^a-z]+", "", result.name.lower())
        role = {"vat": "tax", "gst": "tax", "salestax": "tax", "totaldue": "total", "grandtotal": "total"}
        found[role.get(name, name)] = result
    parts = [found.get(name) for name in ("subtotal", "tax", "total")]
    if any(p is None or p.value is None for p in parts):
        return
    rows = [p for p in parts if p is not None]
    numbers = [to_number(p.value or "") for p in rows]
    if None in numbers:
        return
    subtotal, tax, total = (n for n in numbers if n is not None)
    difference = abs(subtotal + tax - total)
    printed = {abs(n) for word in words if (n := to_number(word.text)) is not None}
    if difference and difference not in printed:
        for row in rows:
            row.status = "check"
            row.reasons.append(
                "Subtotal plus tax is not the total, and no printed amount explains the difference."
            )
