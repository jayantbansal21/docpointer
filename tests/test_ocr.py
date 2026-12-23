import pytest
from PIL import Image, ImageDraw, ImageFont

from docpointer.ocr import _in_reading_order, _join_characters, _Piece, _split_label, read_words
from docpointer.types import ExtractionError


def piece(text: str, x: float, y: float) -> _Piece:
    return _Piece(text, x, y, x + 10 * len(text), y + 20, 0.9)


def texts(pieces: list[_Piece]) -> list[str]:
    return [p.text for p in pieces]


def test_label_and_value_are_split():
    assert texts(_split_label(piece("Total:$45.10", 0, 0))) == ["Total:", "$45.10"]
    assert texts(_split_label(piece("No.:A-17", 0, 0))) == ["No.:", "A-17"]
    left, right = _split_label(piece("Total:$45.10", 0, 0))
    assert left.x1 == right.x0 == 60


def test_other_text_with_a_colon_is_not_split():
    for text in ("14:30", "Total:", "https://example.com", "$45.10"):
        assert texts(_split_label(piece(text, 0, 0))) == [text]


def test_reading_order_accepts_a_small_tilt():
    pieces = [piece("$9.00", 300, 6), piece("Total", 0, 0), piece("Tax", 0, 30), piece("$1.00", 300, 35)]
    assert texts(_in_reading_order(pieces)) == ["Total", "$9.00", "Tax", "$1.00"]


def test_real_page():
    image = Image.new("RGB", (900, 300), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(36)
    draw.text((40, 40), "Total due", font=font, fill="black")
    draw.text((600, 40), "$1,740.40", font=font, fill="black")
    words = read_words([image, image])
    assert [w.text for w in words] == ["Total", "due", "$1,740.40"] * 2
    assert [w.id for w in words] == [1, 2, 3, 4, 5, 6]
    assert [w.page for w in words] == [1, 1, 1, 2, 2, 2]
    assert 0.6 < words[2].box.x0 < 0.7
    assert read_words([Image.new("RGB", (200, 200), "white")]) == []


def invoice() -> Image.Image:
    image = Image.new("RGB", (1200, 900), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(34)
    rows = [
        ("Subtotal amount", "$1,240.00"),
        ("Sales tax amount", "$96.00"),
        ("Total amount due", "$1,336.00"),
    ]
    for i, (label, value) in enumerate(rows):
        draw.text((100, 380 + 60 * i), label, font=font, fill="black")
        draw.text((900, 380 + 60 * i), value, font=font, fill="black")
    return image


@pytest.mark.parametrize("angle", [0, 5, -5, 12, 90, 180, 270])
def test_a_tilted_or_turned_page_becomes_straight(angle: int):
    pages = [invoice().rotate(angle, Image.Resampling.BICUBIC, expand=True, fillcolor="white")]
    words = read_words(pages)
    text = " ".join(w.text for w in words)
    assert text == "Subtotal amount $1,240.00 Sales tax amount $96.00 Total amount due $1,336.00"
    total = words[-1].box
    crop = pages[0].crop((
        int(total.x0 * pages[0].width) - 9, int(total.y0 * pages[0].height) - 9,
        int(total.x1 * pages[0].width) + 9, int(total.y1 * pages[0].height) + 9,
    ))  # fmt: skip
    assert [w.text for w in read_words([crop])] == ["$1,336.00"]


def test_digits_of_a_japanese_line_are_joined():
    pieces = [_Piece(c, 20 * i, 0, 20 * i + 18, 20, 0.9) for i, c in enumerate("2026年3月")]
    assert texts(_join_characters(pieces)) == ["2026年3月"]
    colon = [_Piece(c, 20 * i, 0, 20 * i + 18, 20, 0.9) for i, c in enumerate("番号:SK-7")]
    assert texts(_join_characters(colon)) == ["番", "号", ":", "SK-7"]


def test_a_page_of_an_extreme_shape_gives_a_clear_error():
    with pytest.raises(ExtractionError) as error:
        read_words([Image.new("RGB", (10000, 10), "white")])
    assert error.value.code == "broken_file"
