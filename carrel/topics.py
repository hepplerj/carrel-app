"""Nested topic models after Jo Guldi ("Synthesis and Large-Scale Textual Corpora", CRDH 1).

Ordinary LDA fit to the same passages at several scales (trunk, bough, branch), each finer topic
nested under the coarser topic whose word distribution is closest (Jensen-Shannon). Runs are
stored dated with their settings and seeds, never overwritten. Needs the optional `analysis`
install (scikit-learn, SciPy): `uv sync --extra analysis`.
"""

import json
import re
from collections import defaultdict

from carrel import library

SCALES = (4, 12, 40)
CHUNK_WORDS = 500
TOP_WORDS = 12
TOP_DOCS = 8
# Letter furniture and archival boilerplate that would otherwise make a "correspondence" topic.
BOILERPLATE = set("""
dear sincerely yours truly cordially regards enclosed enclosure enclosures letter letters
memo memorandum telegram copy copies cc bcc attachment attached page re subject date dated
mr mrs ms dr hon honorable senator senators congressman representative sir madam thank thanks
received receipt reply respond response write wrote writing writes advise advised please
january february march april may june july august september october november december
also would could one two may might shall will just like said says also much many very
box folder file files
""".split())
MARKUP = re.compile(r"<!-- page \d+ -->|\[[^\[\]]*(?:\[[^\]]*\][^\[\]]*)*\]|~~|</?u>|[#*_>|]")
LINE_BREAK = re.compile(r"(?<=[A-Za-z])-[ \t]*\n[ \t]*(?=[a-z])")  # "conven- \ntion": a word the page broke at a line end


def clean(text: str) -> str:
    """A transcription as topics read it: words broken at line ends rejoined, Carrel's markup blanked out."""
    return MARKUP.sub(" ", LINE_BREAK.sub("", text))


def passages(conn) -> list[dict]:
    """Each transcribed item's latest text, cleaned and cut into ~CHUNK_WORDS-word passages. People's names stay
    in: who a topic gathers around is worth seeing (bylines and letterhead names may show as noise)."""
    from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS
    stop = ENGLISH_STOP_WORDS | BOILERPLATE
    out = []
    rows = conn.execute(
        "SELECT i.id, i.date, i.collection, t.id, t.text FROM items i JOIN transcriptions t ON t.id ="
        f" (SELECT max(id) FROM transcriptions WHERE item_id = i.id) WHERE i.transcribed = 1 AND NOT {library.ARCHIVED}").fetchall()
    for item_id, date, collection, version, text in rows:
        # Each kept word with where it sits in the cleaned text, so a passage can be shown as written (`passage_text`).
        kept = [(m.group().lower(), m.start(), m.end()) for m in re.finditer(r"[A-Za-z]+(?:'[a-z]+)?", clean(text))]
        kept = [k for k in kept if len(k[0]) > 2 and k[0] not in stop and "'" not in k[0]]
        year = int(date[:4]) if re.match(r"[12]\d{3}", date or "") else None
        for start in range(0, len(kept), CHUNK_WORDS):
            chunk = kept[start:start + CHUNK_WORDS]
            if len(chunk) >= 50 or start == 0 and len(chunk) >= 20:  # drop scraps
                out.append({"item": item_id, "year": year, "text": " ".join(w for w, _, _ in chunk),
                            "version": version, "span": [chunk[0][1], chunk[-1][2]], "collection": collection or ""})
    return out


def passage_text(conn, passage: dict) -> str:
    """A stored passage as it reads in the transcription version it was cut from (markup left out)."""
    row = conn.execute("SELECT text FROM transcriptions WHERE id=?", (passage["version"],)).fetchone()
    a, b = passage["span"]
    return " ".join(clean(row[0])[a:b].split()) if row else ""


def fit(chunks: list[dict], scales=SCALES, seed: int = 1, min_df: int = 5) -> dict:
    """LDA at each scale; finer topics nested under the closest coarser one."""
    import numpy as np
    from scipy.spatial.distance import jensenshannon
    from sklearn.decomposition import LatentDirichletAllocation
    from sklearn.feature_extraction.text import CountVectorizer

    vectorizer = CountVectorizer(min_df=min_df, max_df=0.5)
    counts = vectorizer.fit_transform([c["text"] for c in chunks])
    vocab = vectorizer.get_feature_names_out()
    items = np.array([c["item"] for c in chunks])
    years = [c["year"] for c in chunks]
    levels, dists = [], []
    for level, k in enumerate(scales):
        lda = LatentDirichletAllocation(n_components=k, random_state=seed, learning_method="online",
                                        batch_size=256, max_iter=15, n_jobs=1)
        weights = lda.fit_transform(counts)  # chunk x topic
        dist = lda.components_ / lda.components_.sum(axis=1, keepdims=True)  # topic x word
        parents = [None] * k if level == 0 else [
            int(np.argmin([jensenshannon(d, p) for p in dists[-1]])) for d in dist]
        near = [None] * k if level == 0 else [
            sorted(({"id": f"{level - 1}.{j}", "sim": round(1 - float(jensenshannon(d, p)), 3)} for j, p in enumerate(dists[-1])),
                   key=lambda n: -n["sim"]) for d in dist]
        topics = []
        for t in range(k):
            by_item = defaultdict(list)
            for i, w in zip(items, weights[:, t]):
                by_item[int(i)].append(w)
            # Most about this topic first; among equals (short notes score 1.0), the longer ones.
            top_items = sorted(by_item, key=lambda i: (-round(float(np.mean(by_item[i])), 2), -len(by_item[i])))[:TOP_DOCS]
            by_year: dict[int, list[float]] = defaultdict(list)
            for y, w in zip(years, weights[:, t]):
                if y:
                    by_year[y].append(float(w))
            topics.append({
                "id": f"{level}.{t}", "parent": None if parents[t] is None else f"{level - 1}.{parents[t]}",
                "share": float(weights[:, t].mean()),
                "words": [str(vocab[j]) for j in np.argsort(-dist[t])[:TOP_WORDS]],
                "by_year": {y: round(sum(ws) / len(ws), 4) for y, ws in sorted(by_year.items())},
                "top_items": [{"id": i, "weight": round(float(np.mean(by_item[i])), 3), "passages": len(by_item[i])}
                              for i in top_items],
                "word_weights": [round(float(dist[t][j]), 4) for j in np.argsort(-dist[t])[:TOP_WORDS]],
                "near": near[t],
                "passages": top_passages(chunks, weights[:, t]),
                "collections": spread(chunks, weights[:, t]),
            })
        levels.append(sorted(topics, key=lambda t: -t["share"]))
        dists.append(dist)
    per_year: dict[int, int] = defaultdict(int)
    for y in years:
        if y:
            per_year[y] += 1
    return {"levels": levels, "passages": len(chunks), "documents": len(set(items.tolist())),
            "vocabulary": len(vocab), "passages_per_year": dict(sorted(per_year.items()))}


TOP_PASSAGES = 40
PER_ITEM = 2


def top_passages(chunks, weights) -> list[dict]:
    """The passages most about a topic, at most PER_ITEM from one document, so one long report can't fill the list."""
    out, per_item = [], defaultdict(int)
    for i in sorted(range(len(chunks)), key=lambda i: -weights[i]):
        c = chunks[i]
        if "span" in c and per_item[c["item"]] < PER_ITEM:
            per_item[c["item"]] += 1
            out.append({"item": c["item"], "version": c["version"], "span": c["span"], "weight": round(float(weights[i]), 3)})
            if len(out) == TOP_PASSAGES:
                break
    return out


def spread(chunks, weights, top: int = 5) -> list[dict]:
    """Where a topic's weight comes from, by collection: the top few and the rest as "other"."""
    by = defaultdict(float)
    for c, w in zip(chunks, weights):
        by[c.get("collection") or "(no collection)"] += float(w)
    total = sum(by.values()) or 1
    ranked = sorted(by.items(), key=lambda kv: -kv[1])
    out = [{"name": n, "share": round(v / total, 3)} for n, v in ranked[:top]]
    rest = sum(v for _, v in ranked[top:])
    return out + ([{"name": "other", "share": round(rest / total, 3)}] if rest else [])


def run(conn, scales=SCALES, seed: int = 1) -> int:
    """Fit on the current corpus and store the run; returns its id."""
    chunks = passages(conn)
    if len(chunks) < max(scales) * 3:
        raise ValueError(f"only {len(chunks)} passages; too few for {max(scales)} topics")
    result = fit(chunks, scales, seed)
    settings = {"scales": list(scales), "seed": seed, "chunk_words": CHUNK_WORDS, "model": "sklearn LDA (online)",
                "nesting": "Jensen-Shannon to the closest coarser topic", "people": "kept"}
    run_id = conn.execute("INSERT INTO topic_runs (settings, result) VALUES (?, ?)",
                          (json.dumps(settings), json.dumps(result))).lastrowid
    conn.commit()
    return run_id


def latest(conn):
    row = conn.execute("SELECT * FROM topic_runs ORDER BY id DESC LIMIT 1").fetchone()
    return row and {"id": row["id"], "created_at": row["created_at"],
                    "settings": json.loads(row["settings"]), **json.loads(row["result"])}


BIN_YEARS = 5
THIN = 100  # passages: a bin with fewer is hatched, never read as a finding
FLAT = 1.6  # a topic whose best bin is under this multiple of its overall share has no moment of its own


def time_bins(run: dict, bin_years: int = BIN_YEARS) -> list[dict]:
    """Bins of `bin_years` years over the run's dated passages, each with its passage count and whether it's thin."""
    per_year = {int(y): n for y, n in run["passages_per_year"].items()}
    if not per_year:
        return []
    first = min(per_year) // bin_years * bin_years
    return [{"start": s, "end": s + bin_years - 1, "label": f"{s}–{str(s + bin_years - 1)[-2:]}",
             "passages": (n := sum(per_year.get(y, 0) for y in range(s, s + bin_years))), "thin": n < THIN}
            for s in range(first, max(per_year) + 1, bin_years)]


def bin_shares(run: dict, t: dict, bins: list[dict]) -> list[float | None]:
    """A topic's share of each bin's passages: the passage-weighted mean of its yearly weights (None: no passages)."""
    per_year = {int(y): n for y, n in run["passages_per_year"].items()}
    weights = {int(y): w for y, w in t["by_year"].items()}
    out = []
    for b in bins:
        ys = [y for y in range(b["start"], b["end"] + 1) if per_year.get(y)]
        n = sum(per_year[y] for y in ys)
        out.append(sum(weights.get(y, 0) * per_year[y] for y in ys) / n if n else None)
    return out


def over_time(run: dict, level: int = 1, bin_years: int = BIN_YEARS) -> dict:
    """Each topic at `level` as its share of each bin's passages, grouped under the coarsest topic it
    resembles and sorted by its peak bin; with the passages per bin, so thin bins can be marked.
    A bin's share is the passage-weighted mean of the topic's yearly weights (each year's weight is
    already a mean over that year's passages)."""
    bins = time_bins(run, bin_years)
    if not bins:
        return {"bins": [], "groups": []}
    by_id = {t["id"]: t for lvl in run["levels"] for t in lvl}

    def trunk(t):
        while t["parent"]:
            t = by_id[t["parent"]]
        return t

    groups = {t["id"]: {"trunk": t, "rows": []} for t in run["levels"][0]}
    for t in run["levels"][level]:
        cells = bin_shares(run, t, bins)
        solid = [(c, b) for c, b in zip(cells, bins) if c is not None and not b["thin"]]
        peak_share, peak_bin = max(solid, key=lambda cb: cb[0], default=(0, None))
        groups[trunk(t)["id"]]["rows"].append({
            "topic": t, "cells": cells, "peak": peak_bin and peak_bin["label"],
            "peak_start": peak_bin["start"] if peak_bin else 0, "peak_share": peak_share,
            "flat": peak_share < FLAT * t["share"]})
    for g in groups.values():
        g["rows"].sort(key=lambda r: (r["flat"], r["peak_start"]))
    solid = [c for g in groups.values() for r in g["rows"] for c, b in zip(r["cells"], bins) if c is not None and not b["thin"]]
    return {"bins": bins, "groups": [g for g in groups.values() if g["rows"]],
            "top": max(solid, default=0), "peak_passages": max(b["passages"] for b in bins)}


def names(conn, run_id: int) -> dict[str, str]:
    return dict(conn.execute("SELECT topic_id, name FROM topic_names WHERE run_id=?", (run_id,)).fetchall())


def one(conn, run: dict, topic_id: str, shown: int = 8) -> dict | None:
    """Everything the One topic view shows: the topic, its place in the nesting, its passages as written
    (at most two per document and two per creator), its share by bin, and where its weight comes from."""
    from markupsafe import Markup, escape
    by_id = {t["id"]: t for lvl in run["levels"] for t in lvl}
    t = by_id.get(topic_id)
    if t is None:
        return None
    chain = [t]
    while chain[0]["parent"]:
        chain.insert(0, by_id[chain[0]["parent"]])
    level = int(topic_id.split(".")[0])
    stored = t.get("passages") or []
    items = {r["id"]: r for r in conn.execute(
        f"SELECT id, title, publisher, date, page, creator, collection FROM items WHERE id IN ({','.join('?' * len(stored)) or 'NULL'})",
        [p["item"] for p in stored])}
    words = set(t["words"])
    shown_passages, per_creator = [], defaultdict(int)
    for p in stored:
        item = items.get(p["item"])
        creator = (item["creator"] or "").strip() if item else ""
        if not item or creator and per_creator[creator] >= PER_ITEM:
            continue
        per_creator[creator] += 1
        text = passage_text(conn, p)
        lit = Markup(" ").join(Markup(f"<mark>{escape(w)}</mark>") if re.sub(r"[^a-z]", "", w.lower()) in words else escape(w)
                               for w in text.split())
        shown_passages.append({**p, "title": library.display_title(item), "date": item["date"], "collection": item["collection"],
                               "creator": creator, "text": lit})
        if len(shown_passages) == shown:
            break
    bins = time_bins(run)
    cells = bin_shares(run, t, bins)
    solid = [(c, b) for c, b in zip(cells, bins) if c is not None and not b["thin"]]
    peak = max(solid, key=lambda cb: cb[0], default=(0, None))[1]
    return {"topic": t, "chain": chain, "level": level, "scale": len(run["levels"][level]),
            "children": [c for c in (run["levels"][level + 1] if level + 1 < len(run["levels"]) else []) if c["parent"] == topic_id],
            "passages": shown_passages, "has_passages": bool(stored), "bins": bins, "cells": cells, "peak": peak and peak["label"],
            "top_cell": max((c for c, _ in solid), default=0)}
