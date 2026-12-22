"""Library queries: search, filters, paging and status labels."""

import re
import sqlite3

from carrel.gemini import DECLINED, DECLINED_PAGE

PAGE_SIZE = 100

LATEST_REVIEWED = ("(SELECT reviewed FROM transcriptions t WHERE t.item_id = i.id"
                   " ORDER BY t.id DESC LIMIT 1)")
MISSING = "EXISTS (SELECT 1 FROM pages p WHERE p.item_id = i.id AND p.missing = 1)"
# A whole page with articles cut from it steps aside: hidden from the default list and bulk runs.
# An item appended to another (versions.append_item) steps aside the same way.
ARCHIVED = ("(EXISTS (SELECT 1 FROM pages p JOIN pages q ON q.source_page_id = p.id WHERE p.item_id = i.id)"
            " OR json_extract(i.extra, '$.appended_to') IS NOT NULL)")
LATEST_JOB = "(SELECT status FROM jobs j WHERE j.item_id = i.id ORDER BY j.id DESC LIMIT 1)"
# Some page is still a placeholder for one Gemini declined (until someone types it in). Only a version with
# a declined page among its page_models can hold one, and asking that first spares reading every item's
# whole text (CASE, because SQLite reads both sides of an AND).
PARTIAL = (f"coalesce((SELECT CASE WHEN instr(t.page_models, '{DECLINED}') THEN instr(t.text, '{DECLINED_PAGE}') END"
           " FROM transcriptions t WHERE t.item_id = i.id ORDER BY t.id DESC LIMIT 1), 0) > 0")
ROW_COLUMNS = (
    f"i.*, {LATEST_REVIEWED} AS reviewed, {LATEST_JOB} AS job_status, {MISSING} AS missing,"
    f" {PARTIAL} AS partial,"
    " (SELECT count(*) FROM pages p WHERE p.item_id = i.id) AS npages,"
    " (SELECT id FROM pages p WHERE p.item_id = i.id ORDER BY position LIMIT 1) AS first_page_id"
)
DEFAULT_SORT = "date"  # with no sort or recent view chosen: oldest first, undated last
# Sortable columns (?sort=date, ?sort=-date for descending); blanks always sort last.
SORTS = {"title": "i.title", "date": "i.date", "creator": "i.creator"}
# Sidebar views over the last RECENT_DAYS: key -> (label, condition, when; newest first unless sorted).
RECENT_DAYS = 7
_LAST_GEMINI = "(SELECT max(t.created_at) FROM transcriptions t WHERE t.item_id = i.id AND t.origin = 'gemini')"
RECENT = {
    "added": ("Added", "i.created_at >= datetime('now', ?)", "i.created_at"),
    "transcribed": ("Transcribed", f"{_LAST_GEMINI} >= datetime('now', ?)", _LAST_GEMINI),
}
# Lists ("Chapter 2", "Cattle Industry") are tags named list/<name>, so an emptied list disappears.
LIST_PREFIX = "list/"
STATUS_WHERE = {
    "untranscribed": "i.transcribed = 0 AND i.no_transcribe = 0",
    "not transcribing": "i.no_transcribe = 1",
    "partial": PARTIAL,
    "unreviewed": f"i.transcribed = 1 AND coalesce({LATEST_REVIEWED}, 0) = 0",
    "reviewed": f"{LATEST_REVIEWED} = 1",
    "processed": "i.processed = 1",
    "missing files": MISSING,
    # As status_label has it: the last job failed and there's no text yet (not set aside).
    "failed": f"{LATEST_JOB} = 'failed' AND i.transcribed = 0 AND i.no_transcribe = 0",
    "untitled": "(trim(coalesce(i.title, '')) = '' OR lower(trim(i.title)) = 'untitled')",
    "archived": ARCHIVED,
}


def _stem(word: str) -> str:
    """Drop a common ending, so "curtailing" also finds "curtail" and "curtailment" as a prefix."""
    # ponytail: crude suffix list, not Porter; the index itself stays unstemmed for Analytics' exact phrases
    for end in ("ing", "ed", "es", "s"):
        if word.lower().endswith(end) and len(word) - len(end) >= 4:
            return word[:-len(end)]
    return word


def _term(word: str) -> str:
    """One typed word as a quoted prefix term. The index splits a word at an apostrophe, so the letters
    after one must not become a term of their own (as "s"* it matched most of the archive, slowly):
    a possessive's ending is dropped ("Watt's" finds Watt), and anything else stays together as a
    phrase ("O'Mahoney"; "don't" exactly, since its last letter is no prefix worth following)."""
    parts = re.split("['’]", re.sub("['’]s$", "", word, flags=re.IGNORECASE))
    if len(parts) == 1:
        return f'"{_stem(parts[0])}"*'
    return f'"{" ".join(parts)}"' + ("*" if len(parts[-1]) > 2 else "")


def fts_query(q: str) -> str:
    """Each word as a quoted prefix term, so FTS syntax typed in the search box can't break it.
    A leading "title:" searches titles only."""
    title = re.match(r"\s*title:", q, re.IGNORECASE)
    terms = " ".join(_term(word) for word in re.findall(r"\w+(?:['’]\w+)*", q[title.end():] if title else q))
    return f"title : ({terms})" if title and terms else terms


PAGE_COUNT = "(SELECT count(*) FROM pages p WHERE p.item_id = i.id)"
# Length filter: value -> (menu label, SQL condition on the item's page count).
LENGTHS = {
    "5": ("up to 5 pages", f"{PAGE_COUNT} <= 5"),
    "20": ("up to 20 pages", f"{PAGE_COUNT} <= 20"),
    "50": ("up to 50 pages", f"{PAGE_COUNT} <= 50"),
    "over50": ("over 50 pages", f"{PAGE_COUNT} > 50"),
}

VAULT = {  # the Library's Obsidian filter: value -> (label, SQL)
    "sent": ("sent", "i.vault_filename IS NOT NULL"),
    "unsent": ("not sent", "i.vault_filename IS NULL"),
}


def _items(sort: str = "", q: str = "") -> str:
    """The FROM clause for rows in order_by's order. A search with no sort chosen brings each hit's score,
    read in one pass over the index (asked once per row it took 2.4 s for 1,600 hits); CROSS JOIN keeps
    SQLite reading the hits first. A title hit counts ten times a body hit."""
    if not sort and (match := fts_query(q)):
        match = match.replace("'", "''")  # fts_query leaves only words, but quote it anyway
        return ("(SELECT rowid, bm25(search, 10, 2, 1, 1, 1, 2) AS score FROM search"
                f" WHERE search MATCH '{match}') hit CROSS JOIN items i ON i.id = hit.rowid")
    return "items i"


def effective_sort(sort: str = "", recent: str = "", q: str = "") -> str:
    """The sort key order_by will use ("" for best match or a recent view, which order themselves)."""
    if not sort and (fts_query(q) or recent in RECENT):
        return ""
    return sort if sort.lstrip("-") in SORTS else DEFAULT_SORT


def year_group(date: str) -> str:
    """The date-sorted Library's group heading: the year, "Other dates" for text that doesn't start
    with one (the same test order_by sorts them last by), "No date" for blank."""
    if not date:
        return "No date"
    return date[:4] if re.match(r"[12][0-9]{3}", date) else "Other dates"


def order_by(sort: str = "", recent: str = "", q: str = "") -> str:
    if not sort and fts_query(q):  # best match first, with the score _items joins
        return "hit.score, i.id"
    if not sort and recent in RECENT:
        return f"{RECENT[recent][2]} DESC, i.id DESC"
    sort = effective_sort(sort, recent, q)
    column = SORTS[sort.lstrip("-")]
    # Blanks last; for dates also anything not starting with a year ("Summer 1981", "DRAFT").
    last = f"{column} NOT GLOB '[12][0-9][0-9][0-9]*'" if column == "i.date" else f"{column} = ''"
    return f"{last}, {column} COLLATE NOCASE{' DESC' if sort.startswith('-') else ''}, i.id"


def recent_counts(conn, **filters) -> dict[str, int]:
    """How many items each recent view shows, within the filters its sidebar link keeps."""
    counts = {}
    for key in RECENT:
        where, params = _where(**{**filters, "recent": key})
        counts[key] = conn.execute(f"SELECT count(*) FROM items i WHERE {where}", params).fetchone()[0]
    return counts


# The sidebar's quick filters under All items: label -> status filter.
QUICK = {"Needs review": "unreviewed", "Failed transcription": "failed", "Not transcribing": "not transcribing"}


def quick_counts(conn, **filters) -> dict[str, int]:
    """Counts for All items ("") and each quick filter, as their sidebar links show them: within the search
    and the other filters, outside any list or recent view."""
    where, params = _where(**{**filters, "status": "", "list": "", "recent": ""})
    sums = ", ".join(f"sum({STATUS_WHERE[status]})" for status in QUICK.values())
    row = conn.execute(f"SELECT count(*), {sums} FROM items i WHERE {where}", params).fetchone()
    return dict(zip(["", *QUICK.values()], (n or 0 for n in row)))


def _contains(text: str) -> str:
    """A LIKE pattern for text anywhere, with LIKE's own wildcards taken literally (ESCAPE '!')."""
    return "%" + re.sub(r"([!%_])", r"!\1", text) + "%"


def jump(conn, q: str, limit: int = 8) -> dict:
    """The header's Jump to box (issue #38): an item by number, items by title, then people, places,
    organizations, themes and lists by name. Every word must match; titles starting with the text come first."""
    q = q.strip()
    found = {"items": [], "entities": [], "lists": []}
    if not q:
        return found
    if re.fullmatch(r"#?\d+", q):
        found["items"] = conn.execute("SELECT id, title, publisher, date, page FROM items WHERE id=?",
                                      (int(q.lstrip("#")),)).fetchall()
    words = q.split()
    every = lambda col: " AND ".join([f"{col} LIKE ? ESCAPE '!'"] * len(words))
    patterns = [_contains(w) for w in words]
    found["items"] += conn.execute(
        f"SELECT i.id, i.title, i.publisher, i.date, i.page FROM items i WHERE {every('i.title')} AND NOT {ARCHIVED}"
        " ORDER BY i.title NOT LIKE ? ESCAPE '!', i.date, i.id LIMIT ?",
        (*patterns, _contains(q)[1:], limit)).fetchall()
    found["entities"] = conn.execute(
        "SELECT e.id, e.kind, e.name,"
        " (SELECT count(*) FROM item_entities ie WHERE ie.entity_id = e.id AND ie.accepted) AS n"
        f" FROM entities e WHERE {every('e.name')} ORDER BY n DESC, e.name LIMIT ?", (*patterns, 5)).fetchall()
    found["lists"] = [l for l in lists(conn) if all(w.lower() in l["name"].lower() for w in words)][:3]
    return found


def lists(conn, **filters) -> list[sqlite3.Row]:
    """Every list and how many items it holds. Given the Library's filters (even all empty), the count is
    of the items its sidebar link shows: within the search and the other filters."""
    count, params = "count(*)", []
    if filters:
        where, params = _where(**{**filters, "list": ""})
        count = f"sum(item_id IN (SELECT i.id FROM items i WHERE {where}))"
    return conn.execute(
        f"SELECT substr(tag, ?) AS name, {count} AS n FROM tags WHERE tag LIKE ? GROUP BY tag"
        " ORDER BY name COLLATE NOCASE", (len(LIST_PREFIX) + 1, *params, LIST_PREFIX + "%")).fetchall()


def item_lists(conn, item_id) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT substr(tag, ?) FROM tags WHERE item_id=? AND tag LIKE ? ORDER BY tag COLLATE NOCASE",
        (len(LIST_PREFIX) + 1, item_id, LIST_PREFIX + "%"))]


def add_to_list(conn, item_ids, name: str) -> None:
    conn.executemany("INSERT OR IGNORE INTO tags (item_id, tag) VALUES (?, ?)",
                     [(i, LIST_PREFIX + name) for i in item_ids])
    conn.commit()


def remove_from_list(conn, item_id, name: str) -> None:
    conn.execute("DELETE FROM tags WHERE item_id=? AND tag=?", (item_id, LIST_PREFIX + name))
    conn.commit()


def rename_list(conn, old: str, new: str) -> int:
    """Rename a list, or merge it into another list of that name; how many items it held."""
    conn.execute("INSERT OR IGNORE INTO tags (item_id, tag) SELECT item_id, ? FROM tags WHERE tag=?",
                 (LIST_PREFIX + new, LIST_PREFIX + old))
    n = conn.execute("DELETE FROM tags WHERE tag=?", (LIST_PREFIX + old,)).rowcount
    conn.commit()
    return n


def _where(q="", status="", collection="", doc_type="", creator="", entity_id=None,
           length="", list="", sort="", recent="", year_from=None, year_to=None, badge="", vault="") -> tuple[str, list]:  # sort only orders, see order_by
    clauses, params = [], []
    if year_from:  # dates start with the year ("1980", "1980-06", "1980-06-22"); undated items drop out
        clauses.append("substr(i.date, 1, 4) BETWEEN ? AND '9999'")
        params.append(f"{year_from:04d}")
    if year_to:
        clauses.append("substr(i.date, 1, 4) BETWEEN '0000' AND ?")
        params.append(f"{year_to:04d}")
    match = fts_query(q)
    if match:
        clauses.append("i.id IN (SELECT rowid FROM search WHERE search MATCH ?)")
        params.append(match)
    if status in STATUS_WHERE:
        clauses.append(STATUS_WHERE[status])
    if status != "archived":
        clauses.append(f"NOT {ARCHIVED}")
    if badge in STATES:  # exactly the items wearing this badge (the status filters above overlap)
        clauses.append(f"{LABEL} = ?")
        params.append(badge)
    if collection:
        clauses.append("i.collection = ?")
        params.append(collection)
    if doc_type:
        clauses.append("i.doc_type = ?")
        params.append(doc_type)
    if creator:  # one of the item's creators
        clauses.append("instr(';' || replace(i.creator, '; ', ';') || ';', ?) > 0")
        params.append(f";{creator};")
    if entity_id:
        clauses.append("i.id IN (SELECT item_id FROM item_entities WHERE entity_id=? AND accepted=1)")
        params.append(entity_id)
    if length in LENGTHS:
        clauses.append(LENGTHS[length][1])
    if vault in VAULT:
        clauses.append(VAULT[vault][1])
    if list:
        clauses.append("i.id IN (SELECT item_id FROM tags WHERE tag = ?)")
        params.append(LIST_PREFIX + list)
    if recent in RECENT:
        clauses.append(RECENT[recent][1])
        params.append(f"-{RECENT_DAYS} days")
    return " AND ".join(clauses) or "1", params


def query_items(conn, *, page=1, page_size=PAGE_SIZE, **filters) -> tuple[list[sqlite3.Row], int]:
    where, params = _where(**filters)
    total = conn.execute(f"SELECT count(*) FROM items i WHERE {where}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT {ROW_COLUMNS} FROM {_items(filters.get('sort', ''), filters.get('q', ''))} WHERE {where}"
        f" ORDER BY {order_by(filters.get('sort', ''), filters.get('recent', ''), filters.get('q', ''))} LIMIT ? OFFSET ?",
        [*params, page_size, (page - 1) * page_size],
    ).fetchall()
    return rows, total


def neighbors(conn, item_id, **filters) -> tuple[int | None, int | None, int, int]:
    """(prev id, next id, 1-based position, total) in query_items' order; position 0 if absent."""
    where, params = _where(**filters)
    ids = [r[0] for r in conn.execute(
        f"SELECT i.id FROM {_items(filters.get('sort', ''), filters.get('q', ''))} WHERE {where}"
        f" ORDER BY {order_by(filters.get('sort', ''), filters.get('recent', ''), filters.get('q', ''))}", params)]
    if item_id not in ids:
        return None, None, 0, len(ids)
    at = ids.index(item_id)
    return (ids[at - 1] if at else None, ids[at + 1] if at + 1 < len(ids) else None,
            at + 1, len(ids))


def item_row(conn, item_id) -> sqlite3.Row | None:
    return conn.execute(f"SELECT {ROW_COLUMNS} FROM items i WHERE i.id=?", (item_id,)).fetchone()


def untranscribed_in(conn, **filters) -> list[int]:
    """Ids of untranscribed items matching the filters, leaving out items
    whose last attempt failed (mostly recitation blocks, which fail again); retry those one by one."""
    where, params = _where(**{**filters, "status": "untranscribed"})
    where += f" AND coalesce({LATEST_JOB}, '') != 'failed'"
    return [r[0] for r in conn.execute(f"SELECT i.id FROM items i WHERE {where}", params)]


def split_names(value: str) -> list[str]:
    """A creator or recipient field's names: several are kept as "Alan Simpson; Malcolm Wallop"."""
    return [n.strip() for n in (value or "").split(";") if n.strip()]


def join_names(names) -> str:
    return "; ".join(dict.fromkeys(n.strip() for n in names if n.strip()))


VALUE_FIELDS = ("doc_type", "archive", "collection", "publisher")  # one value each, from a small set


def field_values(conn) -> dict[str, list[tuple[str, int]]]:
    """Each value used in these fields with how many items use it, most used first."""
    return {f: [tuple(r) for r in conn.execute(
        f"SELECT {f}, count(*) FROM items WHERE {f} != '' GROUP BY {f} ORDER BY count(*) DESC, {f}")]
        for f in VALUE_FIELDS}


def rename_value(conn, field: str, old: str, new: str, skip=()) -> list[int]:
    """Replace `old` with `new` in this field on every item (but those in `skip`); the changed ids."""
    if field not in VALUE_FIELDS:
        raise ValueError(field)
    ids = [r[0] for r in conn.execute(f"SELECT id FROM items WHERE {field}=?", (old,)) if r[0] not in skip]
    conn.executemany(f"UPDATE items SET {field}=?, updated_at=datetime('now') WHERE id=?", [(new, i) for i in ids])
    conn.commit()
    return ids


def past_names(conn) -> list[str]:
    """Every name used as a creator or recipient, for autocomplete."""
    return sorted({n for (value,) in conn.execute("SELECT creator FROM items UNION SELECT recipient FROM items")
                   for n in split_names(value)}, key=str.lower)


def display_title(row) -> str:
    """The title, or for an untitled item "Publisher, date, p. N" from what is known, else "Untitled"."""
    if row["title"]:
        return row["title"]
    keys = row.keys()
    page = row["page"] if "page" in keys and row["page"] else ""
    parts = [row[k] for k in ("publisher", "date") if k in keys and row[k]] + ([f"p. {page}"] if page else [])
    return ", ".join(parts) or "Untitled"


def status_label(row) -> str:
    if row["job_status"] in ("queued", "running"):
        return row["job_status"]
    if row["no_transcribe"] and not row["transcribed"]:
        return "not transcribing"
    if row["job_status"] == "failed" and not row["transcribed"]:
        return "failed"
    if row["missing"] and not row["transcribed"]:
        return "missing files"
    if row["partial"]:
        return "partial"
    if row["processed"]:
        return "processed"
    if row["reviewed"]:
        return "reviewed"
    return "transcribed" if row["transcribed"] else "untranscribed"


# The Transcription page's state bar, done to not-done; each item counted once, under its Library badge.
STATES = ("processed", "reviewed", "transcribed", "partial", "running", "queued", "failed", "missing files",
          "untranscribed", "not transcribing")


# status_label in SQL. The Transcription page counts with it and its state bar links to the Library's badge
# filter, which selects by it, so a segment's number is the number of items it opens. The two must agree.
LABEL = (f"CASE WHEN {LATEST_JOB} IN ('queued', 'running') THEN {LATEST_JOB}"
         " WHEN i.no_transcribe AND NOT i.transcribed THEN 'not transcribing'"
         f" WHEN {LATEST_JOB} = 'failed' AND NOT i.transcribed THEN 'failed'"
         f" WHEN {MISSING} AND NOT i.transcribed THEN 'missing files'"
         f" WHEN {PARTIAL} THEN 'partial'"
         " WHEN i.processed THEN 'processed'"
         f" WHEN {LATEST_REVIEWED} THEN 'reviewed'"
         " WHEN i.transcribed THEN 'transcribed' ELSE 'untranscribed' END")


def status_counts(conn) -> list[tuple[str, int]]:
    counts = dict(map(tuple, conn.execute(f"SELECT {LABEL}, count(*) FROM items i WHERE NOT {ARCHIVED} GROUP BY 1")))
    return [(s, counts[s]) for s in STATES if counts.get(s)]


def friendly_error(error: str) -> str:
    """A job error in plain words; the stored error keeps the API's own wording."""
    if "RECITATION" not in error:
        return error
    m = re.match(r"page (\d+):", error)
    where = f"page {m.group(1)}" if m else "every page"
    return (f"Gemini declined {where}: the text matched published material (its recitation filter)."
            " Gemini may refuse it again; a Claude model usually won't.")


FAILURE_KINDS = {"recitation": "recitation blocks", "network": "timeouts and dropped connections", "other": "other errors"}


def failure_kind(error: str) -> str:
    """Sorts a stored job error for the Transcription page's failure breakdown."""
    if "RECITATION" in error:
        return "recitation"
    if any(w in error.lower() for w in ("timed out", "timeout", "disconnected", "connection", "overloaded", "503", "502", "529")):
        return "network"
    return "other"


def facets(conn) -> dict:
    def distinct(column):
        return [r[0] for r in conn.execute(
            f"SELECT DISTINCT {column} FROM items WHERE {column} != '' ORDER BY {column}")]
    return {"collections": distinct("collection"), "doc_types": distinct("doc_type")}
