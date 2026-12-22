"""Turn a page row into what a transcription model sees and what the browser shows."""

import io
from pathlib import Path
from typing import NamedTuple

import pymupdf
from PIL import Image, ImageOps

from carrel import files, gemini


class MissingFile(RuntimeError):
    """The page's image or PDF isn't on disk (moved, or offloaded by iCloud)."""


class ICloudPending(MissingFile):
    """The file is offloaded to iCloud; a download has been requested."""


def _path(page) -> Path:
    path = Path(page["path"])
    state = files.status(path)
    if state == "icloud":
        files.request_download(path)
        raise ICloudPending(f"still downloading from iCloud; retry in a minute: {path}")
    if state == "missing":
        raise MissingFile(f"missing file: {path}")
    return path


def render(page, draft: int | None = None) -> Image.Image:
    """The page as an upright RGB image, cropped to its selection and rotated as in Tropy. `draft` lets
    a JPEG decode, or a PDF page draw, at about that many pixels (much faster for thumbnails and OCR); only
    for uncropped pages, since selections are in full-size pixels."""
    path = _path(page)
    if page["mimetype"] == "application/pdf":
        with pymupdf.open(path) as doc:
            pdf_page = doc[page["pdf_page"]]
            # Draw at Tropy's photo size so selection coordinates line up.
            zoom = page["width"] / pdf_page.rect.width if page["width"] else 2
            if draft and not page["crop_w"]:
                zoom = min(zoom, draft / max(pdf_page.rect.width, pdf_page.rect.height))
            pix = pdf_page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
            im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    else:
        with Image.open(path) as source:
            if draft and not page["crop_w"]:
                source.draft("RGB", (draft, draft))
            im = ImageOps.exif_transpose(source).convert("RGB")
    if page["crop_w"]:
        x, y, w, h = page["crop_x"], page["crop_y"], page["crop_w"], page["crop_h"]
        # Tropy lets a selection be dragged past any photo edge; clip all four sides to the image.
        left, top = max(x, 0), max(y, 0)
        right, bottom = min(x + w, im.width), min(y + h, im.height)
        if right <= left or bottom <= top:
            raise ValueError(f"selection {(x, y, w, h)} falls outside {path.name} {im.size}")
        im = im.crop((left, top, right, bottom))
    if page["angle"]:
        im = im.rotate(-page["angle"], expand=True)  # Tropy turns clockwise, Pillow counter-clockwise
    return im


class PagePart(NamedTuple):
    """One page as bytes for any model; each processor wraps it in its own API's type."""
    data: bytes
    mime: str


def to_part(page) -> PagePart:
    """Whole PDF pages go as PDF (sharpest text); everything else as a JPEG of the region."""
    if page["mimetype"] == "application/pdf" and not page["crop_w"] and not page["angle"]:
        return PagePart(gemini.pdf_page(_path(page), page["pdf_page"]), "application/pdf")
    buf = io.BytesIO()
    # JPEG, not PNG: a full-size phone photo as PNG can approach Gemini's ~20 MB inline limit.
    render(page).save(buf, "JPEG", quality=92)
    return PagePart(buf.getvalue(), "image/jpeg")


def thumbnail(page, cache_dir: Path, size: int = 240) -> Path:
    cached = cache_dir / f"{page['id']}-{size}.jpg"
    if not cached.exists():
        cache_dir.mkdir(parents=True, exist_ok=True)
        im = render(page)
        im.thumbnail((size, size))
        im.save(cached, "JPEG", quality=80)
    return cached
