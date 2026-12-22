"""Items as notes in the vault's Sources folder. Carrel writes its frontmatter fields and its own
sections (Summary, Transcription); everything else in a note belongs to the vault, including any
`## Highlights` section Carrel wrote before Highlights were retired (issue #44)."""

import csv
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from carrel import entities, library, versions

CORRESPONDENCE = {"letter", "memorandum", "telegram"}
UNSAFE = re.compile(r'[\\/:*?"<>|#^\[\]]+')  # bad in file names or in Obsidian links
ISO_DATE = re.compile(r"\d{4}(-\d{2}){0,2}")
HOME = Path.home()


class Conflict(Exception):
    """The vault copy changed since Carrel last wrote it."""


def _q(value: str) -> str:
    # JSON strings are valid YAML; quoting keeps [[wiki-links]] and colons intact.
    return json.dumps(value, ensure_ascii=False)


def _field(key: str, value: str) -> str:
    return f"{key}: {_q(value)}" if value else f"{key}:"


def _links(key: str, names: list[str]) -> list[str]:
    return [f"{key}:"] + [f"  - {_q(f'[[{name}]]')}" for name in names]


def portable(path: str) -> str:
    """A scan's path as notes hold it, the same on any Mac: relative to iCloud Drive
    ("Research/Scans/..."), else "~/..." under home, else as it is (issue #41)."""
    p = Path(path)
    for base, prefix in ((HOME / "Library/Mobile Documents/com~apple~CloudDocs", ""), (HOME, "~")):
        if p.is_relative_to(base):
            return str(Path(prefix) / p.relative_to(base))
    return path


ITEM_LINE = re.compile(r"^item:[ \t]*(.*?)[ \t]*$", re.M)


def _unquote(value: str) -> str:
    if value[:1] == '"':
        try:
            return json.loads(value)
        except ValueError:
            return value
    if len(value) > 1 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


def portable_item(text: str, path: str) -> str | None:
    """The note with only its `item` line changed from Carrel's absolute `path` to portable(path); None
    when there's nothing to change: already portable, or the note holds some other value (Jason's)."""
    m = FRONTMATTER.match(text)
    line = ITEM_LINE.search(text, 0, m.end()) if m else None
    new = portable(path)
    if not line or new == path or _unquote(line.group(1)) != path:
        return None
    return text[:line.start()] + _field("item", new) + text[line.end():]


def source_of(item) -> str:
    box = f"Box {item['box']}" if item["box"].isdigit() else item["box"]
    page = f"p. {item['page']}" if item["page"] else ""
    return ", ".join(v for v in (page, item["folder"], box, item["collection"], item["archive"]) if v)


def render(conn, item_id, *, port: int, project: str) -> str:
    """The vault note, in the Archival Metadata template's field order."""
    item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    names = entities.accepted_names(conn, item_id)
    first = conn.execute(
        "SELECT path FROM pages WHERE item_id=? ORDER BY position LIMIT 1", (item_id,)
    ).fetchone()
    transcription = versions.current_transcription(conn, item_id)
    doc_type = item["doc_type"] or "document"

    lines = ["---", _field("title", item["title"])]
    if doc_type in CORRESPONDENCE:
        lines += (_links("author", library.split_names(item["creator"]))
                  + _links("recipient", library.split_names(item["recipient"])))
        tags = ["to-do", f"source/primary/{doc_type}"]
    else:
        lines += _links("creator", library.split_names(item["creator"])) + [_field("publication", item["publisher"])]
        tags = (["to-do", "source/primary/newspaper"] if doc_type == "newspaper"
                else ["source/archival", "to-do"])
    if project:
        tags.append(f"project/{project}")
    date = item["date"]
    lines += [
        _field("source", source_of(item)),
        f"date: {date}" if ISO_DATE.fullmatch(date) else _field("date", date),
        *_links("people", names["person"]),
        *_links("organization", names["organization"]),
        *_links("locations", names["place"]),
        *_links("themes", names["theme"]),
        "tags:",
        *(f"  - {tag}" for tag in tags),
        _field("item", portable(first["path"]) if first else ""),
        _field("carrel", f"[Open in Carrel](http://127.0.0.1:{port}/items/{item_id})"),
        f"carrel_id: {item_id}",  # the item, for Bases and for finding a note moved in Obsidian
        _field("added", item["created_at"][:10]),
        f"transcribed: {'true' if item['transcribed'] else 'false'}",
        f"processed: {'true' if item['processed'] else 'false'}",
        "---",
        "",
        *(["## Summary", "", item["summary"].strip(), ""] if item["summary"].strip() else []),
        "## Notes",
        "",
        versions.current_notes(conn, item_id).strip(),
        "",
        "## Transcription",
        "",
        # Free OCR (#40) leaves an item untranscribed and stays out of the note until a run or an edit.
        (transcription["text"] if transcription and item["transcribed"] else "").strip(),
        "",
    ]
    return "\n".join(lines)


def _safe(name: str) -> str:
    return UNSAFE.sub("-", name).strip(" .-")[:120]


def compact_date(date: str) -> str:
    """"1990-02-23" -> "19900223", "1981-09" -> "198109", "c1977" -> "1977"; "" when there's no year."""
    m = re.search(r"(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?", date or "")
    return "".join(part.zfill(2) for part in m.groups() if part) if m else ""


def choose_filename(conn, item, vault_dir: Path) -> str:
    """Title + its date as yyyymmdd (as much as is known), then (2), (3)... avoiding names in use. An
    untitled clipping is named for its paper ("The Forum clipping 19800125")."""
    taken = {r[0].lower() for r in conn.execute(
        "SELECT vault_filename FROM items WHERE vault_filename IS NOT NULL")}
    if vault_dir.exists():
        taken |= {p.name.lower() for p in vault_dir.glob("*.md")}
    title = item["title"]
    if (title or "").strip().lower() in ("", "untitled") and item["doc_type"] == "newspaper" and item["publisher"]:
        title = f"{item['publisher']} clipping"
    base = " ".join(p for p in (_safe(title) or "Untitled", compact_date(item["date"])) if p)
    candidates = [base] + [f"{base} ({n})" for n in range(2, 10_000)]
    return next(f"{c}.md" for c in candidates if f"{c}.md".lower() not in taken)


def fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def send(conn, item_id, vault_dir: Path, *, port: int, project: str) -> Path:
    """First send fixes the file name for good; after that it is the same as sync."""
    item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not item["vault_filename"]:
        conn.execute("UPDATE items SET vault_filename=? WHERE id=?",
                     (choose_filename(conn, item, vault_dir), item_id))
        conn.commit()
    return sync(conn, item_id, vault_dir, port=port, project=project)


def sync(conn, item_id, vault_dir: Path, *, port: int, project: str,
         force: bool = False) -> Path | None:
    """Write the item's note. A new note is written whole; in an existing one only Carrel's frontmatter
    fields and its own sections (OWNED) change, and the rest is left as it is in the vault."""
    item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not item["vault_filename"]:
        return None
    path = vault_dir / item["vault_filename"]
    text, owned, fields = prepare(conn, item_id, path, item["vault_fingerprint"], port=port, project=project,
                                  force=force, fields=item["vault_fields"])
    if text is not None:
        _write(path, text.encode("utf-8"))
    conn.execute("UPDATE items SET vault_fingerprint=?, vault_fields=?, vault_conflict=0 WHERE id=?",
                 (owned, fields, item_id))
    conn.commit()
    return path


def prepare(conn, item_id, path: Path, stored: str | None, *, port: int, project: str,
            force: bool = False, fields: str | None = None) -> tuple[str | None, str, str]:
    """The note's new text (None when it is already up to date), the fingerprint to record (a hash
    of each of Carrel's sections as Carrel wrote it, "" where it wrote nothing) and Carrel's frontmatter
    values as just rendered (`fields` next time: see merge_frontmatter). Raises Conflict when
    Carrel would replace text in one of those sections that it didn't write there: an edit in Obsidian
    since, or a hand transcription in a note Carrel adopted."""
    rendered = render(conn, item_id, port=port, project=project)
    mine = _owned(rendered)
    written = "owned:" + json.dumps([_hash(m) for m in mine])
    record = json.dumps(_fields(_split(rendered)[0] or ""), ensure_ascii=False)
    if not path.exists():
        return rendered, written, record
    raw = path.read_bytes()
    try:
        old = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Conflict(str(path))
    before = _owned(old)
    last = [""] * len(OWNED)
    if (stored or "").startswith("owned:["):
        last = json.loads(stored[6:])
        if len(last) == 3:  # recorded while Highlights was owned too (before issue #44): drop its hash
            del last[1]
    elif (stored or "").startswith("owned:"):  # the first merging version kept one hash for all three:
        known = {r[0].strip() for r in conn.execute("SELECT text FROM transcriptions WHERE item_id=?", (item_id,))}
        last = [_hash(b) if b == m or (n == "Transcription" and b in known) else ""  # Carrel's if it has the text
                for n, b, m in zip(OWNED, before, mine)]
    if stored == fingerprint(raw):  # a note Carrel wrote whole, before notes were merged
        last = [_hash(b) for b in before]
    ours = [bool(b) and _hash(b) == h for b, h in zip(before, last)]  # still as Carrel wrote it
    if not force and any(m and b and b != m and not o for b, m, o in zip(before, mine, ours)):
        raise Conflict(str(path))
    # A note Carrel wrote before it kept `fields` (Dec 2026): its frontmatter may hold Obsidian edits
    # that can't be told from Carrel's, so it stays as it is and the record starts now.
    frozen = bool(stored) and fields is None
    text = merge(old, rendered, drop={n for n, m, o in zip(OWNED, mine, ours) if o and not m},
                 removed={n for n, b, h in zip(OWNED, before, last) if not b and h},  # deleted in Obsidian
                 last=json.loads(fields) if fields else None, frozen=frozen)
    return (None if text == old else text), written, record


def _hash(text: str) -> str:
    return fingerprint(text.encode("utf-8")) if text else ""


# Sections Carrel writes and keeps up to date. Everything else in a note (Notes, Observations, Bases,
# links) belongs to the vault; Carrel writes Notes once, when it creates a note, and never again. A
# Highlights section Carrel wrote before issue #44 is the vault's now, like any of Jason's text.
OWNED = ("Summary", "Transcription")
LIST_KEYS = {"author", "recipient", "creator", "people", "organization", "locations", "themes", "tags"}
HEADING = re.compile(r"^(#{1,6}) (.+?)\s*$")
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n?", re.DOTALL)


def _split(text: str) -> tuple[str | None, str]:
    m = FRONTMATTER.match(text)
    return (m.group(1), text[m.end():]) if m else (None, text)


def _section(lines: list[str], name: str) -> tuple[int, int] | None:
    """Heading line and end of the section called `name`, at any heading level. Transcription runs to
    the end of the note; the others end at the next heading of their level or above, before Transcription."""
    stop = len(lines)
    if name != "Transcription" and (t := _section(lines, "Transcription")):
        stop = t[0]
    for i in range(stop):
        m = HEADING.match(lines[i])
        if m and m.group(2) == name:
            if name == "Transcription":
                return i, len(lines)
            level = len(m.group(1))
            end = next((j for j in range(i + 1, stop)
                        if (h := HEADING.match(lines[j])) and len(h.group(1)) <= level), stop)
            return i, end
    return None


def _owned(text: str) -> list[str]:
    lines = _split(text)[1].split("\n")
    return ["\n".join(lines[s[0] + 1:s[1]]).strip() if (s := _section(lines, n)) else "" for n in OWNED]


def merge(old: str, rendered: str, drop: set[str] = frozenset(), *, removed: set[str] = frozenset(),
          last: dict | None = None, frozen: bool = False) -> str:
    """`old` with Carrel's frontmatter fields and sections from `rendered`; nothing else changes, except
    that sections named in `drop` (Carrel's, now empty: a summary cleared, say) go, sections in
    `removed` (Carrel wrote them, then they were deleted in the vault) aren't put back, and with `frozen`
    the frontmatter stays as it is."""
    old_fm, body = _split(old)
    new_fm, new_body = _split(rendered)
    fm = new_fm if old_fm is None else old_fm if frozen else merge_frontmatter(old_fm, new_fm, last)
    lines, new_lines = body.split("\n"), new_body.split("\n")
    for name, content in zip(OWNED, _owned(rendered)):
        if name in removed and not _section(lines, name):
            continue  # Carrel wrote it, and it was deleted in the vault: it stays out
        if not content:
            if name in drop and (found := _section(lines, name)):
                del lines[found[0]:found[1]]
            continue  # nothing of Carrel's to write: whatever the vault has stays
        section = ["", *content.split("\n"), ""]
        if found := _section(lines, name):
            lines[found[0] + 1:found[1]] = section
            continue
        heading = new_lines[_section(new_lines, name)[0]]
        before = {"Summary": ("Notes", "Transcription")}.get(name, ())
        at = next((f[0] for n in before if (f := _section(lines, n))), len(lines))
        lines[at:at] = ([""] if at == len(lines) and lines and lines[-1].strip() else []) + [heading, *section]
    out = "\n".join(lines)
    return f"---\n{fm}\n---\n{out}" if old_fm is not None or new_fm is not None else out


def _blocks(fm: str) -> list[tuple[str, list[str]]]:
    """Frontmatter as (key, lines) in order; indented and list lines go with the key above them."""
    blocks: list[tuple[str, list[str]]] = []
    for line in fm.split("\n"):
        if line and not line[0].isspace() and not line.startswith("-") and ":" in line:
            blocks.append((line.split(":", 1)[0].strip(), [line]))
        elif blocks:
            blocks[-1][1].append(line)
        else:
            blocks.append(("", [line]))
    return blocks


def _values(lines: list[str]) -> list[str]:
    head = lines[0].split(":", 1)[1].strip()
    items = [line.strip()[2:].strip() for line in lines[1:] if line.strip().startswith("- ")]
    return items or ([head] if head not in ("", '""', "''", "[]") else [])


def _bare(value: str) -> str:
    return _unquote(value.strip()).strip().lower()


def _scalar(lines: list[str]) -> str:
    return _bare(lines[0].split(":", 1)[1])


def _fields(fm: str) -> dict:
    """Carrel's frontmatter as compared values: a list of values per list field, a string per other field."""
    return {key: [_bare(v) for v in _values(lines)] if key in LIST_KEYS else _scalar(lines)
            for key, lines in _blocks(fm) if key}


def merge_frontmatter(old: str, new: str, last: dict | None = None) -> str:
    """The vault's frontmatter with Carrel's fields. Fields Carrel doesn't write are kept as they are.
    With `last` (Carrel's values when it last wrote the note) the vault wins: a list gains only values
    new in Carrel since then (one removed in Obsidian stays removed), another field takes Carrel's value
    only while the note still holds what Carrel last wrote there, and a field removed in Obsidian stays
    out. Without it (a note just adopted), lists gain Carrel's values and other fields take Carrel's
    value unless it is empty. Nothing of the vault's is ever removed. Carrel's missing fields go at the end."""
    theirs = dict(_blocks(new))
    out, seen = [], set()
    for key, lines in _blocks(old):
        if key not in theirs:
            out += lines
            continue
        seen.add(key)
        if key in LIST_KEYS:
            have = _values(lines)
            known = {_bare(v) for v in have} | set((last or {}).get(key) or [])
            extra = [v for v in _values(theirs[key]) if _bare(v) not in known]
            if not extra:
                out += lines
            elif any(line.strip().startswith("- ") for line in lines[1:]):
                n = len(lines)
                while not lines[n - 1].strip():
                    n -= 1
                indent = next(line for line in lines[1:] if line.strip().startswith("- ")).split("-", 1)[0]
                out += lines[:n] + [f"{indent}- {v}" for v in extra] + lines[n:]
            else:
                out += [f"{key}:"] + [f"  - {v}" for v in have + extra]
        elif _values(theirs[key]) and (last is None or last.get(key) == _scalar(lines)):
            out += theirs[key]
        else:
            out += lines
    for key, lines in _blocks(new):
        if key not in seen and (last is None or key not in last):
            out += lines
    return "\n".join(out)


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write a temp file and rename it into place, so Obsidian never sees half a note.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".carrel-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def sync_safely(conn, item_id, vault_dir: Path, *, port: int, project: str) -> bool:
    """Sync, recording a conflict instead of raising. False on conflict."""
    try:
        sync(conn, item_id, vault_dir, port=port, project=project)
        return True
    except Conflict:
        conn.execute("UPDATE items SET vault_conflict=1 WHERE id=?", (item_id,))
        conn.commit()
        return False


def keep_vault_version(conn, item_id, vault_dir: Path, *, port: int, project: str) -> None:
    """Resolve a conflict in favour of the vault copy: its transcription becomes a new version. (Notes
    and the rest of the note are the vault's anyway; Summary comes from Carrel's records.)"""
    item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not item["vault_filename"]:
        raise ValueError("item has not been sent to the vault")
    path = vault_dir / item["vault_filename"]
    if path.exists():  # a note deleted in Obsidian has nothing to keep; it is recreated below
        if transcription := _owned(path.read_bytes().decode("utf-8", errors="replace"))[OWNED.index("Transcription")]:
            versions.edit_transcription(conn, item_id, transcription)
    sync(conn, item_id, vault_dir, port=port, project=project, force=True)


def _norm(title: str | None) -> str:
    return re.sub(r"\W+", " ", (title or "").lower()).strip()


def match_notes(conn, vault_dir: Path) -> list[dict]:
    """Each source note in vault_dir that no item has yet, with the items it seems to be: the item
    imported from it, else items with a scan it embeds, else the same title and date, else title alone."""
    from carrel import obsidian
    by_scan, by_title_date, by_title, by_note = {}, {}, {}, {}
    for item_id, path in conn.execute("SELECT item_id, path FROM pages"):
        by_scan.setdefault(Path(path).name.lower(), set()).add(item_id)
    for row in conn.execute("SELECT id, title, date, extra FROM items"):
        extra = json.loads(row["extra"]) if (row["extra"] or "").startswith("{") else {}
        if note := extra.get("obsidian_note"):
            by_note[note] = row["id"]
        by_title_date.setdefault((_norm(row["title"]), (row["date"] or "")[:10]), set()).add(row["id"])
        by_title.setdefault(_norm(row["title"]), set()).add(row["id"])
    taken = {r[0].lower() for r in conn.execute("SELECT vault_filename FROM items WHERE vault_filename IS NOT NULL")}
    found = []
    for note in sorted(vault_dir.glob("*.md")):
        if note.name.lower() in taken:
            continue
        fields, body = obsidian.frontmatter(note.read_text(encoding="utf-8", errors="replace"))
        title, date = str(fields.get("title") or note.stem), str(fields.get("date") or "")[:10]
        scans = [Path(e.strip()).name.lower() for e in obsidian.EMBED.findall(body) if obsidian.SCAN.search(e.strip())]
        for how, ids in (("imported from this note", {by_note[note.name]} if note.name in by_note else set()),
                         ("same scan", set().union(*(by_scan.get(s, set()) for s in scans))),
                         ("same title and date", by_title_date.get((_norm(title), date), set()) if date else set()),
                         ("same title only", by_title.get(_norm(title), set()))):
            if ids:
                break
        else:
            how, ids = "no match", set()
        source = fields.get("source")
        found.append({"note": note, "title": title, "date": date, "how": how, "ids": sorted(ids),
                      "source": source if isinstance(source, str) else ""})
    return found


def plan_adoption(conn, found: list[dict], reviewed: dict[str, int | None] | None = None) -> tuple[list[tuple[Path, int]], list[dict]]:
    """(note, item) pairs safe to adopt, and the notes left for review, each with a reason. Sure:
    the note an item was imported from; one item with its scan and its title or date; one item with
    its title and date. `reviewed` adds Jason's picks ({note file name: item id}) from the review sheet;
    a note whose row he left blank (None) is left alone.
    An item claimed by two notes, or already in the vault outside Carrel/, goes to review."""
    reviewed = reviewed or {}
    items = {r["id"]: r for r in conn.execute("SELECT id, title, date, vault_filename FROM items")}
    picks, review = {}, []
    for f in found:
        f = {**f, "reason": ""}
        item_id = reviewed.get(f["note"].name)
        if f["note"].name in reviewed and item_id is None:
            review.append({**f, "reason": "left blank in the review sheet"})
            continue
        if item_id is None and len(f["ids"]) == 1:
            only = items[f["ids"][0]]
            sure = (f["how"] in ("imported from this note", "same title and date")
                    or f["how"] == "same scan" and (_norm(only["title"]) == _norm(f["title"])
                                                    or (only["date"] or "")[:10] == f["date"] != ""))
            item_id = only["id"] if sure else None
        if item_id is None:
            f["reason"] = {"no match": "no match", "same title only": "same title, different or no date"}.get(
                f["how"], f"{f['how']}: {len(f['ids'])} items" if len(f["ids"]) > 1 else f"{f['how']}, but title and date differ")
        elif item_id not in items:
            f["reason"] = f"item {item_id} doesn't exist"
        elif (items[item_id]["vault_filename"] or "Carrel/").split("/")[0] != "Carrel":
            f["reason"] = f"item {item_id} already has the note {items[item_id]['vault_filename']}"
        else:
            picks.setdefault(item_id, []).append(f)
            continue
        review.append(f)
    sure = []
    for item_id, notes in picks.items():
        chosen = [f for f in notes if reviewed.get(f["note"].name)]  # Jason's pick wins over a sure match
        if len(notes) == 1 or len(chosen) == 1:
            keep = (chosen or notes)[0]
            sure.append((keep["note"], item_id))
            review += [{**f, "ids": [item_id], "reason": f"item {item_id} went to {keep['note'].stem}"}
                       for f in notes if f is not keep]
        else:
            review += [{**f, "ids": [item_id], "reason": f"item {item_id} matches {len(notes)} notes"} for f in notes]
    return sure, review


def write_review_sheet(conn, review: list[dict], path: Path, port: int) -> None:
    """The notes to check, one per row, with their candidate items; fill in adopt_id to adopt one."""
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["note", "note_date", "note_source", "why", "candidates", "adopt_id"])
        for r in review:
            if r["reason"] == "no match":
                continue
            candidates = "\n".join(
                f"{c['id']}: {c['title']} ({'; '.join(v for v in (c['date'], c['collection'], f"Box {c['box']}" if c['box'].isdigit() else c['box'], c['folder']) if v)}) http://127.0.0.1:{port}/items/{c['id']}"
                for c in conn.execute(f"SELECT * FROM items WHERE id IN ({','.join('?' * len(r['ids']))}) ORDER BY date",
                                      r["ids"]))
            w.writerow([r["note"].stem, r["date"], r["source"], r["reason"], candidates, ""])


def read_review_sheet(path: Path) -> dict[str, int | None]:
    """{note file name: item id}, and None for a row left blank (that note is left alone)."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        return {f"{row['note']}.md": int(v) if (v := (row.get("adopt_id") or "").strip()).isdigit() else None
                for row in csv.DictReader(f)}


def take_hand_transcription(conn, item_id, note: Path) -> bool:
    """When Carrel has no transcription of the item and its note has one, that becomes the item's
    transcription (origin user). True if it did."""
    current = versions.current_transcription(conn, item_id)
    hand = _owned(note.read_bytes().decode("utf-8", errors="replace"))[OWNED.index("Transcription")]
    if hand and not (current and current["text"].strip()):
        versions.add_transcription(conn, item_id, hand, origin="user")
        conn.commit()
        return True
    return False


def adopt(conn, note: Path, item_id: int, vault_dir: Path, *, port: int, project: str) -> bool:
    """Make `note` the item's vault note and merge Carrel's parts into it. A transcription in the note
    when Carrel has none becomes the item's transcription (origin user). False when the note's own
    transcription differs from Carrel's (a conflict, for Upkeep); the note is then left as it is."""
    take_hand_transcription(conn, item_id, note)
    conn.execute("UPDATE items SET vault_filename=?, vault_fingerprint=NULL, vault_fields=NULL WHERE id=?",
                 (note.relative_to(vault_dir).as_posix(), item_id))
    conn.commit()
    return sync_safely(conn, item_id, vault_dir, port=port, project=project)
