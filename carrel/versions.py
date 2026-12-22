"""Append-only versions of transcriptions and notes, with prompts and provenance."""

import hashlib
import json
import re
import sqlite3

from carrel import db

PROVENANCE = ("origin", "page_models", "prompt_id", "metadata_model", "metadata_prompt_id",
              "input_tokens", "output_tokens", "cost", "pipeline_version")


def _clean(text: str) -> str:
    return text.replace("\r\n", "\n")


def save_prompt(conn: sqlite3.Connection, text: str) -> int:
    sha = hashlib.sha256(text.encode()).hexdigest()
    conn.execute("INSERT OR IGNORE INTO prompts (sha256, text) VALUES (?, ?)", (sha, text))
    return conn.execute("SELECT id FROM prompts WHERE sha256=?", (sha,)).fetchone()[0]


def add_transcription(conn, item_id, text, *, origin, page_models=(), prompt_id=None,
                      metadata_model="", metadata_prompt_id=None, input_tokens=0,
                      output_tokens=0, cost=None, pipeline_version="", reviewed=False) -> int:
    version_id = conn.execute(
        "INSERT INTO transcriptions (item_id, text, origin, page_models, prompt_id,"
        " metadata_model, metadata_prompt_id, input_tokens, output_tokens, cost,"
        " pipeline_version, reviewed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (item_id, _clean(text), origin, json.dumps(list(page_models)), prompt_id,
         metadata_model, metadata_prompt_id, input_tokens, output_tokens, cost,
         pipeline_version, int(reviewed)),
    ).lastrowid
    # Free OCR is for search, not a transcription: the item stays untranscribed (issue #40).
    conn.execute("UPDATE items SET transcribed = transcribed OR ?, updated_at=datetime('now') WHERE id=?",
                 (origin != "ocr", item_id))
    db.reindex(conn, item_id)
    conn.commit()
    return version_id


def current_transcription(conn, item_id) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM transcriptions WHERE item_id=? ORDER BY id DESC LIMIT 1", (item_id,)
    ).fetchone()


def transcription_history(conn, item_id) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT t.*, p.text AS prompt_text, mp.text AS metadata_prompt_text"
        " FROM transcriptions t"
        " LEFT JOIN prompts p ON p.id = t.prompt_id"
        " LEFT JOIN prompts mp ON mp.id = t.metadata_prompt_id"
        " WHERE t.item_id=? ORDER BY t.id DESC",
        (item_id,),
    ).fetchall()


def _derive(conn, base: sqlite3.Row, text: str, *, origin: str | None = None,
            reviewed: bool = False) -> int:
    """A new version of base's item that carries base's provenance."""
    provenance = {key: base[key] for key in PROVENANCE}
    provenance["page_models"] = json.loads(provenance["page_models"])
    if origin:
        provenance["origin"] = origin
    return add_transcription(conn, base["item_id"], text, reviewed=reviewed, **provenance)


def edit_transcription(conn, item_id, text) -> int | None:
    """Save an edit as a 'user' version keeping the predecessor's provenance."""
    text = _clean(text)
    base = current_transcription(conn, item_id)
    if text.strip() == (base["text"] if base else "").strip():
        return None
    if base is None:
        return add_transcription(conn, item_id, text, origin="user")
    return _derive(conn, base, text, origin="user")


def mark_reviewed(conn, item_id) -> int:
    base = current_transcription(conn, item_id)
    if base is None:
        raise ValueError("no transcription to review")
    return _derive(conn, base, base["text"], reviewed=True)


def mark_unreviewed(conn, item_id) -> int:
    """Undo a review: the same text again as a new, unreviewed version (history keeps both)."""
    base = current_transcription(conn, item_id)
    if base is None:
        raise ValueError("no transcription to un-review")
    return _derive(conn, base, base["text"], reviewed=False)


def restore_transcription(conn, version_id) -> int:
    base = conn.execute("SELECT * FROM transcriptions WHERE id=?", (version_id,)).fetchone()
    return _derive(conn, base, base["text"], origin="user")


def current_notes(conn, item_id) -> str:
    row = conn.execute(
        "SELECT text FROM notes WHERE item_id=? ORDER BY id DESC LIMIT 1", (item_id,)
    ).fetchone()
    return row["text"] if row else ""


def notes_history(conn, item_id) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM notes WHERE item_id=? ORDER BY id DESC", (item_id,)
    ).fetchall()


# New notes start from these headings (after Rachel Grace Newman's logging columns): what the
# source says, what I could use it for, and what it makes me ask. Level 3, so in the vault they nest
# under the note's "## Notes". "Images" is still read when written (the export has a column for it),
# but isn't in the template: the transcription already marks photos, maps, charts and cartoons.
NOTE_SECTIONS = ("Content", "Analytic use", "Questions", "Images")
NOTES_TEMPLATE = "\n\n".join(f"### {s}\n" for s in NOTE_SECTIONS[:3])
SECTION_HEADING = re.compile(r"^### (.+?)\s*$", re.MULTILINE)


def note_sections(text: str) -> dict[str, str]:
    """Each template section's text; anything outside them goes under "Other"."""
    parts = SECTION_HEADING.split(text)  # [before, heading, body, heading, body, ...]
    out = {s: "" for s in NOTE_SECTIONS}
    other = [parts[0].strip()]
    for heading, body in zip(parts[1::2], parts[2::2]):
        if heading in out:
            out[heading] = (out[heading] + "\n\n" + body.strip()).strip()
        else:
            other.append(f"### {heading}\n{body.strip()}")
    out["Other"] = "\n\n".join(o for o in other if o).strip()
    return out


def save_notes(conn, item_id, text) -> int | None:
    """Save notes; None if unchanged. The bare template (headings, nothing under them) counts as empty."""
    text = _clean(text)
    if not any(note_sections(text).values()):
        text = ""
    if text == current_notes(conn, item_id):
        return None
    note_id = conn.execute(
        "INSERT INTO notes (item_id, text) VALUES (?, ?)", (item_id, text)
    ).lastrowid
    conn.execute("UPDATE items SET updated_at=datetime('now') WHERE id=?", (item_id,))
    db.reindex(conn, item_id)
    conn.commit()
    return note_id


def restore_notes(conn, version_id) -> int | None:
    row = conn.execute("SELECT * FROM notes WHERE id=?", (version_id,)).fetchone()
    return save_notes(conn, row["item_id"], row["text"])


PAGE_MARKER = re.compile(r"<!-- page (\d+) -->")
# Item columns that describe where a clipping came from, not the article in it.
SPLIT_COLUMNS = ("doc_type", "date", "publisher", "page", "archive", "collection", "box", "folder")


def split_text(text: str, position: int, npages: int) -> tuple[str, str] | None:
    """(the other pages, renumbered; the page at `position` as page 1), or None when the page
    markers don't run 1..npages in order, so nothing can be split safely."""
    parts = PAGE_MARKER.split(text)  # [before, "1", section, "2", section, ...]
    if parts[0].strip() or [int(n) for n in parts[1::2]] != list(range(1, npages + 1)):
        return None
    sections = [s.strip() for s in parts[2::2]]
    moved = sections.pop(position - 1)
    rest = "\n\n".join(f"<!-- page {n} -->\n\n{s}" for n, s in enumerate(sections, 1))
    return rest + "\n", f"<!-- page 1 -->\n\n{moved}\n"


# Filled on the target from the appended item only where the target's is empty.
FILL_COLUMNS = ("title", "doc_type", "date", "creator", "recipient", "publisher", "archive", "collection",
                "box", "folder", "page", "summary")


def append_item(conn, source_id: int, target_id: int) -> None:
    """The reverse of split_page: the source's pages go after the target's, its transcription after the
    target's (page markers renumbered, models per page carried), its tags, lists and notes join the
    target's. The target keeps its metadata, taking the source's only where its own is empty. The source
    isn't deleted (its history and costs stay): it steps aside like an archived page, marked appended_to."""
    if source_id == target_id:
        raise ValueError("an item can't be appended to itself")
    source = conn.execute("SELECT * FROM items WHERE id=?", (source_id,)).fetchone()
    target = conn.execute("SELECT * FROM items WHERE id=?", (target_id,)).fetchone()
    if not source or not target:
        raise ValueError("no such item")
    if json.loads(source["extra"]).get("appended_to") or json.loads(target["extra"]).get("appended_to"):
        raise ValueError("that item was already appended to another")
    moving = [r[0] for r in conn.execute("SELECT id FROM pages WHERE item_id=? ORDER BY position", (source_id,))]
    n = conn.execute("SELECT count(*) FROM pages WHERE item_id=?", (target_id,)).fetchone()[0]
    if not moving:
        raise ValueError("this item has no pages to append")
    s, t = current_transcription(conn, source_id), current_transcription(conn, target_id)
    if (s is None) != (t is None):
        raise ValueError("one is transcribed and the other isn't: transcribe it first, so the text can be carried over")

    for position, page_id in enumerate(moving, n + 1):
        conn.execute("UPDATE pages SET item_id=?, position=? WHERE id=?", (target_id, position, page_id))
    if s and t:
        moved = PAGE_MARKER.sub(lambda m: f"<!-- page {int(m[1]) + n} -->", s["text"]).strip()
        if not PAGE_MARKER.search(s["text"]):
            moved = f"<!-- page {n + 1} -->\n\n{moved}"
        both_llm = s["origin"] == t["origin"] == "gemini"
        add_transcription(conn, target_id, t["text"].rstrip() + "\n\n" + moved + "\n",
                          reviewed=bool(s["reviewed"] and t["reviewed"]),
                          **{**{key: t[key] for key in PROVENANCE}, "origin": "gemini" if both_llm else "user",
                             "page_models": json.loads(t["page_models"]) + json.loads(s["page_models"]),
                             "input_tokens": 0, "output_tokens": 0, "cost": None})  # cost stays where it was spent
    blanks = [c for c in FILL_COLUMNS if not target[c] and source[c]]
    if blanks:
        conn.execute(f"UPDATE items SET {', '.join(f'{c}=?' for c in blanks)} WHERE id=?",
                     [source[c] for c in blanks] + [target_id])
    # People, places, themes: an accepted link on either side stays accepted. Moved, not copied, so
    # nothing is counted twice; likewise tags and lists.
    conn.execute("INSERT INTO item_entities (item_id, entity_id, origin, accepted)"
                 " SELECT ?, entity_id, origin, accepted FROM item_entities WHERE item_id=? AND true"
                 " ON CONFLICT (item_id, entity_id) DO UPDATE SET accepted = max(accepted, excluded.accepted)",
                 (target_id, source_id))
    conn.execute("DELETE FROM item_entities WHERE item_id=?", (source_id,))
    conn.execute("INSERT OR IGNORE INTO tags (item_id, tag) SELECT ?, tag FROM tags WHERE item_id=?", (target_id, source_id))
    conn.execute("DELETE FROM tags WHERE item_id=?", (source_id,))
    # Highlights follow their paragraphs (the ^block ids came over with the text), pages renumbered.
    conn.execute("UPDATE OR IGNORE highlights SET item_id=?, page=page+? WHERE item_id=?", (target_id, n, source_id))
    source_notes = current_notes(conn, source_id)
    if any(note_sections(source_notes).values()):
        mine = current_notes(conn, target_id).rstrip()
        save_notes(conn, target_id, (mine + "\n\n" if mine else "") +
                   f"### Notes from the appended pages (item {source_id})\n{source_notes.strip()}\n")
    conn.execute("UPDATE items SET extra=json_set(extra, '$.appended_to', ?), updated_at=datetime('now') WHERE id=?",
                 (target_id, source_id))
    conn.execute("UPDATE items SET updated_at=datetime('now') WHERE id=?", (target_id,))
    db.reindex(conn, source_id)
    db.reindex(conn, target_id)
    conn.commit()


def split_page(conn, item_id: int, page_id: int) -> int:
    """Move one page of a multi-page item to a new item with the same source metadata (title
    left empty), splitting the current transcription at its page markers when they line up.
    The original keeps its title, summary, tags and entities. Returns the new item's id."""
    pages = conn.execute("SELECT id FROM pages WHERE item_id=? ORDER BY position", (item_id,)).fetchall()
    ids = [p["id"] for p in pages]
    if len(ids) < 2 or page_id not in ids:
        raise ValueError("only a page of a multi-page item can be split off")
    position = ids.index(page_id) + 1
    cols = ", ".join(SPLIT_COLUMNS)
    new_id = conn.execute(f"INSERT INTO items (title, {cols}) SELECT '', {cols} FROM items WHERE id=?",
                          (item_id,)).lastrowid
    conn.execute("UPDATE pages SET item_id=?, position=1 WHERE id=?", (new_id, page_id))
    for n, pid in enumerate([i for i in ids if i != page_id], 1):
        conn.execute("UPDATE pages SET position=? WHERE id=?", (n, pid))
    base = current_transcription(conn, item_id)
    halves = split_text(base["text"], position, len(ids)) if base else None
    if halves:
        rest, moved = halves
        models = json.loads(base["page_models"])
        page_model = [models.pop(position - 1)] if len(models) == len(ids) else []
        provenance = {key: base[key] for key in PROVENANCE}
        add_transcription(conn, new_id, moved, reviewed=bool(base["reviewed"]),
                          **{**provenance, "page_models": page_model, "input_tokens": 0,
                             "output_tokens": 0, "cost": None})
        add_transcription(conn, item_id, rest, reviewed=bool(base["reviewed"]),
                          **{**provenance, "page_models": models if page_model else json.loads(base["page_models"])})
        # Highlights follow their paragraphs: those whose ^block id left with the page go to the new
        # item, with their theme; the rest keep their page numbers in step.
        for h in conn.execute("SELECT id, theme, block_id FROM highlights WHERE item_id=?", (item_id,)).fetchall():
            if f"^{h['block_id']}" in moved:
                conn.execute("UPDATE highlights SET item_id=?, page=min(page, 1) WHERE id=?", (new_id, h["id"]))
                conn.execute("INSERT OR IGNORE INTO item_entities (item_id, entity_id, origin, accepted)"
                             " SELECT ?, ie.entity_id, ie.origin, ie.accepted FROM item_entities ie"
                             " JOIN entities e ON e.id=ie.entity_id"
                             " WHERE ie.item_id=? AND e.kind='theme' AND lower(e.name)=lower(?)",
                             (new_id, item_id, h["theme"]))
        conn.execute("UPDATE highlights SET page=page-1 WHERE item_id=? AND page>?", (item_id, position))
    conn.execute("UPDATE items SET updated_at=datetime('now') WHERE id IN (?, ?)", (item_id, new_id))
    db.reindex(conn, item_id)
    db.reindex(conn, new_id)
    conn.commit()
    return new_id
