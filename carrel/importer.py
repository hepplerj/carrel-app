"""Import a Tropy JSON-LD export (File > Export > JSON-LD). Never touches Tropy itself."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from carrel import db, entities, files, versions

MIN_SELECTION_PX = 50
EMPTY_MD5 = "d41d8cd98f00b204e9800998ecf8427e"
TAG_KINDS = {"person/": "person", "org/": "organization", "gov/": "organization",
             "place/": "place", "theme/": "theme"}
# Tropy property -> items column.
FIELDS = {"title": "title", "creator": "creator", "date": "date", "audience": "recipient",
          "publisher": "publisher", "source": "archive", "collection": "collection",
          "box": "box", "folder": "folder"}
NOT_EXTRA = {"@type", "@id", "template", "photo", "tag", "type", *FIELDS}
TRANSCRIPTION_HEADING = re.compile(r"^\W*transcription\W*$", re.IGNORECASE)


@dataclass
class Report:
    added: int = 0
    present: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)
    relinked: int = 0
    missing: list[tuple[str, str]] = field(default_factory=list)


def value(v) -> str:
    """JSON-LD values are plain or {"@value": ...}; missing values become ""."""
    if isinstance(v, dict):
        v = v.get("@value", "")
    return "" if v is None else str(v)


def page_rows(photo: dict) -> list[dict]:
    """One page per selection big enough to be intentional, else one for the whole photo."""
    base = {"path": photo.get("path") or "", "mimetype": photo.get("mimetype", ""),
            "pdf_page": photo.get("page") or 0, "width": photo.get("width"),
            "height": photo.get("height"), "angle": photo.get("angle") or 0,
            "checksum": "" if photo.get("checksum") == EMPTY_MD5 else photo.get("checksum") or "",
            "size": photo.get("size")}
    kept = [s for s in photo.get("selection", [])
            if s.get("width", 0) >= MIN_SELECTION_PX and s.get("height", 0) >= MIN_SELECTION_PX]
    if not kept:
        return [{**base, "crop": None}]
    return [{**base, "crop": (round(s["x"]), round(s["y"]), round(s["width"]), round(s["height"]))}
            for s in kept]


def import_key(photos: list[dict], title: str) -> str:
    """Identity for re-imports: title + checksum, PDF page and kept crops of every photo, in order.
    The title is part of it because distinct items can share an uncropped photo; renaming an
    item in Tropy and re-importing creates a duplicate, which is the accepted cost."""
    parts = [[p.get("checksum", ""), p.get("page") or 0, [r["crop"] for r in page_rows(p)]]
             for p in photos]
    return hashlib.sha256(json.dumps([title, parts]).encode()).hexdigest()


def note_markdown(note: dict) -> str:
    return (value(note.get("markdown")) or value(note.get("text"))).strip()


def split_transcription(markdown: str) -> str | None:
    """A note headed "Transcription" in its first three blocks is a transcription."""
    blocks = markdown.split("\n\n")
    for i, block in enumerate(blocks[:3]):
        if TRANSCRIPTION_HEADING.match(block.strip()):
            return "\n\n".join(blocks[:i] + blocks[i + 1:]).strip()
    return None


class _Finder:
    """Suffix relinking, then name + checksum; the name index is built on first need."""

    def __init__(self, roots):
        self.roots, self.index, self.cache = roots, None, {}

    def find(self, path, checksum, size) -> Path | None:
        found = files.relink(path, self.roots)
        if found or not self.roots:
            return found
        if self.index is None:
            self.index = files.build_index(self.roots)
        return files.find_by_name(path, checksum, size, self.index, self.cache)


def _locate(photos: list[dict], finder) -> tuple[list[dict], int, list[str]]:
    """Photos with stale paths re-linked under `roots`; the count re-linked; paths still missing."""
    out, relinked, missing = [], 0, []
    for photo in photos:
        raw = photo.get("path") or ""
        if raw and files.status(raw) == "missing":
            row = page_rows(photo)[0]
            found = finder.find(raw, row["checksum"], row["size"])
            if found:
                photo, relinked = {**photo, "path": str(found)}, relinked + 1
        if not raw:
            missing.append("(no path)")
        elif files.status(photo["path"]) == "missing":
            missing.append(photo["path"])
        out.append(photo)
    return out, relinked, missing


def _outside(path, roots) -> bool:
    return bool(roots) and not any(Path(path).is_relative_to(root) for root in roots)


def _rehome(path, size, roots) -> str | None:
    """The same file at the same relative path inside the photo roots (equal size), if any.
    Size, not checksum: hashing would download online-only iCloud files."""
    found = files.relink(path, roots)
    if not found:
        return None
    try:
        if size is None:
            size = Path(path).stat().st_size
        return str(found) if found.stat().st_size == size else None
    except OSError:
        return None


def relink_all(conn, photo_roots) -> tuple[int, int]:
    """Re-link pages whose files are missing, and move pages whose files sit outside the photo
    roots (e.g. an old Dropbox copy) to the matching file inside them.
    Returns (re-linked, still missing)."""
    relinked = still = 0
    finder = _Finder(photo_roots)
    for page in conn.execute("SELECT id, path, missing, checksum, size FROM pages").fetchall():
        state = files.status(page["path"]) if page["path"] else "missing"
        if state == "ok" and _outside(page["path"], photo_roots):
            home = _rehome(page["path"], page["size"], photo_roots)
            if home:
                conn.execute("UPDATE pages SET path=?, missing=0 WHERE id=?", (home, page["id"]))
                relinked += 1
                continue
        if state == "ok" and not page["missing"]:
            continue
        path = page["path"]
        if state == "missing" and path:
            found = finder.find(path, page["checksum"], page["size"])
            if found:
                path, state, relinked = str(found), "ok", relinked + 1
        conn.execute("UPDATE pages SET path=?, missing=? WHERE id=?",
                     (path, int(state == "missing"), page["id"]))
        still += state == "missing"
    conn.commit()
    return relinked, still


def import_export(conn, path: Path, photo_roots=()) -> Report:
    report = Report()
    finder = _Finder(photo_roots)
    graph = json.loads(Path(path).read_text(encoding="utf-8"))["@graph"]
    known = {r[0] for r in conn.execute("SELECT import_key FROM items")}
    known |= {r[0] for r in conn.execute("SELECT import_key FROM deleted_items WHERE import_key IS NOT NULL")}  # deleted in Carrel
    for tropy_item in graph:
        title = value(tropy_item.get("title")) or "Untitled"
        photos = tropy_item.get("photo") or []
        if not photos:
            report.skipped.append((title, "no photos"))
            continue
        key = import_key(photos, title)
        if key in known:
            report.present += 1
            continue
        photos, relinked, missing = _locate(photos, finder)
        try:
            _add_item(conn, tropy_item, photos, key)
            conn.commit()  # so a later rollback cannot discard this item
        except Exception as e:
            # _add_item commits in places, so undo the partial item and let a re-import retry it.
            conn.rollback()
            for (item_id,) in conn.execute("SELECT id FROM items WHERE import_key=?", (key,)).fetchall():
                conn.execute("DELETE FROM search WHERE rowid=?", (item_id,))
            conn.execute("DELETE FROM items WHERE import_key=?", (key,))
            conn.commit()
            report.skipped.append((title, f"import failed: {e}"))
            continue
        known.add(key)
        report.added += 1
        report.relinked += relinked
        if missing:
            report.missing.append((title, missing[0]))
    conn.commit()
    return report


def _add_item(conn, tropy_item: dict, photos: list[dict], key: str) -> int:
    raw_type = value(tropy_item.get("type")).strip().lower()
    columns = {column: value(tropy_item.get(prop)).strip() for prop, column in FIELDS.items()}
    columns["title"] = columns["title"] or "Untitled"
    columns["doc_type"] = {"correspondence": "letter"}.get(raw_type, raw_type)
    columns["extra"] = json.dumps({k: value(v) for k, v in tropy_item.items() if k not in NOT_EXTRA})
    columns["import_key"] = key
    # Photo-level title, date and image adjustments are deliberately not imported: in the real
    # export each photo title is its filename stem and photo dates are capture/file timestamps.
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    item_id = conn.execute(f"INSERT INTO items ({names}) VALUES ({marks})", list(columns.values())).lastrowid

    position = 0
    note_texts, transcription_parts = [], []
    for photo_number, photo in enumerate(photos, 1):
        for row in page_rows(photo):
            position += 1
            crop = row["crop"] or (None, None, None, None)
            conn.execute(
                "INSERT INTO pages (item_id, position, path, mimetype, pdf_page, width, height,"
                " angle, crop_x, crop_y, crop_w, crop_h, missing, checksum, size)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (item_id, position, row["path"], row["mimetype"], row["pdf_page"], row["width"],
                 row["height"], row["angle"], *crop, int(files.status(row["path"]) == "missing"), row["checksum"], row["size"]),
            )
        photo_notes = list(photo.get("note", []))
        for sel in photo.get("selection", []):
            photo_notes += sel.get("note", [])
        for note in photo_notes:
            markdown = note_markdown(note)
            if not markdown:
                continue
            transcription = split_transcription(markdown)
            if transcription is None:
                note_texts.append(markdown)
            else:
                transcription_parts.append(f"<!-- page {photo_number} -->\n\n{transcription}")

    for tag in tropy_item.get("tag") or []:
        kind = next((k for prefix, k in TAG_KINDS.items() if tag.startswith(prefix)), None)
        if kind:
            entities.link(conn, item_id, kind, tag.split("/", 1)[1], "tropy", accepted=True)
        else:
            conn.execute("INSERT OR IGNORE INTO tags (item_id, tag) VALUES (?, ?)", (item_id, tag))
    if transcription_parts:
        versions.add_transcription(conn, item_id, "\n\n".join(transcription_parts), origin="tropy")
    if note_texts:
        versions.save_notes(conn, item_id, "\n\n".join(note_texts))
    db.reindex(conn, item_id)
    return item_id
