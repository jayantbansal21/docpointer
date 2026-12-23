"""Checks an uploaded file and turns it into page images."""

import base64
import io
import struct
import threading
import warnings

import numpy as np
import pypdfium2 as pdfium
from PIL import Image, ImageOps

from .config import Settings
from .types import ExtractionError, Page

PDF_LONG_SIDE = 2000  # pixels, near 170 dpi for A4
IMAGE_LONG_SIDE = 2500  # a larger photo costs memory and money, and does not help the OCR
PREVIEW_LONG_SIDE = 1400
PREVIEW_SHORT_SIDE = 600

_IMAGE_TYPES = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "MPO": "image/jpeg",
}  # MPO: a phone photo with a second picture
_pdfium_lock = threading.Lock()  # PDFium is not thread-safe


def check_file(data: bytes, settings: Settings) -> str:
    """Return the media type, or raise. The API calls this, so it must be fast and use little memory.

    It does not open a PDF. A small PDF can expand to gigabytes when PDFium opens it, so only the
    pipeline process does that.
    """
    if len(data) > settings.max_file_bytes:
        limit = settings.max_file_bytes // (1024 * 1024)
        raise ExtractionError("file_too_large", f"The file is larger than {limit} MB.")
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
        with _open_image(data) as image:
            _check_pixels(*image.size, settings)
            return _IMAGE_TYPES[image.format or ""]
    raise ExtractionError("unsupported_file", "Use a PDF, PNG or JPEG file.")


def load_pages(data: bytes, settings: Settings) -> list[Image.Image]:
    if check_file(data, settings) == "application/pdf":
        return _render_pdf(data, settings)
    try:
        with _open_image(data) as image:
            image.draft("RGB", (IMAGE_LONG_SIDE, IMAGE_LONG_SIDE))  # a large JPEG opens at a smaller size
            image.load()
            page = _to_8_bit(image).convert("RGBA" if image.has_transparency_data else "RGB")
            page.thumbnail((IMAGE_LONG_SIDE, IMAGE_LONG_SIDE))  # before the steps that copy the image
            page.info["exif"] = image.info.get("exif", b"")
            return [_flatten(ImageOps.exif_transpose(page))]
    except (
        OSError,
        ValueError,
        SyntaxError,
        TypeError,
        struct.error,
    ) as error:  # the last two: bad EXIF data
        raise ExtractionError("broken_file", "The image is damaged.") from error


def preview(image: Image.Image, number: int) -> Page:
    small = image.copy()
    # A till receipt is tall and narrow. With a limit for the long side only, nobody can read its text.
    scale = max(PREVIEW_LONG_SIDE / max(small.size), PREVIEW_SHORT_SIDE / min(small.size))
    small.thumbnail((round(small.width * scale), round(small.height * scale)))
    buffer = io.BytesIO()
    small.save(buffer, "JPEG", quality=80)
    encoded = base64.b64encode(buffer.getvalue()).decode()
    return Page(
        number=number, width=small.width, height=small.height, preview=f"data:image/jpeg;base64,{encoded}"
    )


def _open_image(data: bytes) -> Image.Image:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)  # max_pixels is stricter
            return Image.open(io.BytesIO(data), formats=("PNG", "JPEG"))
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
        raise ExtractionError("broken_file", "The image is damaged.") from error


def _check_pixels(width: int, height: int, settings: Settings) -> None:
    if width * height > settings.max_pixels:
        limit = settings.max_pixels // 1_000_000
        raise ExtractionError("image_too_large", f"The image has more than {limit} million pixels.")


def _to_8_bit(image: Image.Image) -> Image.Image:
    """Scale a 16-bit gray image. A plain conversion makes almost each pixel white."""
    if image.mode.startswith("I;16"):
        return Image.fromarray((np.asarray(image) >> 8).astype(np.uint8))
    return image


def _flatten(image: Image.Image) -> Image.Image:
    """Put a transparent image on white. A plain conversion makes the background black."""
    if image.has_transparency_data:
        rgba = image.convert("RGBA")
        white = Image.new("RGBA", rgba.size, "white")
        return Image.alpha_composite(white, rgba).convert("RGB")
    return image.convert("RGB")


def _check_page_count(count: int, settings: Settings) -> None:
    if count == 0:
        raise ExtractionError("broken_file", "The PDF has no pages.")
    if count > settings.max_pages:
        raise ExtractionError(
            "too_many_pages", f"The PDF has {count} pages. The limit is {settings.max_pages}."
        )


def _render_pdf(data: bytes, settings: Settings) -> list[Image.Image]:
    with _pdfium_lock:
        document = _open_pdf(data)
        try:
            _check_page_count(len(document), settings)
            images = []
            for page in document:
                scale = PDF_LONG_SIDE / max(*page.get_size(), 1)
                images.append(page.render(scale=scale).to_pil().convert("RGB"))
            return images
        except pdfium.PdfiumError as error:
            raise ExtractionError("broken_file", "The PDF is damaged.") from error
        finally:
            document.close()


def _open_pdf(data: bytes) -> pdfium.PdfDocument:
    try:
        return pdfium.PdfDocument(data)
    except pdfium.PdfiumError as error:
        raise ExtractionError("broken_file", "The PDF is damaged or has a password.") from error
