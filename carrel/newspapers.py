"""Import Newspapers.com downloads, reading the paper, date and page from each file name.

Names look like The_Jamestown_Sun_1983_04_02_4.jpg (paper, year, month, day, newspaper page),
or with "Page_" before the page number (Argus_Leader_1958_03_16_Page_19.jpg).
A -2, -3 ... suffix (The_Forum_1983_03_13_40-2.jpg) is a further clipping of the same article
and becomes a later page of the same item. A " (1)", " (2)" ... that the browser adds when two
clippings share a page (Rapid_City_Journal_1982_04_16_2 (1).jpg) is another article: its own item; so is
Finder's " copy", " copy 2" or " 2" ... when files with the same name are moved into one folder. Titles are left empty for Gemini to fill from the
headline. Files are linked where they are, never copied, so import from their final folder.
"""

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf
from PIL import Image

from carrel import db

NAME = re.compile(r"^(?P<paper>.+?)_(?P<y>\d{4})_(?P<m>\d{2})_(?P<d>\d{2})_(?:Page_)?(?P<page>[0-9A-Za-z]+)(?:-(?P<part>\d+))?"
                  r"(?: \((?P<copy>\d+)\)| (?P<finder>copy(?: \d+)?|\d+))?$")
MIMETYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".pdf": "application/pdf"}


@dataclass
class Clipping:
    paper: str
    date: str
    page: str
    files: list[Path] = field(default_factory=list)
    status: str = "new"  # new | present (already in Carrel) | deleted (deleted in Carrel) | partly present | duplicate


@dataclass
class Plan:
    clippings: list[Clipping]
    unparsed: list[Path]

    def continuations(self) -> list[list[Clipping]]:
        """New clippings sharing a paper and date across different pages: maybe one article."""
        by_issue = defaultdict(list)
        for c in self.clippings:
            if c.status == "new":
                by_issue[c.paper, c.date].append(c)
        return [group for group in by_issue.values() if len({c.page for c in group}) > 1]


def page_order(page: str) -> tuple:
    """Sort 9 before 10 and A2 before A10: section letters, then the number."""
    m = re.fullmatch(r"([A-Za-z]*)(\d*)([A-Za-z]*)", page)
    return (m[1], int(m[2] or 0), m[3]) if m else (page, 0, "")


def md5(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "md5").hexdigest()


def plan(conn, folder: Path) -> Plan:
    groups: dict[tuple, Clipping] = {}
    parts: dict[tuple, list[tuple[int, Path]]] = defaultdict(list)
    unparsed = []
    for path in sorted(p for p in Path(folder).iterdir() if p.is_file() and not p.name.startswith(".")):
        m = NAME.match(path.stem)
        if path.suffix.lower() not in MIMETYPES or not m:
            unparsed.append(path)
            continue
        key = (m["paper"], m["y"], m["m"], m["d"], m["page"], m["copy"] or m["finder"] or "")
        groups.setdefault(key, Clipping(m["paper"].replace("_", " "), f'{m["y"]}-{m["m"]}-{m["d"]}', m["page"]))
        parts[key].append((int(m["part"] or 1), path))
    known = {r[0] for r in conn.execute("SELECT checksum FROM pages WHERE checksum != ''")}
    deleted = {c for (cs,) in conn.execute("SELECT checksums FROM deleted_items") for c in json.loads(cs)}
    seen: set[str] = set()
    for key, clipping in groups.items():
        clipping.files = [p for _, p in sorted(parts[key])]
        sums = [md5(p) for p in clipping.files]
        if all(s in known for s in sums):
            clipping.status = "present"
        elif all(s in deleted for s in sums):
            clipping.status = "deleted"
        elif any(s in known for s in sums):
            clipping.status = "partly present"  # e.g. a -2 downloaded after its first part was imported
        elif all(s in seen for s in sums):
            clipping.status = "duplicate"  # the same file under another name, e.g. "… (1).jpg"
        seen.update(sums)
    return Plan([groups[k] for k in sorted(groups, key=lambda k: (groups[k].paper, groups[k].date, page_order(k[4]), k[5]))], unparsed)


def _page_rows(path: Path) -> list[dict]:
    base = {"path": str(path.resolve()), "mimetype": MIMETYPES[path.suffix.lower()],
            "checksum": md5(path), "size": path.stat().st_size}
    if base["mimetype"] == "application/pdf":
        with pymupdf.open(path) as doc:
            return [{**base, "pdf_page": n, "width": round(pg.rect.width), "height": round(pg.rect.height)}
                    for n, pg in enumerate(doc)]
    with Image.open(path) as im:
        return [{**base, "pdf_page": 0, "width": im.width, "height": im.height}]


def insert_pages(conn, item_id: int, rows: list[dict]) -> None:
    """Add an item's pages in order, from rows as _page_rows makes them (an `angle` is kept if given)."""
    conn.executemany(
        "INSERT INTO pages (item_id, position, path, mimetype, pdf_page, width, height, angle, checksum, size)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(item_id, position, row["path"], row["mimetype"], row["pdf_page"], row["width"], row["height"],
          row.get("angle", 0), row["checksum"], row["size"]) for position, row in enumerate(rows, 1)])


def add(conn, clipping: Clipping, collection: str) -> int:
    rows = [row for path in clipping.files for row in _page_rows(path)]
    key = "newspapers:" + hashlib.sha256(json.dumps([r["checksum"] for r in rows]).encode()).hexdigest()
    item_id = conn.execute(
        "INSERT INTO items (title, doc_type, date, publisher, collection, page, import_key)"
        " VALUES ('', 'newspaper', ?, ?, ?, ?, ?)",
        (clipping.date, clipping.paper, collection, clipping.page, key),
    ).lastrowid
    insert_pages(conn, item_id, rows)
    db.reindex(conn, item_id)
    conn.commit()
    return item_id


def report(p: Plan) -> str:
    lines = [f"{'paper':28} {'date':10} {'page':>4}  files"]
    for c in p.clippings:
        names = ", ".join(f.name for f in c.files)
        lines.append(f"{c.paper[:28]:28} {c.date:10} {c.page:>4}  {names}"
                     + {"present": "  (already in Carrel)", "deleted": "  (deleted in Carrel; skipped)",
                        "partly present": "  (part already in Carrel; skipped: add the new page to that item by hand)",
                        "duplicate": "  (same file as another here; skipped)"}.get(c.status, ""))
    for group in p.continuations():
        pages = ", ".join(c.page for c in group)
        lines.append(f"possible continuation: {group[0].paper} {group[0].date}, pages {pages}")
    for path in p.unparsed:
        lines.append(f"skipped (name not recognised): {path.name}")
    new = sum(c.status == "new" for c in p.clippings)
    lines.append(f"{new} new items, {len(p.clippings) - new} already in, deleted from Carrel or skipped, {len(p.unparsed)} skipped")
    return "\n".join(lines)
