"""Likely variants of the same name (James G. Watt / James Watt / J. G. Watt / Watt, James),
from entities and from items' creator and recipient fields, for review and merging."""

import re
import unicodedata
from collections import defaultdict

from carrel import entities, library

TITLES = {"mr", "mrs", "ms", "miss", "dr", "sen", "senator", "rep", "representative", "hon",
          "gov", "governor", "rev", "prof", "secretary", "sec", "president", "pres", "judge", "the"}
SUFFIXES = {"jr", "sr", "ii", "iii", "iv"}
ORG_NOISE = {"the", "inc", "incorporated", "co", "corp", "ltd"}
MAX_GROUPS = 60


def _words(name: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().casefold()
    return re.findall(r"[a-z0-9]+", plain.replace("&", " and "))


def person_key(name: str) -> tuple[str, str] | None:
    """(surname, first name or initial), or None for names too short to compare safely."""
    if "," in name:  # "Watt, James G." (but not "James Watt, Jr.")
        last, rest = name.split(",", 1)
        if rest.strip() and set(_words(rest)) - SUFFIXES:
            name = f"{rest} {last}"
    words = [w for w in _words(name) if w not in TITLES]
    while words and words[-1] in SUFFIXES:
        words.pop()
    return (words[-1], words[0]) if len(words) >= 2 else None


def _compatible(a: str, b: str) -> bool:
    return a == b or (len(a) == 1 and b.startswith(a)) or (len(b) == 1 and a.startswith(b))


def org_key(name: str) -> str:
    return " ".join(w for w in _words(name) if w not in ORG_NOISE)


def name_counts(conn, kind: str) -> dict[str, int]:
    """Every name of this kind with how many items use it (accepted links, plus creator and
    recipient fields for people)."""
    counts: dict[str, int] = defaultdict(int)
    for row in entities.all_with_counts(conn, kind):
        counts[row["name"]] += row["items"]
    if kind == "person":
        for column in ("creator", "recipient"):
            for value, n in conn.execute(
                    f"SELECT {column}, count(*) FROM items WHERE {column} != '' GROUP BY {column}"):
                for name in library.split_names(value):
                    counts[name] += n
    return counts


def groups(conn, kind: str) -> list[list[tuple[str, int]]]:
    """Groups of two or more names that look like one, busiest first; each sorted busiest first."""
    counts = name_counts(conn, kind)
    clusters: list[set[str]] = []
    if kind == "person":
        by_surname: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for name in counts:
            key = person_key(name)
            if key:
                by_surname[key[0]].append((key[1], name))
        for members in by_surname.values():
            parent = {name: name for _, name in members}

            def root(n):
                while parent[n] != n:
                    n = parent[n]
                return n
            for i, (first_a, a) in enumerate(members):
                for first_b, b in members[i + 1:]:
                    if _compatible(first_a, first_b):
                        parent[root(a)] = root(b)
            joined: dict[str, set[str]] = defaultdict(set)
            for _, name in members:
                joined[root(name)].add(name)
            clusters += joined.values()
    else:
        by_key: dict[str, set[str]] = defaultdict(set)
        for name in counts:
            if org_key(name):
                by_key[org_key(name)].add(name)
        clusters = list(by_key.values())
    found = [sorted(((n, counts[n]) for n in c), key=lambda x: (-x[1], -len(x[0]), x[0]))
             for c in clusters if len(c) > 1]
    found.sort(key=lambda g: -sum(n for _, n in g))
    return found[:MAX_GROUPS]


def merge_names(conn, kind: str, keep: str, others: list[str]) -> list[int]:
    """Make `keep` the one name: entities merge into it (others become its aliases), and for
    people, items' creator and recipient fields are rewritten. Returns the affected item ids."""
    keep = keep.strip()
    target = entities.get_or_create(conn, kind, keep)
    affected: set[int] = set()
    for name in others:
        entity = entities.find(conn, kind, name)
        if entity and entity["id"] != target:
            affected.update(entities.merge(conn, entity["id"], target))
    if kind == "person" and others:
        gone = set(others)
        for column in ("creator", "recipient"):
            for item_id, value in conn.execute(f"SELECT id, {column} FROM items WHERE {column} != ''").fetchall():
                names = library.split_names(value)
                if gone & set(names):
                    conn.execute(f"UPDATE items SET {column}=?, updated_at=datetime('now') WHERE id=?",
                                 (library.join_names(keep if n in gone else n for n in names), item_id))
                    affected.add(item_id)
    conn.commit()
    return sorted(affected)
