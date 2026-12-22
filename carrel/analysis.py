"""Analysis over the catalog: the correspondence and co-mention networks, terms over time.

Plain queries over items and the full-text index; the page draws them and the exports (CSV,
GEXF) carry the same data to Gephi, R or Python.
"""

import json
import re
import unicodedata
from collections import defaultdict
from itertools import combinations, product
from xml.sax.saxutils import quoteattr

from carrel import library

LETTER_TYPES = ("letter", "memorandum", "telegram")
YEAR = "substr(i.date, 1, 4)"
HAS_YEAR = f"{YEAR} GLOB '[12][0-9][0-9][0-9]'"


def place_map(conn, start=None, end=None) -> dict:
    """Geocoded places (places.py) and the items naming them, in a year range. Names that are the
    same place ("Bismarck", "Bismarck, N.D.") are one place; states are kept apart, for shading."""
    years, params = _year_clause(start, end)
    places, states, items = {}, {}, {}
    for r in conn.execute(
            "SELECT e.name, e.lat, e.lon, e.geonameid, e.geo_name, e.geo_how, i.id, i.title, i.publisher,"
            " i.date, i.page, ie.accepted OR ie.origin != 'gemini' AS confirmed"
            " FROM entities e JOIN item_entities ie ON ie.entity_id = e.id JOIN items i ON i.id = ie.item_id"
            f" WHERE e.kind = 'place' AND e.lat IS NOT NULL{years}", params):
        group = states if r["geo_how"] == "state" else places
        p = group.setdefault(r["geonameid"], {"name": r["geo_name"], "lat": r["lat"], "lon": r["lon"],
                                              "names": set(), "items": set(), "confirmed": set()})
        p["names"].add(r["name"])
        p["items"].add(r["id"])
        if r["confirmed"]:
            p["confirmed"].add(r["id"])
        items[r["id"]] = {"title": library.display_title(r), "date": r["date"]}
    out = lambda group: sorted(({**p, "names": sorted(p["names"]), "items": sorted(p["items"]),
                                 "confirmed": len(p["confirmed"])} for p in group.values()),
                               key=lambda p: -len(p["items"]))
    return {"places": out(places), "states": out(states), "items": items}


def _year_clause(start, end) -> tuple[str, list]:
    """The year range, and never archived items (a page whose articles were cut out, or an item
    appended to another): their text and names are counted where they now live."""
    clauses, params = [f"NOT {library.ARCHIVED}"], []
    if start:
        clauses.append(f"{HAS_YEAR} AND {YEAR} >= ?")
        params.append(str(start))
    if end:
        clauses.append(f"{HAS_YEAR} AND {YEAR} <= ?")
        params.append(str(end))
    return "".join(f" AND {c}" for c in clauses), params


def network(conn, start=None, end=None, min_letters=1) -> dict:
    """People as nodes, sender→recipient letters as weighted edges, within a year range.
    An edge is 'confirmed' as far as its letters' sender and recipient weren't left to Gemini."""
    years, params = _year_clause(start, end)
    marks = ", ".join("?" for _ in LETTER_TYPES)
    rows = conn.execute(
        f"SELECT i.id, i.title, i.publisher, i.date, i.page, i.creator, i.recipient, i.gemini_fields"
        f" FROM items i WHERE i.doc_type IN ({marks}) AND i.creator != '' AND i.recipient != ''"
        f" AND i.creator != i.recipient{years} ORDER BY i.date, i.id",
        [*LETTER_TYPES, *params]).fetchall()
    edges: dict[tuple[str, str], dict] = {}
    for r in rows:  # a memo to three people is three links
        guessed = {"creator", "recipient"} & set(json.loads(r["gemini_fields"]))
        for source in library.split_names(r["creator"]):
            for target in library.split_names(r["recipient"]):
                if source == target:
                    continue
                e = edges.setdefault((source, target),
                                     {"source": source, "target": target, "letters": [], "confirmed": 0})
                e["letters"].append({"id": r["id"], "title": r["title"], "date": r["date"]})
                e["confirmed"] += not guessed
    kept = [e for e in edges.values() if len(e["letters"]) >= min_letters]
    for e in kept:
        e["weight"] = len(e["letters"])
    nodes: dict[str, dict] = {}
    for e in kept:
        nodes.setdefault(e["source"], {"id": e["source"], "sent": 0, "received": 0})["sent"] += e["weight"]
        nodes.setdefault(e["target"], {"id": e["target"], "sent": 0, "received": 0})["received"] += e["weight"]
    return {"nodes": sorted(nodes.values(), key=lambda n: -(n["sent"] + n["received"])),
            "links": sorted(kept, key=lambda e: -e["weight"]), "letters": sum(e["weight"] for e in kept)}


def _entity_names(conn, items, kind) -> dict[int, dict[str, bool]]:
    """Item -> entity name of this kind -> confirmed (accepted, or not left to an LLM) there."""
    names: dict[int, dict[str, bool]] = defaultdict(dict)
    for r in conn.execute(
            "SELECT ie.item_id, e.name, ie.accepted OR ie.origin != 'gemini' AS confirmed"
            " FROM item_entities ie JOIN entities e ON e.id = ie.entity_id WHERE e.kind = ?", (kind,)):
        if r["item_id"] in items:
            names[r["item_id"]][r["name"]] = names[r["item_id"]].get(r["name"], False) or bool(r["confirmed"])
    return names


def comentions(conn, start=None, end=None, min_shared=2, focus: str = "", max_links: int = 1500,
               orgs: bool = False) -> dict:
    """People as nodes, joined when they appear in the same document (any type), weighted by how
    many they share. A person is 'in' a document when linked to it as a person entity (confirmed
    or suggested) or named as its author or recipient (matched to entities by name or alias).
    A link is 'confirmed' in a document when both people were confirmed there, not left to an LLM.
    With `orgs`, links only join a person to an organization linked to the same document.

    With `focus`, keeps that person, everyone sharing at least `min_shared` documents with them,
    and the links among those. ponytail: without focus, only the `max_links` heaviest links are
    kept so the page stays drawable; the exports carry the same cut.
    """
    years, params = _year_clause(start, end)
    alias = {}
    for r in conn.execute("SELECT name, aliases FROM entities WHERE kind IN ('person', ?)",
                          ("organization" if orgs else "person",)):
        for name in [r["name"], *json.loads(r["aliases"])]:
            alias.setdefault(name.strip().lower(), r["name"])
    items = {r["id"]: r for r in conn.execute(
        f"SELECT i.id, i.title, i.publisher, i.date, i.page, i.creator, i.recipient, i.gemini_fields"
        f" FROM items i WHERE 1{years}", params)}
    people = _entity_names(conn, items, "person")  # item -> name -> confirmed
    for item_id, r in items.items():
        guessed = set(json.loads(r["gemini_fields"]))
        for field in ("creator", "recipient"):
            for name in library.split_names(r[field]):
                name = alias.get(name.lower(), name)
                people[item_id][name] = people[item_id].get(name, False) or field not in guessed
    groups = _entity_names(conn, items, "organization") if orgs else {}
    edges: dict[tuple[str, str], dict] = {}
    mentions: dict[str, int] = defaultdict(int)
    for item_id in people.keys() | groups.keys():
        r, names, others = items[item_id], people.get(item_id, {}), groups.get(item_id, {})
        doc = {"id": item_id, "title": r["title"] or ", ".join(x for x in (r["publisher"], r["date"]) if x),
               "date": r["date"]}
        for name in names.keys() | others.keys():
            mentions[name] += 1
        pairs = product(sorted(names), sorted(others)) if orgs else combinations(sorted(names), 2)
        confirmed = {**names, **others}
        for a, b in pairs:
            if a == b:  # an organization that is also the author: no line to itself
                continue
            e = edges.setdefault((a, b), {"source": a, "target": b, "docs": [], "confirmed": 0})
            e["docs"].append(doc)
            e["confirmed"] += confirmed[a] and confirmed[b]
    kept = [e for e in edges.values() if len(e["docs"]) >= min_shared]
    focus = alias.get(focus.strip().lower(), focus.strip())
    if focus:
        near = {focus} | {e["source"] if e["target"] == focus else e["target"]
                          for e in kept if focus in (e["source"], e["target"])}
        kept = [e for e in kept if e["source"] in near and e["target"] in near]
    else:
        kept = sorted(kept, key=lambda e: -len(e["docs"]))[:max_links]
    for e in kept:
        e["weight"] = len(e["docs"])
    names = {n for e in kept for n in (e["source"], e["target"])}
    if focus and focus in mentions:
        names.add(focus)
    org_names = {n for g in groups.values() for n in g}
    nodes = [{"id": n, "documents": mentions[n], "focus": n == focus,
              "kind": "organization" if n in org_names else "person"} for n in names]
    return {"nodes": sorted(nodes, key=lambda n: -n["documents"]), "links": sorted(kept, key=lambda e: -e["weight"]),
            "documents": len({d["id"] for e in kept for d in e["docs"]}), "focus": focus if focus in mentions else "",
            "capped": not focus and len(kept) == max_links}


def cell(v) -> str:
    v = str(v)
    return '"' + v.replace('"', '""') + '"' if any(c in v for c in ',"\n') else v


def comentions_csv(net: dict) -> str:
    lines = ["source,target,weight,confirmed,item_ids"]
    for e in net["links"]:
        lines.append(",".join(cell(v) for v in (e["source"], e["target"], e["weight"], e["confirmed"],
                                                " ".join(str(d["id"]) for d in e["docs"]))))
    return "\n".join(lines) + "\n"


def comentions_gexf(net: dict) -> str:
    ids = {n["id"]: f"n{i}" for i, n in enumerate(net["nodes"])}
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<gexf xmlns="http://gexf.net/1.3" version="1.3">',
           '<meta><creator>Carrel</creator><description>People mentioned together</description></meta>',
           '<graph defaultedgetype="undirected">',
           '<attributes class="node"><attribute id="documents" title="documents" type="integer"/></attributes>',
           '<attributes class="edge"><attribute id="confirmed" title="confirmed" type="integer"/></attributes>',
           "<nodes>"]
    for n in net["nodes"]:
        out.append(f'<node id="{ids[n["id"]]}" label={quoteattr(n["id"])}><attvalues>'
                   f'<attvalue for="documents" value="{n["documents"]}"/></attvalues></node>')
    out.append("</nodes><edges>")
    for i, e in enumerate(net["links"]):
        out.append(f'<edge id="e{i}" source="{ids[e["source"]]}" target="{ids[e["target"]]}" weight="{e["weight"]}">'
                   f'<attvalues><attvalue for="confirmed" value="{e["confirmed"]}"/></attvalues></edge>')
    out += ["</edges>", "</graph>", "</gexf>"]
    return "\n".join(out) + "\n"


def network_csv(net: dict) -> str:
    lines = ["source,target,weight,confirmed,first_date,last_date,item_ids"]
    for e in net["links"]:
        dates = [l["date"] for l in e["letters"] if l["date"]]
        lines.append(",".join(cell(v) for v in (
            e["source"], e["target"], e["weight"], e["confirmed"], min(dates, default=""),
            max(dates, default=""), " ".join(str(l["id"]) for l in e["letters"]))))
    return "\n".join(lines) + "\n"


def network_gexf(net: dict) -> str:
    ids = {n["id"]: f"n{i}" for i, n in enumerate(net["nodes"])}
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<gexf xmlns="http://gexf.net/1.3" version="1.3">',
           '<meta><creator>Carrel</creator><description>Correspondence network</description></meta>',
           '<graph defaultedgetype="directed">',
           '<attributes class="node"><attribute id="sent" title="sent" type="integer"/>'
           '<attribute id="received" title="received" type="integer"/></attributes>',
           '<attributes class="edge"><attribute id="confirmed" title="confirmed" type="integer"/></attributes>',
           "<nodes>"]
    for n in net["nodes"]:
        out.append(f'<node id="{ids[n["id"]]}" label={quoteattr(n["id"])}><attvalues>'
                   f'<attvalue for="sent" value="{n["sent"]}"/><attvalue for="received" value="{n["received"]}"/>'
                   "</attvalues></node>")
    out.append("</nodes><edges>")
    for i, e in enumerate(net["links"]):
        out.append(f'<edge id="e{i}" source="{ids[e["source"]]}" target="{ids[e["target"]]}" weight="{e["weight"]}">'
                   f'<attvalues><attvalue for="confirmed" value="{e["confirmed"]}"/></attvalues></edge>')
    out += ["</edges>", "</graph>", "</gexf>"]
    return "\n".join(out) + "\n"


def _fold(text: str) -> str:
    """Accents dropped, one character for one ("Cañon" -> "Canon"), as the search index reads them."""
    return "".join(unicodedata.normalize("NFD", c)[0] for c in text)


def _phrase(term: str) -> str:
    """An FTS5 query for the exact phrase in transcriptions; '' if it has no words."""
    words = re.findall(r"\w+", term)
    return f'transcription : "{" ".join(words)}"' if words else ""


def terms_over_time(conn, terms: list[str], start=None, end=None) -> dict:
    """For each term: matching transcribed documents per year, and per 100 transcribed documents
    from that year (what survives and is transcribed varies a lot by year)."""
    years, params = _year_clause(start, end)
    base = dict(conn.execute(
        f"SELECT {YEAR}, count(*) FROM items i WHERE i.transcribed = 1 AND {HAS_YEAR}{years} GROUP BY 1", params))
    series = []
    for term in terms:
        query = _phrase(term)
        if not query:
            continue
        rows = conn.execute(
            f"SELECT i.id, i.title, i.publisher, i.date, i.page, {YEAR} AS year FROM search s"
            f" JOIN items i ON i.id = s.rowid WHERE search MATCH ?{years} ORDER BY i.date, i.id", (query, *params)).fetchall()
        counts: dict[str, int] = defaultdict(int)
        for r in rows:
            if r["year"] in base:
                counts[r["year"]] += 1
        series.append({
            "term": term.strip(), "total": len(rows),
            "years": [{"year": y, "count": counts[y], "per100": round(100 * counts[y] / base[y], 2)}
                      for y in sorted(base)],
            "documents": [dict(r) for r in rows],
        })
    return {"base": [{"year": y, "documents": n} for y, n in sorted(base.items())], "series": series}


def term_context(conn, term: str, year, width: int = 70, per_doc: int | None = 6) -> list[dict]:
    """Keyword in context: each transcribed document from `year` with the phrase, and up to `per_doc` (None: all)
    of its uses, as (before, match, after) with about `width` characters either side."""
    query, words = _phrase(term), re.findall(r"[^\W_]+", _fold(term))
    if not query:
        return []
    # Matched as the search index does: accents folded, "_" between words like a space.
    phrase = re.compile(r"(?<![^\W_])" + r"[\W_]+".join(map(re.escape, words)) + r"(?![^\W_])", re.IGNORECASE)
    docs = []
    for r in conn.execute(
            f"SELECT i.id, i.title, i.publisher, i.date, i.page, s.transcription FROM search s"
            f" JOIN items i ON i.id = s.rowid WHERE search MATCH ? AND {YEAR} = ? AND NOT {library.ARCHIVED} ORDER BY i.date, i.id",
            (query, str(year))):
        text, hits = re.sub(r"<!--.*?-->|</?[a-z]+[^>]*>", " ", r["transcription"]), []  # page markers, <u> etc.
        found = list(phrase.finditer(_fold(text)))  # same length as text, so the positions hold
        for m in found[:per_doc]:
            before = " ".join(text[max(0, m.start() - width):m.start()].split())
            after = " ".join(text[m.end():m.end() + width].split())
            before = before.split(" ", 1)[-1] if m.start() > width else before  # no half words at the edges
            after = after.rsplit(" ", 1)[0] if m.end() + width < len(text) else after
            hits.append({"before": before, "match": " ".join(text[m.start():m.end()].split()), "after": after})
        docs.append({"id": r["id"], "title": library.display_title(r), "date": r["date"],
                     "hits": hits, "uses": len(found)})
    return docs


def terms_csv(result: dict) -> str:
    lines = ["term,year,documents,per_100_transcribed,transcribed_that_year"]
    base = {b["year"]: b["documents"] for b in result["base"]}
    for s in result["series"]:
        term = '"' + s["term"].replace('"', '""') + '"'
        lines += [f'{term},{y["year"]},{y["count"]},{y["per100"]},{base[y["year"]]}' for y in s["years"]]
    return "\n".join(lines) + "\n"


def year_bounds(conn) -> tuple[int, int]:
    lo, hi = conn.execute(f"SELECT min({YEAR}), max({YEAR}) FROM items i WHERE {HAS_YEAR}").fetchone()
    return int(lo or 1900), int(hi or 2000)




