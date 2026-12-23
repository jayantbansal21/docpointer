"""Random inputs for the value checks. The model can select any words and return any text."""

import random

import pytest

from docpointer.build import build_fields
from docpointer.types import Box, FieldSpec, Kind, Word

PARTS = (
    "n/a - $ € 1,234.50 1.234,50 (45.00) 2026 年 3 月 31 日 Total: 19% CR Ltd. , ; · 10:15 AM Mar / () ( ) "
    "0042 ٣ ² ½ É \u200b 円 Rs. /-"
).split(" ")
KINDS: list[Kind] = ["text", "money", "date", "number"]


def random_word(pick: random.Random, number: int) -> Word:
    x, y = pick.random() * 0.8, pick.random() * 0.8
    box = Box(x0=x, y0=y, x1=x + 0.1, y1=y + 0.02)
    return Word(id=number, text=pick.choice(PARTS), page=pick.randint(1, 2), score=pick.random(), box=box)


def random_text(pick: random.Random) -> str | None:
    text = pick.choice([" ", "", "\n", ", "]).join(pick.choices(PARTS, k=pick.randint(1, 4)))
    return pick.choice([None, "", text, text])


@pytest.mark.parametrize("seed", range(20))
def test_no_input_stops_the_checks(seed: int) -> None:
    pick = random.Random(seed)  # noqa: S311
    for _ in range(300):
        words = [random_word(pick, i) for i in range(1, pick.randint(2, 12))]
        fields = [FieldSpec(name=kind, kind=kind) for kind in KINDS]
        ids = [[pick.randint(1, 13) for _ in range(pick.randint(0, 4))] for _ in fields]
        second = [random_text(pick) for _ in fields]
        for result, chosen in zip(build_fields(words, fields, ids, second, 0.8), ids, strict=True):
            assert result.status == "check" or result.reads_agree
            assert result.status != "ok" or (result.value and set(result.word_ids) == set(chosen))


@pytest.mark.parametrize("kind", KINDS)
def test_only_the_second_read_finds_a_value(kind: Kind) -> None:
    result = build_fields([], [FieldSpec(name="x", kind=kind)], [[]], ["Oak"], 0.8)[0]
    assert (result.value, result.second_value, result.status) == (None, "Oak", "check")
