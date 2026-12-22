"""Import sources catalogued only in Obsidian (e.g. the Frank Barrett Papers, done after Tropy).

Reads the source notes in the vault's `05 Sources` (never writes them). A note belongs to a
collection when its `source` line names it, e.g. "Folder 4 Department of Ag: …, Box 5, Frank Barrett
Papers, American Heritage Center, University of Wyoming". Its embedded scans (`![[IMG_9593.pdf]]`)
are found by file name under the photo roots, as relinking does. Dry run unless applied.
"""

import difflib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from carrel import db, entities, gemini, newspapers, versions

EMBED = re.compile(r"!\[\[([^\]|#]+)")
SCAN = re.compile(r"(?i)\.(pdf|jpe?g|png|tiff?|heic)$")  # embeds that are scans (not Bases, notes, …)
WIKI = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")
# Obsidian notes' own sections -> Carrel note sections; any other section keeps its name, empty ones
# are dropped, and Images (the scans) and Transcription are handled separately.
NOTE_SECTIONS = {"Notes": "Content", "Initial Observations / Questions": "Questions"}
NOT_NOTES = {"Images", "Transcription"}
# Parts of a source line that are neither folder, box, collection nor archive.
NOISE = re.compile(r"(?i)^(collection number\b.*|\d{4}\s*[-–]\s*\d{4})$")
NAME_KINDS = {"people": "person", "organization": "organization", "locations": "place", "themes": "theme"}


def frontmatter(text: str) -> tuple[dict, str]:
    """The note's YAML frontmatter (scalars and '- item' lists only) and the body after it."""
    m = re.match(r"\A---\n(.*?)\n---\n?", text, re.DOTALL)
    if not m:
        return {}, text
    data, key = {}, None
    for line in m.group(1).splitlines():
        if re.match(r"\s+- ", line) and key:
            data.setdefault(key, [])
            if isinstance(data[key], list):
                data[key].append(line.split("- ", 1)[1].strip().strip('"').strip("'"))
        elif ":" in line and not line.startswith(" "):
            key, value = line.split(":", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            data[key] = value if value else []
    return data, text[m.end():]


def name(value: str) -> str:
    """'[[Lloyd Krause 1]]' -> 'Lloyd Krause' (Obsidian's numbered duplicates lose their number)."""
    m = WIKI.search(value)
    return re.sub(r"\s+\d+$", "", (m.group(1) if m else value).strip())


def names(value) -> list[str]:
    return [n for n in (name(v) for v in (value if isinstance(value, list) else [value] if value else [])) if n]


def sections(body: str) -> dict[str, str]:
    parts = re.split(r"^## (.+?)\s*$", body, flags=re.MULTILINE)
    return {h.strip(): b.strip() for h, b in zip(parts[1::2], parts[2::2])}


def split_source(source: str, collection: str) -> dict:
    """'Folder …, Box 5, Frank Barrett Papers, American Heritage Center, …' -> folder, box, archive.
    Date ranges and collection numbers ("…records, 1898-1990, Collection Number 01713, …") are dropped."""
    parts = [p.strip() for p in source.split(",") if not NOISE.match(p.strip())]
    at = next((i for i, p in enumerate(parts) if p.lower() == collection.lower()), None)
    if at is None:
        return {"folder": "", "box": "", "archive": ""}
    before, archive = parts[:at], ", ".join(parts[at + 1:])
    box_at = next((i for i, p in enumerate(before) if re.match(r"(?i)box\b", p)), None)
    box = re.sub(r"(?i)^box\s*", "", before[box_at]) if box_at is not None else ""
    folder = ", ".join(p for i, p in enumerate(before) if i != box_at)
    return {"folder": re.sub(r"(?i)^folder\s+", "Folder ", folder), "box": box, "archive": archive}


@dataclass
class Source:
    note: Path
    fields: dict
    entities: dict[str, list[str]]
    notes: str
    transcription: str
    embeds: list[str]
    files: list[Path] = field(default_factory=list)
    status: str = "new"  # new | present | probably present | duplicate | missing files | deleted | unsupported files

    @property
    def key(self) -> str:
        return f"obsidian:{self.note.name}"


def read(note: Path, collection: str, store_as: str = "") -> Source | None:
    """The note as a Source if its source line names `collection`; filed under `store_as` if given."""
    data, body = frontmatter(note.read_text(encoding="utf-8", errors="replace"))
    source = data.get("source") or ""
    if isinstance(source, list) or collection.lower() not in source.lower():
        return None
    tags = data.get("tags") or []
    kind = next((t.rsplit("/", 1)[1] for t in tags if t.startswith("source/primary/")), "")
    by_section = sections(body)
    note_text = "\n\n".join(f"### {NOTE_SECTIONS.get(heading, heading)}\n{text}"
                            for heading, text in by_section.items() if text and heading not in NOT_NOTES)
    return Source(
        note=note,
        fields={"title": data.get("title") or note.stem,
                "creator": "; ".join(names(data.get("author") or data.get("creator"))),
                "recipient": "; ".join(names(data.get("recipient"))),
                "publisher": "; ".join(names(data.get("publication"))), "date": str(data.get("date") or ""),
                "doc_type": kind if kind in gemini.DOC_TYPES else ("document" if kind else ""),
                "collection": store_as or collection, **split_source(source, collection)},
        entities={kind_: names(data.get(key)) for key, kind_ in NAME_KINDS.items()},
        notes=note_text, transcription=by_section.get("Transcription", ""),
        embeds=[e for e in EMBED.findall(body) if SCAN.search(e.strip())],
    )


def plan(conn, sources_dir: Path, collection: str, index: dict[str, list[Path]], store_as: str = "") -> list[Source]:
    """Every note of this collection, with its scans located and whether it's already in Carrel.

    Obsidian duplicates ('X' and 'X 1' embedding the same scan) import once: the original, or else
    the note with more in it."""
    found = [s for note in sorted(Path(sources_dir).glob("*.md")) if (s := read(note, collection, store_as))]
    by_scan: dict[tuple, list[Source]] = {}
    for s in found:
        if s.embeds:
            by_scan.setdefault(tuple(sorted(e.lower() for e in s.embeds)), []).append(s)
    for group in by_scan.values():
        keep = min(group, key=lambda s: (bool(re.search(r" \d+$", s.note.stem)), -len(s.notes)))
        for s in group:
            if s is not keep:
                s.status = "duplicate"
    norm = lambda t: re.sub(r"\W+", " ", (t or "").lower()).strip()
    rows = conn.execute("SELECT title, date FROM items").fetchall()
    in_carrel = {(norm(r[0]), (r[1] or "")[:10]) for r in rows}
    titles = {norm(r[0]) for r in rows}
    for s in found:
        if s.status == "duplicate":
            continue
        if conn.execute("SELECT 1 FROM items WHERE import_key=?", (s.key,)).fetchone():
            s.status = "present"
        elif conn.execute("SELECT 1 FROM deleted_items WHERE import_key=?", (s.key,)).fetchone():
            s.status = "deleted"
        elif s.fields["date"] and (norm(s.fields["title"]), s.fields["date"][:10]) in in_carrel:
            s.status = "present"  # same title and date: most likely the Tropy copy of this source
        elif not s.fields["date"] and norm(s.fields["title"]) in titles:
            s.status = "probably present"  # undated, same title: skipped, and listed so it can be checked
        else:
            for embed in s.embeds:
                hits = index.get(Path(embed).name.lower(), [])
                # Several files with this name: prefer the one inside the collection's folder.
                best = next((h for h in hits if collection.lower() in str(h).lower()), hits[0] if hits else None)
                if best:
                    s.files.append(best)
            if not s.embeds or len(s.files) < len(s.embeds):
                s.status = "missing files"
            elif any(f.suffix.lower() not in newspapers.MIMETYPES for f in s.files):
                s.status = "unsupported files"  # TIFF, HEIC: Carrel can't show them yet
            elif all(conn.execute("SELECT 1 FROM pages WHERE path=?", (str(f.resolve()),)).fetchone() for f in s.files):
                s.status = "present"  # these scans are already in Carrel (e.g. from Tropy)
    return found


def add(conn, s: Source) -> int:
    """Create the item: fields, pages, names and themes, notes, and any hand transcription."""
    rows = [row for path in s.files for row in newspapers._page_rows(path)]
    columns = {**s.fields, "import_key": s.key,
               "extra": json.dumps({"obsidian_note": s.note.name})}
    item_id = conn.execute(f"INSERT INTO items ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                           list(columns.values())).lastrowid
    newspapers.insert_pages(conn, item_id, rows)
    for kind, kind_names in s.entities.items():
        for n in kind_names:
            entities.link(conn, item_id, kind, n, "user", accepted=True)
    if s.notes:
        versions.save_notes(conn, item_id, s.notes)
    if s.transcription:
        versions.add_transcription(conn, item_id, s.transcription, origin="user")
    db.reindex(conn, item_id)
    conn.commit()
    return item_id


def close_names(sources_dir: Path, collection: str) -> list[str]:
    """Collection names in the notes' source lines that look like a mistyped `collection`."""
    seen = set()
    for note in Path(sources_dir).glob("*.md"):
        source = frontmatter(note.read_text(encoding="utf-8", errors="replace"))[0].get("source") or ""
        if isinstance(source, str):
            seen.update(p.strip() for p in source.split(","))
    return difflib.get_close_matches(collection, sorted(seen), n=3, cutoff=0.8)


def report(plan_: list[Source], collection: str) -> str:
    counts = {k: sum(1 for s in plan_ if s.status == k)
              for k in ("new", "present", "probably present", "duplicate", "missing files", "deleted", "unsupported files")}
    lines = [f"{len(plan_)} notes in '{collection}': {counts['new']} new, {counts['present']} already in Carrel,"
             f" {counts['probably present']} probably in Carrel (undated, same title; skipped),"
             f" {counts['duplicate']} duplicate notes (same scan), {counts['missing files']} with scans not found,"
             f" {counts['deleted']} deleted in Carrel (skipped), {counts['unsupported files']} with TIFF or HEIC scans (skipped)."]
    for s in plan_:
        if s.status == "probably present":
            lines.append(f"  probably in Carrel: {s.note.stem}")
    for s in plan_:
        if s.status == "duplicate":
            lines.append(f"  duplicate: {s.note.stem} (same scan as another note; skipped)")
    for s in plan_:
        if s.status == "missing files":
            missing = [e for e in s.embeds if Path(e).name.lower() not in {f.name.lower() for f in s.files}]
            lines.append(f"  not found: {s.note.stem}: {', '.join(missing) or '(no embedded scan)'}")
    for s in plan_:
        if s.status == "unsupported files":
            lines.append(f"  can't import: {s.note.stem}: {', '.join(f.name for f in s.files if f.suffix.lower() not in newspapers.MIMETYPES)}")
    for s in [s for s in plan_ if s.status == "new"][:5]:
        f = s.fields
        lines.append(f"  e.g. {f['title']} | {f['date']} | {f['creator']} -> {f['recipient']} | {f['doc_type']}"
                     f" | Box {f['box']}, {f['folder']} | {', '.join(x.name for x in s.files)}")
    return "\n".join(lines)
