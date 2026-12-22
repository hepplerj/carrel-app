"""Carrel for agents: a read-only MCP server over carrel.db (`carrel mcp`, stdio).

Gives an agent (Claude Code, Claude desktop) tools to orient, search by words, by meaning or in date
order, read sources whole, check a quote against the text (verify), follow people and places (entity,
named, together), and read Jason's own analysis notes. The steps an agent should follow are one file,
WORKFLOW, served as the `historical_query` prompt and read by Claude Code as a skill. Never writes: the
connection is opened with SQLite's query_only. Every result carries the item id and its link, and
says whether a transcription is reviewed or still the LLM's.
"""

import difflib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

from carrel import analysis, leads, library, seealso, versions

INSTRUCTIONS = """\
Carrel is Jason Heppler's catalog of archival sources (letters, memos, newspaper clippings, reports;
mostly 1940s-1990s, on western public lands, grazing and the Sagebrush Rebellion), with page-by-page
transcriptions, his notes, and his Obsidian analysis notes.

Work by searching, then reading: the archive is far too large to read at once. Start with `overview`,
then `search` (words; by_meaning=True adds sources close in meaning) or `similar` (meaning; `see_also` for what Jason's own notes put near a source or note), `read` the sources that matter, `keyword_in_context`
for how a phrase is used, `entity` for a person, place or organization, `analysis_notes` for Jason's
own thinking.

Read a source before quoting it, and run `verify` on every quote: it says whether the words are in the
transcription and gives the page link to cite. Cite by item id with that link, e.g.
[#154, p. 2](http://127.0.0.1:5055/items/154?page=2). Never quote a summary. Say when a transcription is
unreviewed (written by an LLM and not yet checked by Jason). `named` shows who appears across a topic,
`together` the sources naming several people, `search(order="date")` a debate across the years. The
`historical_query` prompt holds the full steps.
"""

WORKFLOW = Path(__file__).parent.parent / ".claude/skills/historical-query/SKILL.md"


def workflow() -> str:
    """The steps for answering from the archive: the skill file's body, or '' where there is no file."""
    if not WORKFLOW.exists():
        return ""
    return WORKFLOW.read_text().split("\n---\n", 1)[-1].strip()


LINK = "http://127.0.0.1:5055/items/{}"
REVIEWED = "coalesce((SELECT t.reviewed FROM transcriptions t WHERE t.item_id = i.id ORDER BY t.id DESC LIMIT 1), 0)"
NOT_ARCHIVED = f"NOT {library.ARCHIVED}"


def connect(path: Path) -> sqlite3.Connection:
    """Read-only in effect: query_only refuses every write (a read-only open fails without WAL's -shm)."""
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _card(r) -> dict:
    """What every result says about a source."""
    return {"id": r["id"], "link": LINK.format(r["id"]), "title": library.display_title(r), "date": r["date"],
            "type": r["doc_type"], "creator": r["creator"], "recipient": r["recipient"],
            "publication": r["publisher"], "collection": r["collection"],
            "transcription": ("reviewed" if r["reviewed"] else "unreviewed LLM transcription") if r["transcribed"]
            else "not transcribed"}


def _filters(start_year, end_year, collection, doc_type, reviewed_only) -> tuple[str, list]:
    clauses, params = [NOT_ARCHIVED], []
    years, year_params = analysis._year_clause(start_year, end_year)
    if collection:
        clauses.append("i.collection = ?")
        params.append(collection)
    if doc_type:
        clauses.append("i.doc_type = ?")
        params.append(doc_type)
    if reviewed_only:
        clauses.append(f"{REVIEWED} = 1")
    return " AND ".join(clauses) + years, params + year_params


CARD_COLUMNS = (f"i.id, i.title, i.date, i.doc_type, i.creator, i.recipient, i.publisher, i.collection,"
                f" i.page, i.transcribed, {REVIEWED} AS reviewed")


def overview(conn) -> dict:
    """The shape of the archive: sizes, years, types, collections, and how much is reviewed."""
    one = lambda sql: conn.execute(sql).fetchone()[0]
    count = lambda column: [{"value": v, "items": n} for v, n in conn.execute(
        f"SELECT {column}, count(*) FROM items i WHERE {column} != '' AND {NOT_ARCHIVED} GROUP BY 1 ORDER BY 2 DESC")]
    lo, hi = analysis.year_bounds(conn)
    return {
        "sources": one(f"SELECT count(*) FROM items i WHERE {NOT_ARCHIVED}"),
        "transcribed": one(f"SELECT count(*) FROM items i WHERE i.transcribed = 1 AND {NOT_ARCHIVED}"),
        "reviewed": one(f"SELECT count(*) FROM items i WHERE {REVIEWED} = 1 AND {NOT_ARCHIVED}"),
        "years": [lo, hi],
        "types": count("i.doc_type"),
        "collections": count("i.collection"),
        "analysis_notes": one("SELECT count(*) FROM analysis_notes"),
        "searchable_by_meaning": one("SELECT count(DISTINCT item_id) FROM passage_vectors"),
    }


STRAIGHT = str.maketrans("“”‘’", "\"\"''")
# Page markers and the tags transcriptions use, and nothing else: a stray "<" in OCR must not swallow the
# words after it, nor words slipped into a quote as a tag or comment be dropped from it.
MARKUP = re.compile(r"<!-- page \d+ -->|</?(?:u|br|sup|sub|i|s|p|small|span|center|pre|mark)\b[^>\n]*>")
KINDS = ("person", "organization", "place", "theme")

# A query's pieces: "phrases", brackets, and everything else up to a space, bracket or quote.
QUERY_PARTS = re.compile(r'"[^"]*"|[()]|[^\s()"]+')
KEEP = re.compile(r'(AND|OR|NOT|NEAR(/\d+)?|\w+:|\w+\*?|(\w+:)?\w+\*?)')  # FTS5 reads these as they are


def _fts_query(conn, query: str) -> tuple[str, str]:
    """The query as FTS5 will take it, and a note when it had to be rewritten. Curly quotes are
    straightened and words FTS5 can't read bare (states', Forest-Service, O'Toole) are quoted, keeping
    AND/OR/NOT, brackets and phrases; failing that, unbalanced brackets are dropped; failing that,
    all the words, without operators."""
    def valid(q):
        try:
            conn.execute("SELECT 1 FROM search WHERE search MATCH ? LIMIT 1", (q,)).fetchall()
            return True
        except sqlite3.OperationalError:
            return False

    # Curly quotes would be read as spaces, so “land grab” would be two words, not a phrase.
    straight = query.translate(STRAIGHT)
    if valid(straight):
        return straight, "" if straight == query else f"Read as: {straight}"
    quoted = " ".join(p if p.startswith('"') or p in "()" or KEEP.fullmatch(p) else f'"{p}"'
                      for p in QUERY_PARTS.findall(straight))
    for attempt in (quoted, quoted.replace("(", " ").replace(")", " ")):
        if valid(attempt):
            return attempt, f"Rewritten for SQLite FTS5 as: {attempt}"
    words = " ".join(f'"{w}"' for w in re.findall(r"\w+", straight) if w not in ("AND", "OR", "NOT", "NEAR"))
    tip = " FTS5 can't start with NOT: write `grazing NOT fees`, not `NOT fees`." if straight.lstrip().startswith("NOT") else ""
    return words, f"Couldn't read this as an FTS5 query, so searched for sources with all of these words: {words}.{tip}"


def search(conn, query: str, start_year: int | None = None, end_year: int | None = None, collection: str = "",
           doc_type: str = "", reviewed_only: bool = False, limit: int = 20, by_meaning: bool = False,
           order: str = "best", embed=None) -> dict:
    """Full-text search over transcriptions, notes, titles and creators, best matches first, each with
    a snippet. SQLite FTS5 syntax: plain words must all appear; "quoted phrases"; OR, AND, NOT (between
    terms, never first); (brackets); prefix*; NEAR(a b, 5); column:word for title, creator, collection,
    folder, transcription or notes. A query FTS5 can't read is rewritten, and `note` says how.
    With by_meaning, the query is also matched by meaning (as similar() does) and the two rankings are
    merged, so a source found only one way (an OCR misspelling, a paraphrase) still shows; each result
    says which way it was found, and `matches` still counts word matches only.
    order="date" is for chronologies: `by_year` counts the matches in each year, and the results are the
    best few from every year with a match, in date order (so there can be more than `limit` when more
    years match than that). Narrow with start_year / end_year where by_year is thick. Words only."""
    if order not in ("best", "date"):
        return {"error": f'order is "best" or "date", not {order!r}.'}
    match, note = _fts_query(conn, query)
    if not match.strip():
        return {"matches": 0, "shown": 0, "results": [], "note": "No words to search for."}
    where, params = _filters(start_year, end_year, collection, doc_type, reviewed_only)
    found = f"FROM search JOIN items i ON i.id = search.rowid WHERE search MATCH ? AND {where}"
    if order == "date":
        years: dict[str, list] = defaultdict(list)  # every hit's year and score, read in one pass
        for h in conn.execute(f"SELECT i.id, {analysis.YEAR} AS year, bm25(search) AS score {found}", (match, *params)):
            years[h["year"] if re.fullmatch(r"[12]\d{3}", h["year"]) else "undated"].append((h["score"], h["id"]))
        per_year = max(1, limit // max(len(years), 1))
        keep = [i for hits in years.values() for _, i in sorted(hits)[:per_year]]
        rows = conn.execute(f"SELECT {CARD_COLUMNS}, snippet(search, -1, '«', '»', ' … ', 32) AS snippet {found}"
                            f" AND i.id IN ({','.join('?' * len(keep)) or 'NULL'})"
                            f" ORDER BY i.date NOT GLOB '[12][0-9][0-9][0-9]*', i.date, i.id", (match, *params, *keep)).fetchall()
        if by_meaning:
            note = f"{note} Date order is words only.".strip()
        return {"matches": sum(map(len, years.values())), "shown": len(rows), **({"note": note} if note else {}),
                "by_year": [{"year": y, "matches": len(years[y])} for y in sorted(years, key=lambda y: (y == "undated", y))],
                "results": [{**_card(r), "snippet": r["snippet"]} for r in rows]}
    rows = conn.execute(f"SELECT {CARD_COLUMNS}, snippet(search, -1, '«', '»', ' … ', 32) AS snippet {found}"
                        f" ORDER BY bm25(search) LIMIT ?", (match, *params, max(limit, 50) if by_meaning else limit)).fetchall()
    total = conn.execute(f"SELECT count(*) {found}", (match, *params)).fetchone()[0]
    results = [{**_card(r), "snippet": r["snippet"]} for r in rows]
    if by_meaning:
        near = similar(conn, text=query, start_year=start_year, end_year=end_year, collection=collection,
                       doc_type=doc_type, reviewed_only=reviewed_only, limit=50, embed=embed)
        if "error" in near:
            note = f"{note} Words only: {near['error']}".strip()
        else:
            results = _fuse(results, near["results"])
    results = results[:limit]
    return {"matches": total, "shown": len(results), **({"note": note} if note else {}), "results": results}


def _fuse(words: list[dict], meaning: list[dict], k: int = 60) -> list[dict]:
    """Reciprocal rank fusion: a source scores 1/(k + rank) in each list it appears in, so one near the
    top of either list rises, and one in both rises further. k=60 is the usual constant."""
    score, merged = defaultdict(float), {}
    for way, ranked in (("words", words), ("meaning", meaning)):
        for rank, r in enumerate(ranked, 1):
            score[r["id"]] += 1 / (k + rank)
            m = merged.setdefault(r["id"], {"found_by": []})
            m.update(r)
            m["found_by"].append(way)
    for m in merged.values():
        m.pop("score", None)
    return sorted(merged.values(), key=lambda m: -score[m["id"]])


_passages: list[tuple[int, str, object]] | None = None


def _all_passages(conn):
    """Every embedded transcription passage (about 13,000), kept in memory after the first use."""
    global _passages
    if _passages is None:
        _passages = [(r[0], r[1], leads._vec(r[2])) for r in conn.execute("SELECT item_id, text, embedding FROM passage_vectors")]
    return _passages


def similar(conn, text: str = "", note: str = "", item_id: int | None = None, start_year: int | None = None,
            end_year: int | None = None, collection: str = "", doc_type: str = "", reviewed_only: bool = False,
            limit: int = 15, embed=None) -> dict:
    """Sources whose passages are closest in meaning to some text, to one of Jason's analysis notes
    (by title), or to another source (by id); each with its best-matching passage."""
    if note:
        row = conn.execute("SELECT vector FROM analysis_notes WHERE lower(title) = lower(?) AND vector IS NOT NULL",
                           (note,)).fetchone()
        if not row:
            return {"error": f"No embedded analysis note titled {note!r}; see analysis_notes()."}
        target = leads._vec(row[0])
    elif item_id is not None:
        vecs = [leads._vec(r[0]) for r in conn.execute("SELECT embedding FROM passage_vectors WHERE item_id=?", (item_id,))]
        if not vecs:
            return {"error": f"Item {item_id} has no embedded passages (not transcribed, or `just leads` not run since)."}
        target = leads._unit([sum(col) / len(vecs) for col in zip(*vecs)])
    elif text.strip():
        if embed is None:
            return {"error": "Searching by free text needs GEMINI_API_KEY (to embed the query); use note= or item_id=, or search()."}
        target = embed([text], "RETRIEVAL_QUERY")[0]
    else:
        return {"error": "Give text, note or item_id."}
    where, params = _filters(start_year, end_year, collection, doc_type, reviewed_only)
    allowed = {r[0] for r in conn.execute(f"SELECT i.id FROM items i WHERE {where}", params)} - {item_id}
    best: dict[int, tuple[float, str]] = {}
    for iid, passage, vec in _all_passages(conn):
        if iid in allowed:
            score = leads._dot(target, vec)
            if score > best.get(iid, (-1.0, ""))[0]:
                best[iid] = (score, passage)
    top = sorted(best.items(), key=lambda kv: -kv[1][0])[:limit]
    cards = {r["id"]: r for r in conn.execute(
        f"SELECT {CARD_COLUMNS} FROM items i WHERE i.id IN ({','.join('?' * len(top)) or 'NULL'})", [i for i, _ in top])}
    return {"results": [{**_card(cards[i]), "score": round(s, 3), "passage": p} for i, (s, p) in top]}


def see_also(conn, item_id: int | None = None, note: str = "", limit: int = 15, db_path: Path | None = None) -> dict:
    """What Jason's own notes put near a source (by id) or one of his analysis notes (by title): his vault
    notes embedded on this Mac, so it also reaches sources not yet transcribed. Sources and analysis
    notes mixed, best first, each with the passage of its note that matched."""
    if not db_path or not db_path.exists():
        return {"error": "No see-also index yet; Jason runs `just see-also` to build it."}
    if item_id is not None:
        key = str(item_id)
    elif note:
        keys = {k for k, _, _ in seealso._all(db_path) if k.lower() == f"note:{note}".lower()}
        if not keys:
            return {"error": f"No analysis note titled {note!r} in the see-also index; see analysis_notes()."}
        key = keys.pop()
    else:
        return {"error": "Give item_id or note."}
    near = seealso.neighbours(db_path, key, limit + 5)  # a few spare for notes of archived or deleted items
    if near is None:
        return {"error": f"No vault note for item {item_id} in the see-also index (not sent to the vault, or not since `just see-also`)."}
    ids = [int(k) for k, _, _ in near if k.isdigit()]
    cards = {r["id"]: r for r in conn.execute(f"SELECT {CARD_COLUMNS} FROM items i WHERE {NOT_ARCHIVED} AND i.id IN"
                                              f" ({','.join('?' * len(ids)) or 'NULL'})", ids)}
    out = [{**_card(cards[int(k)]), "score": round(s, 3), "passage": p} if k.isdigit()
           else {"note": k.removeprefix("note:"), "score": round(s, 3), "passage": p}
           for k, s, p in near if not k.isdigit() or int(k) in cards]
    return {"results": out[:limit]}


def read(conn, item_id: int, max_chars: int = 30000) -> dict:
    """One source whole: metadata, summary, Jason's notes, tags, and the transcription (with its
    <!-- page N --> markers), cut at max_chars."""
    r = conn.execute(f"SELECT {CARD_COLUMNS}, i.summary, i.archive, i.box, i.folder, i.gemini_fields"
                     f" FROM items i WHERE i.id=?", (item_id,)).fetchone()
    if not r:
        return {"error": f"No item {item_id}."}
    t = conn.execute("SELECT text, origin, page_models, reviewed FROM transcriptions WHERE item_id=? ORDER BY id DESC LIMIT 1",
                     (item_id,)).fetchone()
    notes = conn.execute("SELECT text FROM notes WHERE item_id=? ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
    tags: dict[str, dict[str, list]] = defaultdict(lambda: {"accepted": [], "suggested": []})
    for e in conn.execute("SELECT e.kind, e.name, ie.accepted FROM item_entities ie JOIN entities e ON e.id = ie.entity_id"
                          " WHERE ie.item_id=? ORDER BY lower(e.name)", (item_id,)):
        tags[e["kind"]]["accepted" if e["accepted"] else "suggested"].append(e["name"])
    text = t["text"] if t else ""
    return {**_card(r), "archive": r["archive"], "box": r["box"], "folder": r["folder"],
            "fields_filled_by_llm": json.loads(r["gemini_fields"]),
            "summary (LLM-written)": r["summary"], "notes": notes["text"] if notes else "",
            "tags": dict(tags),
            "transcription_by": (sorted(set(json.loads(t["page_models"]))) or [t["origin"]]) if t else [],
            "transcription": text[:max_chars],
            "truncated": len(text) > max_chars}


def _plain(text: str) -> str:
    """Text as verify() compares it: no markup, straight quotes, single spaces."""
    return " ".join(MARKUP.sub(" ", text).translate(STRAIGHT).split())


def _pages(text: str) -> list[tuple[int, str]]:
    """A transcription as (page number, plain text) pairs; text before any marker is page 1."""
    parts = versions.PAGE_MARKER.split(text)  # [before any marker, "1", page 1's text, "2", …]
    return [(page, body) for page, raw in [(1, parts[0]), *((int(n), b) for n, b in zip(parts[1::2], parts[2::2]))]
            if (body := _plain(raw))]


def verify(conn, item_id: int, quote: str) -> dict:
    """Is this quote in the source's transcription, word for word? Run it on every quote before
    using it. Forgives only line breaks, spacing and curly quotes; case and spelling must match. Gives
    the page and a link that opens at it. Verify each side of an ellipsis on its own. Summaries and
    notes are not the source and never verify."""
    t = conn.execute("SELECT text, reviewed, origin FROM transcriptions WHERE item_id=? ORDER BY id DESC LIMIT 1",
                     (item_id,)).fetchone()
    if not t or not t["text"].strip():
        return {"error": f"Item {item_id} has no transcription to check against."}
    if "…" in quote or "..." in quote:
        return {"verified": False, "note": "Verify each part of the quote on its own, without the ellipsis."}
    quote = _plain(quote)
    if not quote:
        return {"error": "Give the quote."}
    text, starts = "", []
    for page, body in _pages(t["text"]):
        starts.append((len(text), page))
        text += body + " "
    at = text.find(quote)
    if at < 0:
        m = difflib.SequenceMatcher(None, text, quote, autojunk=False).find_longest_match()
        start = max(0, m.a - m.b - 40)  # where the quote would begin, and a little before
        return {"verified": False, "closest": text[start:start + len(quote) + 80].strip()}
    page = [p for s, p in starts if s <= at][-1]
    return {"verified": True, "page": page, "occurrences": text.count(quote), "link": f"{LINK.format(item_id)}?page={page}",
            "transcription": "reviewed" if t["reviewed"] else "unreviewed OCR, not a transcription" if t["origin"] == "ocr"
            else "unreviewed LLM transcription"}


def keyword_in_context(conn, term: str, start_year: int | None = None, end_year: int | None = None,
                       limit: int = 40) -> dict:
    """How a word or phrase is used: transcribed documents per year that use it (and per 100
    transcribed that year), then up to `limit` uses in context, earliest first."""
    result = analysis.terms_over_time(conn, [term], start_year, end_year)
    if not result["series"]:
        return {"error": "Give a word or phrase."}
    s = result["series"][0]
    years = [y for y in s["years"] if y["count"]]
    uses = []
    for y in years:
        for doc in analysis.term_context(conn, term, y["year"]):
            for h in doc["hits"]:
                if len(uses) < limit:
                    uses.append({"id": doc["id"], "link": LINK.format(doc["id"]), "title": doc["title"],
                                 "date": doc["date"], "context": f"{h['before']} «{h['match']}» {h['after']}"})
    return {"term": s["term"], "documents": s["total"], "by_year": years, "uses": uses}


def entity(conn, name: str, kind: str = "", limit: int = 30) -> dict:
    """A person, organization, place or theme: the matching names, the sources that name them (or
    that they wrote or received), and who and what appears with them most often."""
    like = f"%{name.strip()}%"
    kinds = [kind] if kind else ["person", "organization", "place", "theme"]
    matches = conn.execute(
        f"SELECT e.id, e.kind, e.name, count(ie.item_id) AS items FROM entities e JOIN item_entities ie ON ie.entity_id = e.id"
        f" WHERE (e.name LIKE ? OR e.aliases LIKE ?) AND e.kind IN ({','.join('?' * len(kinds))})"
        f" GROUP BY e.id ORDER BY items DESC LIMIT 10", (like, like, *kinds)).fetchall()
    ids = [m["id"] for m in matches]
    marks = ",".join("?" * len(ids)) or "NULL"
    item_ids = {r[0] for r in conn.execute(f"SELECT item_id FROM item_entities WHERE entity_id IN ({marks})", ids)}
    item_ids |= {r[0] for r in conn.execute("SELECT id FROM items WHERE creator LIKE ? OR recipient LIKE ?", (like, like))}
    alongside = Counter()
    for r in conn.execute(f"SELECT e.kind, e.name FROM item_entities ie JOIN entities e ON e.id = ie.entity_id"
                          f" WHERE ie.item_id IN ({','.join('?' * len(item_ids)) or 'NULL'}) AND e.id NOT IN ({marks})",
                          [*item_ids, *ids]):
        alongside[(r["kind"], r["name"])] += 1
    rows = conn.execute(f"SELECT {CARD_COLUMNS} FROM items i WHERE i.id IN ({','.join('?' * len(item_ids)) or 'NULL'})"
                        f" AND {NOT_ARCHIVED} ORDER BY i.date NOT GLOB '[12][0-9][0-9][0-9]*', i.date",
                        list(item_ids)).fetchall()
    dated = [r["date"][:4] for r in rows if r["date"][:4].isdigit()]
    return {"names": [{"kind": m["kind"], "name": m["name"], "items": m["items"]} for m in matches],
            "sources": len(rows), "years": [min(dated), max(dated)] if dated else [],
            "alongside": [{"kind": k, "name": n, "sources": c} for (k, n), c in alongside.most_common(25)],
            "results": [_card(r) for r in rows[:limit]]}


def named(conn, query: str = "", kind: str = "", start_year: int | None = None, end_year: int | None = None,
          collection: str = "", doc_type: str = "", reviewed_only: bool = False, limit: int = 25) -> dict:
    """Who and what is named most across the sources a query matches (search()'s syntax; no query: every
    source the filters leave): people, organizations, places and themes tagged on them, most sources
    first, and who wrote or received them. Give kind ("person", "organization", "place" or "theme") for
    one kind alone: without it places and agencies crowd the top. `accepted` is how many of a name's tags Jason has accepted;
    the rest are an LLM's suggestions. Tags are a lead, not evidence: read and verify before saying what
    someone did."""
    if kind and kind not in KINDS:
        return {"error": f"kind is one of {', '.join(KINDS)}, not {kind!r}."}
    where, params = _filters(start_year, end_year, collection, doc_type, reviewed_only)
    match, note = _fts_query(conn, query) if query.strip() else ("", "")
    if match.strip():
        items, params = f"FROM search JOIN items i ON i.id = search.rowid WHERE search MATCH ? AND {where}", [match, *params]
    else:
        items = f"FROM items i WHERE {where}"
    names = conn.execute(
        f"SELECT e.kind, e.name, count(DISTINCT ie.item_id) AS sources, sum(ie.accepted) AS accepted"
        f" FROM item_entities ie JOIN entities e ON e.id = ie.entity_id WHERE ie.item_id IN (SELECT i.id {items})"
        # +e.kind: without the plus SQLite starts from every entity of the kind (8 s on the real archive, not 0.2 s).
        f" {'AND +e.kind = ?' if kind else ''} GROUP BY e.id ORDER BY sources DESC, lower(e.name) LIMIT ?",
        [*params, *([kind] if kind else []), limit]).fetchall()
    wrote, received, sources = Counter(), Counter(), 0
    for r in conn.execute(f"SELECT i.creator, i.recipient {items}", params):
        sources += 1
        wrote.update(library.split_names(r["creator"]))
        received.update(library.split_names(r["recipient"]))
    return {"sources": sources, **({"note": note} if note else {}),
            "names": [dict(r) for r in names],
            "wrote_or_received": [{"name": n, "wrote": wrote[n], "received": received[n]}
                                  for n, _ in (wrote + received).most_common(limit)]}


def together(conn, names: list[str], start_year: int | None = None, end_year: int | None = None, collection: str = "",
             doc_type: str = "", reviewed_only: bool = False, limit: int = 30) -> dict:
    """Sources that name every one of two or more people, places or organizations. A name counts as a
    tag (its name or an alias; an LLM's suggested tags too), as a creator or recipient, or as a phrase in
    the text, always as whole words (Guy is not Guyer); `found` says which, and `pages_with_all` lists the
    pages whose text holds all of them (empty: the same document, not the same page). Earliest first.
    A surname alone takes in everyone who has it: give the fullest name the archive uses."""
    names = [n.strip() for n in names if n.strip()]
    if len(names) < 2:
        return {"error": "Give two or more names."}
    word = {n: re.compile(rf"(?<!\w){re.escape(n)}(?!\w)", re.IGNORECASE) for n in names}
    ways, notes = {}, []
    for name in names:
        like = f"%{name}%"  # LIKE narrows; the whole-word test decides
        ids = lambda sql, *args: {r[0] for r in conn.execute(sql, args) if r[0] and (len(r) == 1 or word[name].search(r[1]))}
        try:
            text = ids("SELECT rowid FROM search WHERE search MATCH ?", 'transcription:"{}"'.format(name.replace('"', '""')))
        except sqlite3.OperationalError:  # nothing in the name FTS5 can read as a word
            text = set()
        ways[name] = {
            "tag": ids("SELECT ie.item_id, e.name || ' ' || e.aliases FROM item_entities ie JOIN entities e ON e.id = ie.entity_id"
                       " WHERE e.name LIKE ? OR e.aliases LIKE ?", like, like),
            "creator or recipient": ids("SELECT id, creator || ' ; ' || recipient FROM items"
                                        " WHERE creator LIKE ? OR recipient LIKE ?", like, like),
            "text": text}
        if not ways[name]["tag"]:
            notes.append(f"{name} is nobody's tag.")
    all_of = set.intersection(*(set().union(*w.values()) for w in ways.values()))
    where, params = _filters(start_year, end_year, collection, doc_type, reviewed_only)
    rows = conn.execute(f"SELECT {CARD_COLUMNS} FROM items i WHERE {where} AND i.id IN ({','.join('?' * len(all_of)) or 'NULL'})"
                        f" ORDER BY i.date NOT GLOB '[12][0-9][0-9][0-9]*', i.date, i.id", [*params, *all_of]).fetchall()
    results = []
    for r in rows[:limit]:
        t = conn.execute("SELECT text FROM transcriptions WHERE item_id=? ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
        pages = sorted({page for page, body in _pages(t["text"] if t else "")
                        if all(w.search(body) for w in word.values())})
        results.append({**_card(r), "found": {n: [way for way, found in ways[n].items() if r["id"] in found] for n in names},
                        "pages_with_all": pages})
    return {"sources": len(rows), **({"note": " ".join(notes)} if notes else {}), "results": results}


def analysis_notes(conn, query: str = "", title: str = "") -> dict:
    """Jason's own analysis notes (his Obsidian '03 Analysis' folder): with `title`, one note's text;
    otherwise the titles, optionally those whose title or text contains `query`."""
    if title:
        r = conn.execute("SELECT title, text FROM analysis_notes WHERE lower(title) = lower(?)", (title,)).fetchone()
        return {"title": r["title"], "text": r["text"]} if r else {"error": f"No note titled {title!r}."}
    rows = conn.execute("SELECT title, substr(text, 1, 200) AS start FROM analysis_notes"
                        " WHERE title LIKE ? OR text LIKE ? ORDER BY title", (f"%{query}%", f"%{query}%")).fetchall()
    return {"notes": [{"title": r["title"], "start": r["start"]} for r in rows]}


def tools(conn, embed=None, see_also_db: Path | None = None) -> list:
    """The tools bound to one connection, one call at a time: the server runs calls on worker threads,
    and calls sent together on a shared connection fail at random or come back empty."""
    import functools
    import inspect
    import threading

    lock = threading.Lock()

    def locked(f, *a, **kw):
        with lock:
            return f(*a, **kw)

    out = []
    for fn in (overview, search, similar, see_also, read, verify, keyword_in_context, entity, named, together, analysis_notes):
        bound = (functools.partial(fn, conn, embed=embed) if fn in (search, similar) else
                 functools.partial(fn, conn, db_path=see_also_db) if fn is see_also else functools.partial(fn, conn))
        tool = functools.update_wrapper(lambda *a, _f=bound, **kw: locked(_f, *a, **kw), fn)
        sig = inspect.signature(fn)  # what the agent sees: the tool's own arguments
        tool.__signature__ = sig.replace(parameters=[p for n, p in sig.parameters.items() if n not in ("conn", "embed", "db_path")])
        out.append(tool)
    return out


def serve(db_path: Path, embed=None) -> None:
    """Run the MCP server on stdio; `embed` (Gemini) lets similar() take free text."""
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    server = MCPServer("carrel", instructions=INSTRUCTIONS)
    for tool in tools(connect(db_path), embed, db_path.parent / "seealso.db"):
        server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))(tool)
    if workflow():
        @server.prompt(name="historical_query", description="Answer a research question from the archive with verified, cited quotes.")
        def historical_query(question: str) -> str:
            return f"{workflow()}\n\nThe question: {question}"
    server.run("stdio")
