"""Free, local text for search (issue #40): a PDF page's own text layer, else Apple Vision on the page
image (ocr.swift). Saved as an unreviewed version with origin 'ocr', which leaves the item untranscribed:
good enough to search, not a transcription."""

import json
import subprocess
import tempfile
import threading
from pathlib import Path

import pymupdf

from carrel import db, gemini, library, pages, versions
from carrel.jobs import join_sections

SOURCE = Path(__file__).with_name("ocr.swift")
SIZE = 3000  # long side in pixels: ~350 dpi on a letter page. Tropy's size for a PDF page can be 10,000+.


def helper(bin_dir: Path) -> Path:
    """The compiled Vision helper, built with swiftc when missing or older than ocr.swift."""
    exe = bin_dir / "carrel-ocr"
    if not exe.exists() or exe.stat().st_mtime < SOURCE.stat().st_mtime:
        bin_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["swiftc", "-O", str(SOURCE), "-o", str(exe)], check=True)
    return exe


def _text_layer(page) -> str:
    """A whole, unturned PDF page's own text, or '' (photos, crops, turned pages, scans without one)."""
    if page["mimetype"] != "application/pdf" or page["crop_w"] or page["angle"]:
        return ""
    with pymupdf.open(pages._path(page)) as doc:  # asks iCloud for an offloaded file
        return doc[page["pdf_page"]].get_text().strip()


def item_text(conn, item_id: int, exe: Path) -> tuple[str, list[str]]:
    """The item's text page by page, and how each page was read ('pdf-text', 'vision' or skipped)."""
    rows = conn.execute("SELECT * FROM pages WHERE item_id=? ORDER BY position", (item_id,)).fetchall()
    by_page, how, todo = {}, {}, {}
    with tempfile.TemporaryDirectory() as tmp:
        for n, row in enumerate(rows, 1):
            if row["skip"]:
                by_page[n], how[n] = gemini.SKIPPED_PAGE, gemini.SKIPPED
            elif text := _text_layer(row):
                by_page[n], how[n] = text, "pdf-text"
            else:
                todo[n] = Path(tmp) / f"{n}.jpg"
                im = pages.render(row, draft=SIZE)  # cropped and turned as the models see it
                im.thumbnail((SIZE, SIZE))
                im.save(todo[n], "JPEG", quality=92)
        for n, text in zip(todo, _vision(exe, list(todo.values()))):
            if text is None:  # Vision sometimes refuses a page it reads fine a moment later
                [text] = _vision(exe, [todo[n]])
            if text is None:
                raise RuntimeError(f"Vision couldn't read page {n}")
            by_page[n], how[n] = text, "vision"
    return join_sections(by_page), [how[n] for n in sorted(how)]


def _vision(exe: Path, paths: list[Path]) -> list[str | None]:
    """Each image's text, or None where Vision gave an error."""
    if not paths:
        return []
    out = subprocess.run([str(exe), *map(str, paths)], capture_output=True, text=True, check=True)
    return [json.loads(line).get("text") for line in out.stdout.splitlines()]


def candidates(conn) -> list[int]:
    """Items with pages but no text of any kind yet, oldest first."""
    return [r[0] for r in conn.execute(
        "SELECT i.id FROM items i WHERE NOT EXISTS (SELECT 1 FROM transcriptions t WHERE t.item_id = i.id)"
        f" AND EXISTS (SELECT 1 FROM pages p WHERE p.item_id = i.id) AND NOT {library.ARCHIVED}"
        f" AND NOT {library.MISSING} ORDER BY i.id")]


def add(conn, item_id: int, exe: Path) -> int | None:
    """Save the item's OCR as a version; None if it gained text meanwhile (a run finished first)."""
    text, how = item_text(conn, item_id, exe)
    conn.execute("BEGIN IMMEDIATE")  # check and insert together, so OCR never lands on a transcription
    if conn.execute("SELECT 1 FROM transcriptions WHERE item_id=?", (item_id,)).fetchone():
        conn.rollback()
        return None
    return versions.add_transcription(conn, item_id, text, origin="ocr", page_models=how)


_ONE_AT_A_TIME = threading.Lock()  # one Vision run, and one swiftc build, however many imports


def read_later(db_path: Path, bin_dir: Path, item_ids: list[int]) -> threading.Thread:
    """Read newly imported items in the background; progress and failures go to the activity log."""
    def run():
        with _ONE_AT_A_TIME:
            conn = db.connect(db_path)
            try:
                exe = helper(bin_dir)
                for item_id in item_ids:
                    try:
                        if add(conn, item_id, exe):
                            gemini.say("free OCR: searchable now", item_id=item_id)
                    except Exception as e:  # iCloud, a missing file, Vision: `just ocr-apply` tries again
                        conn.rollback()
                        gemini.say(f"free OCR failed: {e}", "WRN", item_id=item_id)
            except Exception as e:  # no swiftc, say
                gemini.say(f"free OCR couldn't start: {e}", "WRN")
            finally:
                conn.close()
    thread = threading.Thread(target=run, daemon=True, name="carrel-ocr")
    thread.start()
    return thread
