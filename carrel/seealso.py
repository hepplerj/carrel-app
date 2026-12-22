"""See also (issue #43): Jason's source notes (`05 Sources`) and analysis notes (`03 Analysis`) cut into
passages and embedded on this Mac by `llm` with a local sentence-transformers model (free, no key), in
`data/seealso.db`; then the sources and notes closest in meaning to one of them. Read-only on the vault.
Against Carrel's Gemini `similar` on 102 sources sharing a theme it found as many partners (#43)."""
import json
import re
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from carrel import leads

MODEL = "sentence-transformers/nomic-ai/modernbert-embed-base"
COLLECTION = "notes"
PREFIX = "search_document: "  # the model's task prefix for stored text
CARREL_ID = re.compile(r"^carrel_id:\s*(\d+)\s*$", re.M)


def _split(key: str, raw: str):
    body = leads.CODE.sub(" ", leads.FRONTMATTER.sub("", raw))
    text = leads.LINK.sub(lambda m: f" {m.group(2) or m.group(1)} ", body)  # a link counts as its words
    for k, passage in enumerate(leads.passages(text)):
        yield f"{key}:{k}", PREFIX + passage


def passages(sources_dir: Path, notes_dir: Path):
    """(id, text) per passage: '<carrel id>:<n>' for a source's note, 'note:<title>:<n>' for an analysis note."""
    for p in sorted(sources_dir.rglob("*.md")):
        raw = p.read_text(errors="replace")
        if m := CARREL_ID.search(raw[:4000]):
            yield from _split(m.group(1), raw)
    for p in sorted(notes_dir.rglob("*.md")):
        yield from _split(f"note:{p.stem}", p.read_text(errors="replace"))


def refresh(sources_dir: Path, notes_dir: Path, db_path: Path, run=subprocess.run) -> int:
    """Embed every passage with `llm embed-multi` (it skips passages whose text is unchanged), then drop
    the passages of notes that shrank or went away. Returns the number of passages."""
    rows = dict(passages(sources_dir, notes_dir))
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl") as f:
        f.writelines(json.dumps({"id": i, "content": c}) + "\n" for i, c in rows.items())
        f.flush()
        run(["llm", "embed-multi", COLLECTION, f.name, "--format", "nl", "-m", MODEL, "-d", str(db_path),
             "--store", "--batch-size", "64"], check=True)
    with sqlite3.connect(db_path) as conn:
        cid = "(SELECT id FROM collections WHERE name=?)"
        stale = [(r[0], COLLECTION) for r in conn.execute(f"SELECT id FROM embeddings WHERE collection_id={cid}",
                                                          (COLLECTION,)) if r[0] not in rows]
        conn.executemany(f"DELETE FROM embeddings WHERE id=? AND collection_id={cid}", stale)
    return len(rows)


_loaded: dict[Path, tuple[float, list]] = {}


def _all(db_path: Path) -> list[tuple[str, str, object]]:
    """(note key, passage, unit vector) for every passage, kept in memory (about 200 MB) until the
    file changes, so a running server picks up a new `just see-also` by itself."""
    mtime = db_path.stat().st_mtime
    if _loaded.get(db_path, (None,))[0] != mtime:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        _loaded[db_path] = mtime, [(i.rsplit(":", 1)[0], (c or "").removeprefix(PREFIX), leads._unit(leads._vec(e)))
                            for i, c, e in conn.execute("SELECT e.id, e.content, e.embedding FROM embeddings e JOIN"
                                                        " collections c ON c.id = e.collection_id WHERE c.name=?",
                                                        (COLLECTION,))]
        conn.close()
    return _loaded[db_path][1]


def neighbours(db_path: Path, key: str, limit: int = 15) -> list[tuple[str, float, str]] | None:
    """The notes closest to one note (key '<carrel id>' or 'note:<title>'): the mean of its passages against
    every other note's best passage. (key, score, that passage), best first; None if the note has none."""
    rows = _all(db_path)
    own = [v for k, _, v in rows if k == key]
    if not own:
        return None
    target = leads._unit([sum(col) / len(own) for col in zip(*own)])
    best: dict[str, tuple[float, str]] = {}
    for k, passage, v in rows:  # ponytail: pure-Python scan of ~60,000 passages; numpy if it gets slow
        if k != key:
            score = leads._dot(target, v)
            if score > best.get(k, (-2.0, ""))[0]:
                best[k] = (score, passage)
    return [(k, s, p) for k, (s, p) in sorted(best.items(), key=lambda kv: -kv[1][0])[:limit]]
