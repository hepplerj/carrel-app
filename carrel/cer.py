"""Score transcriptions against hand-made reference transcriptions.

`carrel score [REFS]` scores each REFS/<item id>-anything.md against that item's latest Gemini
transcription (REFS defaults to refs/ in the repo). `carrel score --reviewed` uses your reviews
instead: each item's latest reviewed version against the last Gemini version at or before it, so
it counts only the mistakes you caught. `python -m carrel.cer REF HYP` scores two files.

CER = character errors / reference length; WER = the same over words.
Frontmatter, page markers, [handwritten: ...] and [stamp: ...] tags, [photo]-style notes,
[not transcribed: ...] placeholders and
whitespace differences are ignored, and ~~struck~~ and <u>underlined</u> text count as plain text;
case and punctuation count. So the score covers the typed text only, not the annotations.
The "meaningful" columns (m-CER, m-WER) also ignore case and punctuation.
"""
import json
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path

REFS = Path(__file__).resolve().parent.parent / "refs"
HEADER = f"{'document':40} {'CER':>7} {'WER':>7} {'m-CER':>7} {'m-WER':>7}"


def normalize(text: str) -> str:
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.DOTALL)
    text = re.sub(r"<!-- page \d+ -->", "", text)
    text = re.sub(r"\[handwritten:[^\[\]]*(?:\[[^\]]*\][^\[\]]*)*\]", "", text)  # tolerates one nested [..?]
    text = re.sub(r"\[stamp:[^\]]*\]|\[(?:photo|map|chart|cartoon)\]", "", text)
    text = re.sub(r"~~|</?u>", "", text)
    text = re.sub(r"\[not transcribed:[^\]]*\]", "", text)  # skipped or declined pages
    return " ".join(text.split())


def meaningful(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", "", text.lower()).split())


def error_rate(ref, hyp) -> float:
    # ponytail: difflib opcodes approximate Levenshtein (can overcount slightly);
    # swap in rapidfuzz.distance.Levenshtein if exact numbers ever matter.
    ops = SequenceMatcher(None, ref, hyp, autojunk=False).get_opcodes()
    errors = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in ops if tag != "equal")
    return errors / max(len(ref), 1)


def score(ref: str, hyp: str) -> tuple[float, float, float, float]:
    """Strict CER, strict WER, meaningful CER, meaningful WER."""
    ref, hyp = normalize(ref), normalize(hyp)
    mref, mhyp = meaningful(ref), meaningful(hyp)
    return (error_rate(ref, hyp), error_rate(ref.split(), hyp.split()),
            error_rate(mref, mhyp), error_rate(mref.split(), mhyp.split()))


def row(name: str, scores) -> str:
    return f"{name[:40]:40}" + "".join(f" {x:7.2%}" for x in scores)


def score_refs(conn, refs: Path) -> list[str]:
    """One line per reference file, scored against its item's latest Gemini transcription."""
    lines = [HEADER + "  model"]
    for path in sorted(refs.glob("*.md")):
        m = re.match(r"\d+", path.stem)
        hyp = m and conn.execute(
            "SELECT text, page_models FROM transcriptions WHERE item_id=? AND origin='gemini'"
            " ORDER BY id DESC LIMIT 1", (int(m.group()),)).fetchone()
        if not hyp:
            lines.append(f"{path.stem[:40]:40} {'no item id' if not m else 'no Gemini transcription':>31}")
            continue
        models = ", ".join(sorted(set(json.loads(hyp["page_models"]))))
        lines.append(row(path.stem, score(path.read_text(encoding="utf-8"), hyp["text"])) + f"  {models}")
    return lines


def score_reviewed(conn) -> list[str]:
    """One line per reviewed item: its latest reviewed version against Gemini's text before it."""
    lines = [HEADER + "  model"]
    rows = conn.execute(
        "SELECT r.item_id, i.title, r.text AS ref, g.text AS hyp, g.page_models FROM transcriptions r"
        " JOIN items i ON i.id = r.item_id"
        " JOIN transcriptions g ON g.id = (SELECT max(id) FROM transcriptions"
        "   WHERE item_id = r.item_id AND origin = 'gemini' AND id <= r.id)"
        " WHERE r.id = (SELECT max(id) FROM transcriptions WHERE item_id = r.item_id AND reviewed = 1)"
        " ORDER BY r.item_id").fetchall()
    for r in rows:
        models = ", ".join(sorted(set(json.loads(r["page_models"]))))
        lines.append(row(f"{r['item_id']} {r['title']}", score(r["ref"], r["hyp"])) + f"  {models}")
    return lines


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    ref, hyp = (Path(p).read_text(encoding="utf-8") for p in sys.argv[1:])
    print(HEADER)
    print(row(Path(sys.argv[1]).stem, score(ref, hyp)))
