from decimal import Decimal

import pytest

from docpointer.build import build_fields, is_date, same_value, to_number
from docpointer.types import Box, FieldResult, FieldSpec, Kind, Word


def line(*items: tuple[str, float], y: float = 0.1, first: int = 1, score: float = 0.99) -> list[Word]:
    """Words of one line. Each item is (text, left edge). A character is 0.01 wide."""
    return [
        Word(id=i, text=t, page=1, box=Box(x0=x, y0=y, x1=x + 0.01 * len(t), y1=y + 0.02), score=score)
        for i, (t, x) in enumerate(items, start=first)
    ]


def text_of(words: list[Word], ids: list[int]) -> str | None:
    return " ".join(w.text for w in words if w.id in ids) or None


def one(words: list[Word], ids: list[int], kind: Kind = "money") -> FieldResult:
    second = text_of(words, ids)  # the second read agrees
    return build_fields(words, [FieldSpec(name="x", kind=kind)], [ids], [second], 0.8)[0]


@pytest.mark.parametrize(
    ("text", "number"),
    [
        ("$1,740.40", "1740.40"), ("1.740,40 €", "1740.40"), ("1 740,40", "1740.40"), ("EUR 12", "12"),
        ("1,234", "1234"), ("1.234.567", "1234567"), ("45.1", "45.1"), ("12,34,567.00", "1234567.00"),
        ("(25.00)", "-25.00"), ("- $ 50.00", "-50.00"), ("$-50.00", "-50.00"), ("50.00-", "-50.00"),
        ("50.00 CR", "-50.00"), ("19 %", "19"), ("(5.5%)", "5.5"), ("US$600.00", "600"), ("USD5.00", "5"),
        ("R$ 12,50", "12.5"), ("120 kr", "120"), ("49,90 zł", "49.9"), ("₩5,000", "5000"), ("$.50", "0.5"),
        ("Rs. 5,900/-", "5900"), ("45.00*", "45"), ("132,000円", "132000"), ("Rs. 500", "500"),
        ("1234.56", "1234.56"),
    ],
)  # fmt: skip
def test_numbers(text: str, number: str):
    assert to_number(text) == Decimal(number)


@pytest.mark.parametrize(
    "text",
    ["2.260.50", "1,74O.40", "~45.10", "Total 5", "", "$", "1,23.45", "1..5", "-5-", "INV 500", "TPH 4826"],
)
def test_not_a_number(text: str):
    assert to_number(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "14 March 2027",
        "Mar 14, 2027",
        "2027-03-14",
        "14/03/2027",
        "03/14/27",
        "14.03.2027",
        "Mon 14th Mar 2027",
        "6 mai 2027",
        "6. März 2027",
        "1er août 2027",
        "6 de mayo de 2027",
        "March 2027",
        "Sept. 5, 2027",
        "08/21/2027 11:26 AM",
        "2027-08-21T11:26:09",
        "2027年3月6日",
        "Mar 2027",
        "1 Mar 2028 - 31 Mar 2028",
        "April 1 – June 30, 2028",
    ],
)
def test_dates(text: str):
    assert is_date(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "14 Moon 2027",
        "32/13/2027",
        "31 February 2027",
        "2027",
        "14 March",
        "1 2 3 4",
        "03 2027",
        "ma 2027",
        "Oak - 1 May 2027",
    ],
)
def test_not_a_date(text: str):
    assert not is_date(text)


def test_value_is_the_text_of_the_words():
    result = one(line(("Total", 0.1), ("USD", 0.6), ("9.50", 0.64)), [3, 2, 3])
    assert (result.value, result.word_ids, result.status) == ("USD 9.50", [2, 3], "ok")
    assert result.box == Box(x0=0.6, y0=0.1, x1=0.68, y1=0.12000000000000001)


def test_nothing_selected():
    result = one(line(("Total", 0.1)), [])
    assert (result.status, result.value, result.reasons) == ("not_found", None, [])


def test_unknown_word_number_gives_no_value():
    result = one(line(("9.50", 0.1)), [1, 99])
    assert (result.status, result.value) == ("check", None)


def test_low_score_and_bad_format():
    assert "not sure" in one(line(("9.50", 0.1), score=0.79), [1]).reasons[0]
    assert one(line(("2.260.50", 0.1)), [1]).status == "check"
    assert one(line(("soon", 0.1)), [1], "date").status == "check"


def test_gap_between_words_of_one_line():
    words = line(("Oak", 0.1), ("and", 0.14), ("Son", 0.18))
    assert one(words, [1, 3], "text").reasons == ["The words are not next to each other."]
    two_lines = line(("12", 0.1), ("Oak", 0.13), ("Paid", 0.7)) + line(("Leeds", 0.1), y=0.13, first=4)
    assert one(two_lines, [1, 2, 4], "text").status == "ok"


def test_part_of_a_number_that_is_not_selected():
    assert one(line(("1", 0.1), ("240.50", 0.115)), [2]).status == "check"
    assert one(line(("-", 0.1), ("50.00", 0.115)), [2]).status == "check"
    assert one(line(("50.00", 0.1), ("CR", 0.155)), [1]).status == "check"
    assert one(line(("2", 0.1), ("240.50", 0.4)), [2]).status == "ok"


@pytest.mark.parametrize(("total", "status"), [("11.00", "ok"), ("17.00", "check")])
def test_total(total: str, status: str):
    words = line(("10.00", 0.1)) + line(("1.00", 0.1), y=0.2, first=2) + line((total, 0.1), y=0.3, first=3)
    fields = [FieldSpec(name=n, kind="money") for n in ("Subtotal", "Tax", "Total due")]
    results = build_fields(words, fields, [[1], [2], [3]], [w.text for w in words[:3]], 0.8)
    assert {r.status for r in results} == {status}


def test_printed_amount_explains_the_total():
    words = line(("10.00", 0.1)) + line(("1.00", 0.1), y=0.2, first=2) + line(("17.00", 0.1), y=0.3, first=3)
    words += line(("Freight", 0.1), ("$6.00", 0.5), y=0.4, first=4)
    fields = [FieldSpec(name=n, kind="money") for n in ("Subtotal", "Tax", "Total due")]
    assert {
        r.status for r in build_fields(words, fields, [[1], [2], [3]], [w.text for w in words[:3]], 0.8)
    } == {"ok"}


@pytest.mark.parametrize(
    ("kind", "a", "b", "same"),
    [
        ("text", None, None, True),
        ("text", "5", None, False),
        ("text", None, "5", False),
        ("text", "ACME Ltd", "Acme Ltd", True),
        ("text", "F270340", "F27/0340", False),
        ("text", "0012345", "12345", False),
        ("text", "INV 1001", "ABC 1001", False),
        ("text", "1.10", "1.1", False),
        ("date", "04.10.-22.10.2027", "04.10. - 22.10.2027", True),
        ("date", "15 April2028", "15 April 2028", True),
        ("date", "1 12 2026", "11 2 2026", False),
        ("money", "$1,920.00", "1920.00", True),
        ("money", "1 920,00 €", "1920,00 €", True),
        ("money", "(25.00)", "-25.00", True),
        ("money", "Rs. 500", "₹500", True),
        ("money", "$5.00", "5.00 USD", True),
        ("money", "53,568.00", "$3,568.00", False),
        ("money", "$50.00", "-$50.00", False),
        ("money", "2.260.50", "2,260.50", False),
        ("money", "$100.00", "€100.00", False),
        ("money", "USD 100", "EUR 100", False),
        ("money", "1.234", "1,234", False),
        ("money", "$1.234", "1,234 USD", False),
        ("number", "0.125", "125", False),
        ("number", "1,234.567", "1,234,567", False),
        ("number", "5%", "5", False),
        ("number", "1,234", "1234", True),
        ("number", "2.500", "2500", False),
        ("money", "1.234 CR", "1,234 CR", False),
        ("money", "€5", "5 USD", False),
        ("money", "£5", "5 EUR", False),
        ("money", "EUR 5", "$5", False),
        ("money", "€5", "5 EUR", True),
        ("money", "¥500", "JPY 500", True),
        ("money", "US$5", "$5", True),
        ("money", "US$5", "C$5", False),
        ("money", "US$5", "5 EUR", False),
        ("money", "USD 5", "CAD 5", False),
        ("money", "AED 5", "$5", False),
        ("money", "120 kr", "SEK 120", True),
        ("money", "5.00", "5.00 DR", False),
        ("number", "42", "0042", False),
        ("number", "500", "INV 500", False),
        ("number", "(5.5%)", "5.5%", True),
        ("text", "(5.5%)", "5.5%", True),
        ("text", "O'Hara", "O’Hara", True),
        ("text", "A–12", "A-12", True),
        ("text", "Portland,", "Portland", True),
        ("date", "3 Mar 2026", "3 Mar 2026 10:15 AM", True),
        ("date", "3 Mar 2026", "3 Mar 2027 10:15 AM", False),
        ("date", "3 Mar 2026 10:15", "3 Mar 2026 10:45", False),
        ("text", "Acme Inc", "Acme, Inc", False),
    ],
)
def test_same_value(kind: str, a: str | None, b: str | None, same: bool):
    assert same_value(a, b, kind) is same


def test_second_read_never_becomes_the_value():
    words, fields = line(("53,568.00", 0.1)), [FieldSpec(name="x", kind="money")]
    wrong = build_fields(words, fields, [[1]], ["$3,568.00"], 0.8)[0]
    assert (wrong.value, wrong.second_value, wrong.status) == ("53,568.00", "$3,568.00", "check")
    assert not wrong.reads_agree
    assert wrong.reasons == ["The second read found “$3,568.00”."]
    missed = build_fields(words, fields, [[]], ["$3,568.00"], 0.8)[0]
    assert (missed.value, missed.status) == (None, "check")
    alone = build_fields(words, fields, [[1]], [None], 0.8)[0]
    assert (alone.value, alone.status) == ("53,568.00", "check")


def test_very_large_number_is_not_a_date():
    assert not is_date("12-34-5678901234")


def test_a_comma_between_two_lines_is_not_a_difference():
    words = line(("12", 0.1), ("Oak", 0.13)) + line(("Leeds", 0.1), y=0.13, first=3)
    fields = [FieldSpec(name="x", kind="text")]

    def status(second: str) -> str:
        return build_fields(words, fields, [[1, 2, 3]], [second], 0.8)[0].status

    assert [status(s) for s in ("12 Oak, Leeds", "12 Oak\nLeeds", "12 Oak; Leeds")] == ["ok"] * 3
    assert [status(s) for s in ("12, Oak Leeds", "12 Oak - Leeds", "12 Oak, Leed")] == ["check"] * 3
    prices = line(("8.38", 0.5)) + line(("7.50", 0.5), y=0.13, first=2)
    assert build_fields(prices, fields, [[1, 2]], ["8.38, 7.50"], 0.8)[0].status == "ok"
    assert build_fields(prices, fields, [[1, 2]], ["8.387.50"], 0.8)[0].status == "check"


def test_a_year_after_a_day_is_complete():
    words = line(("May", 0.1), ("6,", 0.14), ("2027", 0.165))
    assert one(words, [3], "number").status == "ok"
    assert one(line(("1,", 0.1), ("234.50", 0.125)), [2]).status == "check"


def test_two_printed_amounts_explain_the_total():
    def statuses(total: str) -> set[str]:
        texts = ["600.00", "43.20", total, "-60.00", "42.00"]
        words = [w for i, t in enumerate(texts, start=1) for w in line((t, 0.1), y=0.1 * i, first=i)]
        fields = [FieldSpec(name=n, kind="money") for n in ("Subtotal", "Tax", "Total")]
        return {r.status for r in build_fields(words, fields, [[1], [2], [3]], texts[:3], 0.8)}

    assert statuses("625.20") == {"ok"}
    assert statuses("652.20") == {"check"}


def test_a_printed_dash_or_na_is_no_value():
    words = line(("Due", 0.1), ("n/a", 0.2))
    result = build_fields(words, [FieldSpec(name="x", kind="date")], [[2]], ["N/A"], 0.8)[0]
    assert (result.value, result.second_value, result.status) == (None, None, "not_found")


def test_japanese_characters_have_no_space():
    items = [("2026", 0.1), ("年", 0.14), ("3", 0.15), ("月", 0.16), ("31", 0.17), ("日", 0.19)]
    assert one(line(*items), [1, 2, 3, 4, 5, 6], "date").value == "2026年3月31日"
    assert one(line(*items), [1, 2, 3, 4, 5, 6], "date").status == "ok"


@pytest.mark.parametrize(
    ("printed", "kind", "value"),
    [
        ("PX-7719,", "text", "PX-7719"),
        ("HF/2027/88;", "text", "HF/2027/88"),
        ("Oak Ltd.", "text", "Oak Ltd."),
        ("$2,838.00,", "money", "$2,838.00"),
        ("18 Jan 2027.", "date", "18 Jan 2027"),
        ("(20-Aug-2026)", "date", "20-Aug-2026"),
        ("(45.00)", "money", "(45.00)"),
        ("Oak (North)", "text", "Oak (North)"),
        ("Thornquist Ltd.", "text", "Thornquist Ltd."),
        ("5.", "text", "5."),
        ("b)", "text", "b)"),
        ("500.", "money", "500"),
        ("(4-May-2027).", "date", "4-May-2027"),
    ],
)
def test_marks_of_the_sentence_are_not_a_part_of_the_value(printed: str, kind: Kind, value: str):
    result = one(line((printed, 0.1)), [1], kind)
    assert (result.value, result.status) == (value, "ok")


@pytest.mark.parametrize(
    ("text", "second", "status"),
    [("460,35", "460,35 €", "check"), ("460,35 €", "460,35", "ok"), ("460,35", "460,35", "ok")],
)
def test_a_currency_that_only_the_second_read_finds(text: str, second: str, status: str) -> None:
    words = [Word(id=1, text=text, page=1, box=Box(x0=0.1, y0=0.1, x1=0.3, y1=0.12), score=0.99)]
    result = build_fields(words, [FieldSpec(name="Total", kind="money")], [[1]], [second], 0.8)[0]
    assert (result.value, result.status) == (text, status)


def test_an_overdraft_mark_that_is_not_selected_gives_a_check() -> None:
    assert one(line(("111.45", 0.1), ("OD", 0.165)), [1], "money").status == "check"
    assert one(line(("111.45", 0.1), ("OD", 0.165)), [1, 2], "money").status == "ok"
    assert to_number("111.45 OD") == Decimal("-111.45")
    assert not same_value("111.45", "111.45 OD", "money")


def test_a_currency_word_that_is_not_selected_gives_a_check() -> None:
    words = line(("GBP", 0.1), ("4,442.49", 0.135))
    assert one(words, [2], "money").status == "check"
    assert one(words, [1, 2], "money").status == "ok"
    assert one(words, [2], "number").status == "ok"


@pytest.mark.parametrize(
    ("printed", "second", "value", "status"),
    [
        ("WX/G/118.", "WX/G/118", "WX/G/118", "ok"),
        ("2207)", "2207", "2207", "ok"),
        ("2207", "2207.", "2207", "ok"),
        ("Ltd.", "Ltd", "Ltd.", "check"),
        ("n/a,", None, None, "not_found"),
    ],
)
def test_one_read_has_the_mark_of_a_sentence(
    printed: str, second: str | None, value: str | None, status: str
) -> None:
    result = build_fields(line((printed, 0.1)), [FieldSpec(name="x")], [[1]], [second], 0.8)[0]
    assert (result.value, result.status) == (value, status)


def test_a_period_in_brackets_keeps_its_brackets() -> None:
    words = line(("(1 May 2026) - (3 May 2026)", 0.1))
    assert one(words, [1], "date").value == "(1 May 2026) - (3 May 2026)"
