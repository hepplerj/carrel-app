"""Meaning vectors (Gemini embeddings, `carrel leads`) for Jason's Obsidian analysis notes and each
transcription passage, for the MCP's `similar` and `search(by_meaning=True)`. Notes are read from
`notes_dir` and never written. A note's vector blends its own text with the passages of items given
that theme, so near-empty collector notes still match. The item page's Leads suggestions are retired
(issue #44; `see_also` over the vault's notes took their place); the `highlights` table keeps the
paragraphs older Leads anchors and highlights marked.
"""

import hashlib
import math
import os
import re
import time
from array import array
from pathlib import Path

MODEL = "gemini-embedding-001"
DIMENSIONS = 768
PRICE_PER_MILLION_TOKENS = 0.15  # input only; October 2026
PASSAGE_WORDS = 200
BATCH = 100
# Gemini counts each text as a request: 3,000 a minute on the paid tier. Stay under it.
TEXTS_PER_MINUTE = 2500
NOTE_CHARS = 8000  # notes are embedded from their title and the start of their text

FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
CODE = re.compile(r"```.*?```", re.DOTALL)
LINK = re.compile(r"!?\[\[([^\]|#^]+)(?:[#^][^\]|]*)?(?:\|([^\]]+))?\]\]")
MARKUP = re.compile(r"<!-- page \d+ -->|\[[^\[\]]*(?:\[[^\]]*\][^\[\]]*)*\]|~~|</?u>|[#*_>|=]")


def note_text(raw: str) -> str:
    """A note's prose: no frontmatter or code (Dataview) blocks; links become their titles."""
    text = CODE.sub(" ", FRONTMATTER.sub("", raw))
    text = LINK.sub(lambda m: m.group(2) or m.group(1), text)
    return " ".join(text.split())


def read_notes(notes_dir: Path) -> dict[str, tuple[str, str]]:
    """title -> (path, text) for every note under notes_dir, skipping empty 'Untitled' notes."""
    notes = {}
    for path in sorted(Path(notes_dir).rglob("*.md")):
        title = path.stem
        text = note_text(path.read_text(encoding="utf-8", errors="replace"))
        if title.startswith("Untitled") and not text:
            continue
        notes[title] = (str(path), text)
    return notes


def sync_notes(conn, notes_dir: Path) -> tuple[int, int, int]:
    """Bring analysis_notes in line with the folder: (added, changed, removed)."""
    found = read_notes(notes_dir)
    known = {r["title"]: r["hash"] for r in conn.execute("SELECT title, hash FROM analysis_notes")}
    added = changed = 0
    for title, (path, text) in found.items():
        digest = hashlib.sha256(f"{title}\n{text}".encode()).hexdigest()
        if title not in known:
            added += 1
        elif known[title] != digest:
            changed += 1
        else:
            continue
        conn.execute("INSERT INTO analysis_notes (title, path, text, hash) VALUES (?, ?, ?, ?)"
                     " ON CONFLICT(title) DO UPDATE SET path=excluded.path, text=excluded.text, hash=excluded.hash",
                     (title, path, text, digest))
    gone = [t for t in known if t not in found]
    conn.executemany("DELETE FROM analysis_notes WHERE title=?", [(t,) for t in gone])
    conn.commit()
    return added, changed, len(gone)


def passages(text: str) -> list[str]:
    """A transcription as ~PASSAGE_WORDS-word passages of plain words (markup and placeholders out)."""
    words = MARKUP.sub(" ", text).split()
    return [" ".join(words[i:i + PASSAGE_WORDS]) for i in range(0, len(words), PASSAGE_WORDS)
            if len(words[i:i + PASSAGE_WORDS]) >= 15 or i == 0 and len(words) >= 5]


def _unit(values) -> array:
    norm = math.sqrt(sum(v * v for v in values)) or 1.0
    return array("f", (v / norm for v in values))


def _vec(blob: bytes) -> array:
    v = array("f")
    v.frombytes(blob)
    return v


def _dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b))


def gemini_embedder(api_key: str | None = None):
    """texts, task -> unit vectors, via Gemini; task is RETRIEVAL_DOCUMENT or RETRIEVAL_QUERY."""
    from google import genai
    from google.genai import types

    from carrel import gemini
    # Same retries as transcription: rate limits (429) and server errors back off and try again.
    client = genai.Client(api_key=api_key or os.environ["GEMINI_API_KEY"],
                          http_options=types.HttpOptions(timeout=gemini.HTTP_TIMEOUT_MS, retry_options=gemini.HTTP_RETRIES))

    def embed(texts: list[str], task: str) -> list[array]:
        out = []
        for i in range(0, len(texts), BATCH):
            batch = texts[i:i + BATCH]
            started = time.monotonic()
            response = client.models.embed_content(
                model=MODEL, contents=batch,
                config=types.EmbedContentConfig(task_type=task, output_dimensionality=DIMENSIONS))
            out += [_unit(e.values) for e in response.embeddings]
            # Pace to TEXTS_PER_MINUTE: a batch of 100 takes at least 2.4 seconds.
            time.sleep(max(0.0, len(batch) * 60 / TEXTS_PER_MINUTE - (time.monotonic() - started)))
        return out
    return embed


def refresh(conn, notes_dir: Path, embed) -> dict:
    """Sync notes, embed what's new or changed, and rebuild each note's blended vector."""
    added, changed, removed = sync_notes(conn, notes_dir)
    chars = 0
    todo = conn.execute("SELECT title, text, hash FROM analysis_notes"
                        " WHERE embedded_hash IS NULL OR embedded_hash != hash").fetchall()
    if todo:
        texts = [f"{r['title']}\n{r['text'][:NOTE_CHARS]}" for r in todo]
        chars += sum(map(len, texts))
        for r, v in zip(todo, embed(texts, "RETRIEVAL_QUERY")):
            conn.execute("UPDATE analysis_notes SET embedding=?, embedded_hash=? WHERE title=?",
                         (v.tobytes(), r["hash"], r["title"]))
    # Items whose latest transcription isn't embedded yet (or has changed since).
    stale = conn.execute(
        "SELECT t.item_id, t.id AS version_id, t.text FROM transcriptions t"
        " WHERE t.id = (SELECT max(id) FROM transcriptions WHERE item_id = t.item_id)"
        " AND coalesce((SELECT max(version_id) FROM passage_vectors p WHERE p.item_id = t.item_id), 0) != t.id"
    ).fetchall()
    embedded = 0
    for start in range(0, len(stale), 20):  # commit as we go, so an interrupted run keeps its work
        batch = stale[start:start + 20]
        texts, owners, rows = [], [], []
        for r in batch:
            # A review or a block id makes a new version of the same words: keep those passages' vectors.
            have = dict(conn.execute("SELECT text, embedding FROM passage_vectors WHERE item_id=?", (r["item_id"],)))
            for n, p in enumerate(passages(r["text"])):
                if p in have:
                    rows.append((r["item_id"], r["version_id"], n, p, have[p]))
                else:
                    texts.append(p)
                    owners.append((r["item_id"], r["version_id"], n))
        vectors = embed(texts, "RETRIEVAL_DOCUMENT") if texts else []
        chars += sum(map(len, texts))
        rows += [(i, v, n, t, vec.tobytes()) for (i, v, n), t, vec in zip(owners, texts, vectors)]
        for r in batch:
            conn.execute("DELETE FROM passage_vectors WHERE item_id=?", (r["item_id"],))
        conn.executemany("INSERT INTO passage_vectors (item_id, version_id, n, text, embedding) VALUES (?, ?, ?, ?, ?)", rows)
        conn.commit()
        embedded += len({item_id for item_id, _, _ in owners})
    blend(conn)
    cost = chars / 4 / 1_000_000 * PRICE_PER_MILLION_TOKENS
    if chars:  # for the Embeddings card on the Transcription page
        conn.execute("INSERT INTO embedding_runs (notes_embedded, items_embedded, chars, estimated_cost) VALUES (?, ?, ?, ?)",
                     (len(todo), embedded, chars, cost))
        conn.commit()
    return {"notes_added": added, "notes_changed": changed, "notes_removed": removed,
            "notes_embedded": len(todo), "items_embedded": embedded, "estimated_cost": cost}


def blend(conn) -> None:
    """Each note's vector: its own text plus the mean passage of items already given that theme."""
    for r in conn.execute("SELECT title, embedding FROM analysis_notes WHERE embedding IS NOT NULL").fetchall():
        own = _vec(r["embedding"])
        tagged = [_vec(p[0]) for p in conn.execute(
            "SELECT pv.embedding FROM passage_vectors pv JOIN item_entities ie ON ie.item_id = pv.item_id"
            " JOIN entities e ON e.id = ie.entity_id WHERE e.kind = 'theme' AND ie.accepted = 1"
            " AND lower(e.name) = lower(?)", (r["title"],))]
        if tagged:
            mean = [sum(col) / len(tagged) for col in zip(*tagged)]
            own = _unit([a + b for a, b in zip(own, _unit(mean))])
        conn.execute("UPDATE analysis_notes SET vector=? WHERE title=?", (own.tobytes(), r["title"]))
    conn.commit()
