"""The Inbox: files Jason has filed under the photo roots (Archive/Collection/Box …/Folder …/) that
Carrel doesn't have yet, imported in place as items. Carrel reads these folders and never writes,
moves or renames anything in them.
"""

import errno
import hashlib
import json
import os
import re
import subprocess
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from carrel import db, files, library, newspapers

HEIC = ".heic"
PROVENANCE = ("archive", "collection", "box", "folder")


def natural_key(name: str) -> list:
    """IMG_998 before IMG_1000: digit runs compare as numbers."""
    return [(0, int(part), "") if part.isdigit() else (1, 0, part.lower())
            for part in re.split(r"(\d+)", str(name)) if part]


def within(path, roots) -> Path | None:
    """The resolved path, if it is inside one of the photo roots; else None."""
    resolved = Path(path).resolve()
    for root in roots:
        if resolved.is_relative_to(Path(root).resolve()):
            return resolved
    return None


@dataclass
class NewFile:
    path: Path
    rel: str
    icloud: bool = False
    heic: bool = False
    guess: dict[str, str] = field(default_factory=dict)


def _candidates(directory: Path, names) -> list[tuple[Path, bool]]:
    """(path, offloaded to iCloud) for each scan in a folder, by name; files are never opened."""
    found = []
    for name in names:
        icloud = name.startswith(".") and name.endswith(".icloud")
        if icloud:
            name = name[1:-len(".icloud")]
        elif name.startswith("."):
            continue
        if Path(name).suffix.lower() in newspapers.MIMETYPES or Path(name).suffix.lower() == HEIC:
            found.append((directory / name, icloud))
    return sorted(found, key=lambda f: natural_key(f[0].name))


def _nfc(path) -> str:
    """Paths compare in one Unicode form: Tropy and the file system may write "ñ" differently."""
    return unicodedata.normalize("NFC", str(path))


def _known_paths(conn, roots, sql: str = "SELECT path FROM pages") -> set[str]:
    """Every page's path, also as it reads under a root's resolved form (a page stored through a
    symlinked root, e.g. /tmp for /private/tmp, still matches the files found under it)."""
    aliases = [(str(Path(r)) + "/", str(Path(r).resolve()) + "/") for r in roots
               if str(Path(r)) != str(Path(r).resolve())]
    known = set()
    for (p,) in conn.execute(sql):
        known.add(_nfc(p))
        for raw, resolved in aliases:
            if p.startswith(raw):
                known.add(_nfc(resolved + p[len(raw):]))
    return known


def _folder(roots, rel: str) -> tuple[Path, Path] | None:
    """(root, folder) for a folder given relative to the first photo root that has it."""
    for root in roots:
        root = Path(root).resolve()
        top = within(root / rel, [root])
        if top is not None and top.is_dir():
            return root, top
    return None


def subfolders(roots, rel: str) -> list[str]:
    """The folders directly inside this one (one directory listing; nothing below it is read)."""
    found = _folder(roots, rel)
    if found is None:
        return []
    return sorted((e.name for e in os.scandir(found[1]) if e.is_dir() and not files.skipped_dir(e.name)),
                  key=natural_key)


def relative(text: str, roots) -> str | None:
    """A pasted folder path (Finder's Copy as Pathname, maybe quoted) as a path relative to its photo
    root, or None when it isn't a folder under one."""
    path = within(text.strip().strip("'\"").rstrip("/") or "/", roots)
    if path is None or not path.is_dir():
        return None
    root = next(Path(r).resolve() for r in roots if path.is_relative_to(Path(r).resolve()))
    rel = path.relative_to(root).as_posix()
    return "" if rel == "." else rel


def choose_folder(start: Path) -> str | None:
    """Finder's own folder picker, opened by the server (it runs on Jason's Mac), starting at `start`;
    the chosen folder's path, or None when cancelled. Raises RuntimeError when it can't be shown."""
    where = str(start).replace("\\", "\\\\").replace('"', '\\"')
    try:
        done = subprocess.run(
            ["osascript", "-e", "activate", "-e",
             f'POSIX path of (choose folder with prompt "Choose a folder to import" default location POSIX file "{where}")'],
            capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return None
    except OSError as e:
        raise RuntimeError(str(e)) from e
    if done.returncode:
        if "-128" in done.stderr:  # the user pressed Cancel
            return None
        raise RuntimeError(done.stderr.strip())
    return done.stdout.strip()


def listing(conn, roots, rel: str) -> list[NewFile]:
    """Scans directly in this folder that no page has, by path alone, in name order. No file is read:
    checksums (a renamed copy, a deleted item's file) are checked at import."""
    found = _folder(roots, rel)
    if found is None:
        return []
    root, top = found
    known = _known_paths(conn, roots)
    names = [e.name for e in os.scandir(top) if not e.is_dir()]
    new = [(p, icloud) for p, icloud in _candidates(top, names) if _nfc(p) not in known]
    provenance = guess(conn, list(top.relative_to(root).parts)) if new else {}
    return [NewFile(p, p.relative_to(root).as_posix(), icloud, p.suffix.lower() == HEIC, provenance)
            for p, icloud in new]


def backlog(conn, roots) -> dict:
    """Every folder under the photo roots that holds scans, with how many there are, how many Carrel has
    (and how many of those have a vault note) and how many it doesn't, by name alone: one directory
    listing per folder, no file read. Folders below a skipped one count as skipped."""
    known = _known_paths(conn, roots)
    noted = _known_paths(conn, roots, "SELECT p.path FROM pages p JOIN items i ON i.id = p.item_id"
                                      " WHERE coalesce(i.vault_filename, '') != ''")
    skips = [f for (f,) in conn.execute("SELECT folder FROM inbox_skips")]
    folders, skipped = [], []
    for root in roots:
        root = Path(root).resolve()
        for top, dirs, names in os.walk(root):  # a missing root walks as nothing
            dirs[:] = [d for d in dirs if not files.skipped_dir(d)]
            scans = [_nfc(p) for p, _ in _candidates(Path(top), names)]
            if not scans:
                continue
            rel = Path(top).relative_to(root).as_posix()
            rel = "" if rel == "." else rel
            have = [p for p in scans if p in known]
            row = {"folder": rel, "scans": len(scans), "in_carrel": len(have),
                   "noted": sum(p in noted for p in have), "new": len(scans) - len(have)}
            skip = any(rel == f or rel.startswith(f + "/") for f in skips)
            (skipped if skip else folders).append(row)
    order = lambda r: natural_key(r["folder"])
    under = lambda f: [r for r in skipped if r["folder"] == f or r["folder"].startswith(f + "/")]
    return {"folders": sorted(folders, key=order),
            "skips": [{"folder": f, "new": sum(r["new"] for r in under(f))} for f in sorted(skips, key=natural_key)],
            **{k: sum(r[k] for r in folders) for k in ("scans", "in_carrel", "noted", "new")}}


def recent(conn, roots, limit: int = 30) -> list[dict]:
    """Inbox imports grouped by the folder their files are in, newest first."""
    rows = conn.execute(
        "SELECT i.archive, i.collection, i.created_at, p.path FROM items i JOIN pages p ON p.item_id = i.id"
        " AND p.position = 1 WHERE i.import_key LIKE 'inbox:%' ORDER BY i.created_at DESC, i.id DESC LIMIT 2000")
    groups: dict[tuple, dict] = {}
    for archive, collection, created, path in rows:
        parent = within(Path(path).parent, roots)
        root = parent and next(r for r in map(Path.resolve, map(Path, roots)) if parent.is_relative_to(r))
        folder = parent.relative_to(root).as_posix() if parent else ""
        g = groups.setdefault((folder, archive, collection), {
            "folder": folder, "archive": archive, "collection": collection, "count": 0, "last": created})
        g["count"] += 1
    return list(groups.values())[:limit]


def _keeps_prefix(conn, collection: str, column: str, prefix: str, default: bool) -> bool:
    """Whether most of this collection's items write the box/folder with its "Box "/"Folder " prefix."""
    values = [v for (v,) in conn.execute(f"SELECT {column} FROM items WHERE collection=? AND {column} != ''",
                                         (collection,))]
    if not values:
        return default
    return sum(v.lower().startswith(prefix) for v in values) * 2 > len(values)


def guess(conn, parts: list[str]) -> dict[str, str]:
    """Provenance from the folders below the photo root: <Archive>/<Collection>/[Box …/][Folder …/],
    using the names the Library already gives pages filed in the same archive and collection folders."""
    out = dict.fromkeys(PROVENANCE, "")
    if not parts:
        return out
    out["archive"] = parts[0]
    if len(parts) < 2:
        return out
    out["collection"] = parts[1]
    rows = conn.execute("SELECT i.archive, i.collection FROM pages p JOIN items i ON i.id = p.item_id"
                        " WHERE instr(p.path, ?) > 0", (f"/{parts[0]}/{parts[1]}/",)).fetchall()
    if rows:
        out["archive"], out["collection"] = Counter(map(tuple, rows)).most_common(1)[0][0]
    rest = parts[2:]
    box = next((p for p in rest if re.match(r"(?i)box\b", p)), "")
    folder = next((p for p in rest if re.match(r"(?i)folder\b", p)), "")
    if box:
        out["box"] = box if _keeps_prefix(conn, out["collection"], "box", "box", False) else \
            re.sub(r"(?i)^box\s*", "", box)
    if folder:
        out["folder"] = folder if _keeps_prefix(conn, out["collection"], "folder", "folder", True) else \
            re.sub(r"(?i)^folder\s*", "", folder)
    return out


class Refused(ValueError):
    """An import that would add a missing, offloaded, unsupported or duplicate file; nothing was written."""


def _checked(conn, roots, rows) -> list[tuple[dict, Path, list[dict]]]:
    """Each row with its resolved path and page rows, or Refused before anything is written."""
    known = _known_paths(conn, roots)
    sums = {c for (c,) in conn.execute("SELECT checksum FROM pages WHERE checksum != ''")}
    deleted = {c for (cs,) in conn.execute("SELECT checksums FROM deleted_items") for c in json.loads(cs)}
    seen, out = set(), []
    for row in rows:
        path = within(row.get("path", ""), roots)
        name = Path(row.get("path", "")).name
        if path is None:
            raise Refused(f"{name} isn't under the photo folders")
        if path.suffix.lower() == HEIC:
            raise Refused(f"{name}: export as JPEG from Photos")
        if path.suffix.lower() not in newspapers.MIMETYPES:
            raise Refused(f"{name} isn't an image or PDF Carrel can read")
        state = files.status(path)
        if state == "icloud":
            files.request_download(path)
            raise Refused(f"{name} is still downloading from iCloud; try again in a minute")
        if state == "missing":
            raise Refused(f"{name} is no longer there")
        if _nfc(path) in known or path in seen:
            raise Refused(f"{name} is already in Carrel")
        try:
            pages = newspapers._page_rows(path)
        except OSError as e:
            if e.errno != errno.EDEADLK:  # an offloaded ("dataless") file macOS won't fetch for this read
                raise
            files.request_download(path)
            raise Refused(f"{name} is still downloading from iCloud; try again in a minute") from e
        if pages[0]["checksum"] in sums or pages[0]["checksum"] in {p["checksum"] for _, _, ps in out for p in ps}:
            raise Refused(f"{name} is already in Carrel (same file under another name)")
        if pages[0]["checksum"] in deleted:
            raise Refused(f"{name} belongs to an item you deleted")
        seen.add(path)
        out.append((row, path, pages))
    return out


def add(conn, roots, rows: list[dict], one_item: bool, fields: tuple[str, ...], before_write=None) -> list[int]:
    """Import files in place: rows are {"path", "angle", "fields"} in table order; one item from all of
    them, or one item each (a PDF's pages stay together). before_write (a backup) runs once every
    check has passed. Returns the new item ids."""
    checked = _checked(conn, roots, rows)
    groups = [checked] if one_item else [[c] for c in checked]
    for group in groups:
        values = group[0][0].get("fields", {})
        if not str(values.get("archive", "")).strip() or not str(values.get("collection", "")).strip():
            raise Refused("Set the archive and collection first")
        for f in PROVENANCE:  # one item has one provenance; "mixed" would silently take the first row's
            if len({str(row.get("fields", {}).get(f, "")).strip() for row, _, _ in group}) > 1:
                raise Refused(f"These files have different {f} values; set one {f} for them all first")
    if before_write:
        before_write()
    ids = []
    for group in groups:
        given = group[0][0].get("fields", {})
        values = {f: str(given.get(f, "")).strip() for f in fields}
        for f in ("creator", "recipient"):
            values[f] = library.join_names(library.split_names(values[f]))
        pages = [(p, int(row.get("angle", 0)) % 360) for row, _, ps in group for p in ps]
        values["import_key"] = "inbox:" + hashlib.sha256(json.dumps([p["checksum"] for p, _ in pages]).encode()).hexdigest()
        item_id = conn.execute(f"INSERT INTO items ({', '.join(values)}) VALUES ({', '.join('?' for _ in values)})",
                               list(values.values())).lastrowid
        newspapers.insert_pages(conn, item_id, [{**p, "angle": angle} for p, angle in pages])
        db.reindex(conn, item_id)
        ids.append(item_id)
    conn.commit()
    return ids
