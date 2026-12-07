"""Turn an uploaded document into page images for Nemotron Parse, with Azure-style page geometry.

PDF pages are rendered with pdfium and reported in inches (as Azure does for PDFs); images are reported in
pixels of the original image. Each page is rendered or resized to fit the model's 1664x2048 canvas, which is
also the recommended maximum input size.
"""
import io
from dataclasses import dataclass

import pypdfium2 as pdfium
from PIL import Image, ImageOps

CANVAS_W, CANVAS_H = 1664, 2048  # Nemotron Parse input canvas (W x H)
Image.MAX_IMAGE_PIXELS = 100_000_000  # refuse decompression bombs beyond ~10k x 10k


class DocumentError(ValueError):
    """The document can't be read; maps to an Azure InvalidContent error."""


@dataclass
class Page:
    number: int          # 1-based page number in the source document
    image: Image.Image   # RGB, sized for the model
    unit: str            # "inch" (PDF) or "pixel" (images)
    width: float         # page size in `unit`
    height: float
    scale: float         # rendered image pixels per `unit`


def _fit_scale(w: float, h: float) -> float:
    """Scale that fits (w, h) inside the model canvas, keeping the aspect ratio."""
    return min(CANVAS_W / w, CANVAS_H / h)


def parse_pages_param(pages: str | None, count: int) -> list[int]:
    """Azure's `pages` query parameter ("1-3,5,7-9", 1-based) -> sorted page numbers."""
    if not pages:
        return list(range(1, count + 1))
    wanted: set[int] = set()
    for part in pages.replace(" ", "").split(","):
        lo, _, hi = part.partition("-")
        try:
            a, b = int(lo), int(hi or lo)
        except ValueError:
            raise DocumentError(f"invalid pages value: {pages!r}") from None
        if a < 1 or b < a:
            raise DocumentError(f"invalid pages value: {pages!r}")
        wanted.update(range(a, min(b, count) + 1))
    if not wanted:
        raise DocumentError(f"pages {pages!r} are outside the document (it has {count} pages)")
    return sorted(wanted)


def probe(data: bytes, pages: str | None, max_pages: int) -> int:
    """Cheap validation before accepting a job: readable format, valid `pages`, under the page limit."""
    if data[:5] == b"%PDF-":
        try:
            pdf = pdfium.PdfDocument(data)
        except pdfium.PdfiumError as e:
            raise DocumentError(f"unreadable PDF: {e}") from None
        count = len(pdf)
        pdf.close()
    else:
        try:
            img = Image.open(io.BytesIO(data))
        except Exception as e:
            raise DocumentError(f"unsupported or unreadable document (expected PDF, JPEG, PNG, BMP, TIFF or WebP): {e}") from None
        count = getattr(img, "n_frames", 1)
    selected = parse_pages_param(pages, count)
    _check_count(selected, max_pages)
    return len(selected)


def load_pages(data: bytes, pages: str | None, max_pages: int) -> list[Page]:
    if data[:5] == b"%PDF-":
        return _pdf_pages(data, pages, max_pages)
    return _image_pages(data, pages, max_pages)


def _check_count(selected: list[int], max_pages: int) -> None:
    if len(selected) > max_pages:
        raise DocumentError(f"{len(selected)} pages selected; this deployment accepts up to {max_pages} per request")


def _pdf_pages(data: bytes, pages: str | None, max_pages: int) -> list[Page]:
    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as e:
        raise DocumentError(f"unreadable PDF: {e}") from None
    try:
        selected = parse_pages_param(pages, len(pdf))
        _check_count(selected, max_pages)
        out = []
        for n in selected:
            page = pdf[n - 1]
            w_pt, h_pt = page.get_size()  # PDF points (1/72 inch)
            scale = _fit_scale(w_pt, h_pt)
            image = page.render(scale=scale).to_pil().convert("RGB")
            out.append(Page(n, image, "inch", round(w_pt / 72, 4), round(h_pt / 72, 4), scale * 72))
        return out
    finally:
        pdf.close()


def _image_pages(data: bytes, pages: str | None, max_pages: int) -> list[Page]:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as e:  # PIL raises many types for bad input
        raise DocumentError(f"unsupported or unreadable document (expected PDF, JPEG, PNG, BMP, TIFF or WebP): {e}") from None
    count = getattr(img, "n_frames", 1)
    selected = parse_pages_param(pages, count)
    _check_count(selected, max_pages)
    out = []
    for n in selected:
        img.seek(n - 1)
        frame = ImageOps.exif_transpose(img.convert("RGB"))
        w, h = frame.size
        if w < 50 or h < 50:
            raise DocumentError(f"page {n} is {w}x{h} px; the minimum is 50x50")
        scale = _fit_scale(w, h)
        resized = frame.resize((round(w * scale), round(h * scale)), Image.Resampling.LANCZOS) if abs(scale - 1) > 0.01 else frame
        out.append(Page(n, resized, "pixel", w, h, resized.width / w))
    return out
