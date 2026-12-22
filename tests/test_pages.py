import io

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter

from carrel import files, pages


def page(path, **fields):
    return {"id": 1, "path": str(path), "mimetype": "image/png", "pdf_page": 0, "width": 400,
            "height": 300, "angle": 0, "crop_x": None, "crop_y": None, "crop_w": None,
            "crop_h": None, **fields}


def red_square(tmp_path):
    im = Image.new("RGB", (400, 300), "white")
    im.paste((255, 0, 0), (100, 50, 200, 250))  # a red "article" 100 wide, 200 tall
    path = tmp_path / "page.png"
    im.save(path)
    return path


def two_page_pdf(tmp_path):
    w = PdfWriter()
    w.add_blank_page(612, 792)
    w.add_blank_page(306, 396)
    path = tmp_path / "scan.pdf"
    w.write(path)
    return path


CROP = dict(crop_x=100, crop_y=50, crop_w=100, crop_h=200)


def test_render_crops_rotates_and_clips(tmp_path):
    path = red_square(tmp_path)
    im = pages.render(page(path, **CROP))
    assert im.size == (100, 200) and im.getpixel((50, 100)) == (255, 0, 0)
    assert pages.render(page(path, angle=90, **CROP)).size == (200, 100)
    past_edge = page(path, crop_x=350, crop_y=50, crop_w=100, crop_h=200)
    assert pages.render(past_edge).size == (50, 200)
    with pytest.raises(ValueError, match="outside"):
        pages.render(page(path, crop_x=450, crop_y=0, crop_w=10, crop_h=10))


def test_selection_dragged_past_left_and_top_edges_is_clipped(tmp_path):
    path = red_square(tmp_path)
    past_left = page(path, crop_x=-50, crop_y=50, crop_w=200, crop_h=200)
    assert pages.render(past_left).size == (150, 200)
    past_top = page(path, crop_x=100, crop_y=-50, crop_w=100, crop_h=200)
    assert pages.render(past_top).size == (100, 150)
    entirely_left = page(path, crop_x=-200, crop_y=50, crop_w=100, crop_h=200)
    with pytest.raises(ValueError, match="outside"):
        pages.render(entirely_left)


def test_rotation_is_clockwise(tmp_path):
    im = Image.new("RGB", (400, 300), "white")
    im.paste((255, 0, 0), (0, 0, 100, 100))  # red top-left corner
    path = tmp_path / "corner.png"
    im.save(path)
    turned = pages.render(page(path, angle=90))
    assert turned.size == (300, 400)
    assert turned.getpixel((turned.width - 10, 10)) == (255, 0, 0)  # now top-right
    assert turned.getpixel((10, 10)) == (255, 255, 255)


def test_exif_orientation_is_applied(tmp_path):
    im = Image.new("RGB", (400, 300), "white")
    exif = im.getexif()
    exif[0x0112] = 6  # camera says: rotate 90 degrees for display
    path = tmp_path / "phone.jpg"
    im.save(path, exif=exif)
    assert pages.render(page(path, mimetype="image/jpeg")).size == (300, 400)


def test_pdf_pages(tmp_path):
    path = two_page_pdf(tmp_path)
    second = page(path, mimetype="application/pdf", pdf_page=1, width=612, height=792)
    assert pages.render(second).size == (612, 792)  # drawn at Tropy's photo size
    whole = pages.to_part(second)
    assert whole.mime == "application/pdf"
    assert PdfReader(io.BytesIO(whole.data)).pages[0].mediabox.width == 306
    cropped = pages.to_part({**second, **CROP})
    assert cropped.mime == "image/jpeg"


def test_images_are_sent_as_jpeg(tmp_path):
    part = pages.to_part(page(red_square(tmp_path), **CROP))
    assert part.mime == "image/jpeg"
    assert Image.open(io.BytesIO(part.data)).size == (100, 200)


def test_missing_files(tmp_path):
    with pytest.raises(pages.MissingFile, match="missing file"):
        pages.to_part(page(tmp_path / "gone.png"))
    with pytest.raises(pages.MissingFile):
        pages.to_part(page(tmp_path / "gone.pdf", mimetype="application/pdf"))


def test_icloud_stub_requests_download(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(files, "request_download", asked.append)
    (tmp_path / ".stub.png.icloud").write_bytes(b"")
    with pytest.raises(pages.ICloudPending):
        pages.to_part(page(tmp_path / "stub.png"))
    assert asked == [tmp_path / "stub.png"]
    assert issubclass(pages.ICloudPending, pages.MissingFile)


def test_thumbnail_is_cached(tmp_path):
    path = red_square(tmp_path)
    thumb = pages.thumbnail(page(path), tmp_path / "thumbs")
    assert Image.open(thumb).size == (240, 180)
    path.unlink()
    assert pages.thumbnail(page(path), tmp_path / "thumbs") == thumb  # served from cache
