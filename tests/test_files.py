import io

import pytest
from PIL import Image

from docpointer.config import Settings
from docpointer.files import check_file, load_pages, preview
from docpointer.types import ExtractionError

SETTINGS = Settings(_env_file=None, max_file_bytes=200_000, max_pixels=1_000_000)


def encode(image: Image.Image, kind: str, **options: object) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, kind, **options)
    return buffer.getvalue()


def pdf(pages: int) -> bytes:
    blank = [Image.new("RGB", (200, 300), "white") for _ in range(pages)]
    return encode(blank[0], "PDF", save_all=True, append_images=blank[1:])


def code_of(data: bytes) -> str:
    with pytest.raises(ExtractionError) as caught:
        load_pages(data, SETTINGS)
    assert not caught.value.retryable
    return caught.value.code


def test_type_comes_from_the_content():
    white = Image.new("RGB", (50, 50), "white")
    assert check_file(encode(white, "PNG"), SETTINGS) == "image/png"
    assert check_file(encode(white, "JPEG"), SETTINGS) == "image/jpeg"
    assert check_file(pdf(3), SETTINGS) == "application/pdf"


def test_refused_files():
    good = encode(Image.effect_noise((200, 200), 50), "PNG")
    assert code_of(b"") == "unsupported_file"
    assert code_of(b"GIF89a....") == "unsupported_file"
    assert code_of(b"x" * 200_001) == "file_too_large"
    assert code_of(encode(Image.new("L", (1001, 1000)), "PNG")) == "image_too_large"
    assert code_of(pdf(4)) == "too_many_pages"
    assert code_of(b"%PDF-1.7 nothing here") == "broken_file"
    assert code_of(b"\x89PNG\r\n\x1a\n nothing here") == "broken_file"
    assert code_of(good[: len(good) // 2]) == "broken_file"


def test_transparent_background_becomes_white():
    page = load_pages(encode(Image.new("RGBA", (10, 10), (0, 0, 0, 0)), "PNG"), SETTINGS)[0]
    assert page.getpixel((5, 5)) == (255, 255, 255)


def test_photo_rotation_is_applied():
    exif = Image.Exif()
    exif[0x0112] = 6
    assert load_pages(encode(Image.new("RGB", (40, 20)), "JPEG", exif=exif), SETTINGS)[0].size == (20, 40)


def test_large_photo_becomes_smaller():
    settings = SETTINGS.model_copy(update={"max_pixels": 20_000_000})
    for kind in ("PNG", "JPEG"):
        assert load_pages(encode(Image.new("RGB", (5000, 2500), "white"), kind), settings)[0].size == (
            2500,
            1250,
        )


def test_phone_photo_with_two_pictures():
    image = Image.new("RGB", (50, 40), "white")
    data = encode(image, "MPO", save_all=True, append_images=[image])
    assert check_file(data, SETTINGS) == "image/jpeg"
    assert load_pages(data, SETTINGS)[0].size == (50, 40)


def test_photo_turns_as_the_camera_says():
    exif = Image.Exif()
    exif[0x0112] = 6
    assert load_pages(encode(Image.new("RGB", (50, 40)), "JPEG", exif=exif), SETTINGS)[0].size == (40, 50)


def test_check_does_not_open_a_pdf():
    # PDFium can need gigabytes to open a small file, and the API process has no memory limit.
    assert check_file(b"%PDF-1.7 nothing here", SETTINGS) == "application/pdf"


def test_damaged_png_with_a_good_signature():
    data = encode(Image.new("RGB", (50, 50)), "PNG")[:30]
    with pytest.raises(ExtractionError, match="damaged"):
        check_file(data, SETTINGS)


def test_16_bit_gray_keeps_its_contrast():
    image = Image.new("I;16", (2, 1))
    image.putpixel((0, 0), 0x1000)
    image.putpixel((1, 0), 0xF000)
    page = load_pages(encode(image, "PNG"), SETTINGS)[0]
    assert (page.getpixel((0, 0)), page.getpixel((1, 0))) == ((16,) * 3, (240,) * 3)


@pytest.mark.parametrize(
    ("size", "shown"), [((2800, 2000), (1400, 1000)), ((800, 4000), (600, 3000)), ((300, 900), (300, 900))]
)
def test_preview_size(size: tuple[int, int], shown: tuple[int, int]) -> None:
    page = preview(Image.new("RGB", size), 1)
    assert (page.width, page.height) == shown
