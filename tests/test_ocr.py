import json
import shutil
import sys

import pymupdf
import pytest

from carrel import ocr, versions
from conftest import make_image, make_item, make_page


@pytest.fixture
def fake_vision(tmp_path):
    """Stands in for the Swift helper: answers each image with its file name."""
    exe = tmp_path / "fake-ocr"
    exe.write_text(f"#!{sys.executable}\nimport json, sys, pathlib\n"
                   "for p in sys.argv[1:]: print(json.dumps({'path': p, 'text': 'seen ' + pathlib.Path(p).name}))\n")
    exe.chmod(0o755)
    return exe


def test_ocr_reads_pdf_text_then_vision_and_leaves_the_item_untranscribed(conn, tmp_path, fake_vision):
    pdf = tmp_path / "memo.pdf"
    with pymupdf.open() as doc:
        doc.new_page().insert_text((72, 72), "Grazing fees for 1979")
        doc.new_page()  # a scan with no text layer
        doc.save(pdf)
    item = make_item(conn)
    make_page(conn, item, pdf, mimetype="application/pdf", pdf_page=0, width=0)
    make_page(conn, item, pdf, mimetype="application/pdf", pdf_page=1, width=0)
    make_page(conn, item, make_image(tmp_path / "back.png"), skip=1)
    done = make_item(conn)
    make_page(conn, done, make_image(tmp_path / "other.png"))
    versions.add_transcription(conn, done, "already read", origin="gemini")
    assert ocr.candidates(conn) == [item]

    ocr.add(conn, item, fake_vision)
    v = versions.current_transcription(conn, item)
    assert (v["origin"], v["reviewed"], json.loads(v["page_models"])) == ("ocr", 0, ["pdf-text", "vision", "skipped"])
    assert "Grazing fees for 1979" in v["text"] and "seen 2.jpg" in v["text"]
    assert conn.execute("SELECT transcribed FROM items WHERE id=?", (item,)).fetchone()[0] == 0
    assert conn.execute("SELECT rowid FROM search WHERE search MATCH 'grazing'").fetchall()
    assert ocr.candidates(conn) == []


def test_read_later_reads_new_imports_but_never_over_a_transcription(conn, tmp_path, fake_vision, monkeypatch):
    monkeypatch.undo()  # the real read_later, not conftest's recorder
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shutil.copy(fake_vision, bin_dir / "carrel-ocr")  # newer than ocr.swift, so it isn't rebuilt
    new, raced = make_item(conn), make_item(conn)
    make_page(conn, new, make_image(tmp_path / "a.png"))
    make_page(conn, raced, make_image(tmp_path / "b.png"))
    versions.add_transcription(conn, raced, "a run finished first", origin="gemini")
    ocr.read_later(tmp_path / "carrel.db", bin_dir, [new, raced]).join()
    assert versions.current_transcription(conn, new)["origin"] == "ocr"
    assert versions.current_transcription(conn, raced)["origin"] == "gemini"


@pytest.mark.skipif(not shutil.which("swiftc"), reason="needs swiftc (macOS)")
def test_vision_helper_reads_typed_text(tmp_path):
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1200, 200), "white")
    ImageDraw.Draw(im).text((40, 60), "PUBLIC LANDS", fill="black", font=ImageFont.load_default(64))
    im.save(tmp_path / "t.png")
    out = ocr.subprocess.run([str(ocr.helper(tmp_path / "bin")), str(tmp_path / "t.png")],
                             capture_output=True, text=True, check=True)
    assert json.loads(out.stdout)["text"] == "PUBLIC LANDS"
