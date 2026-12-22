"""People, organizations, places and themes: matching, suggestions, review and merging."""

import json
import sqlite3

KINDS = ("person", "organization", "place", "theme")
KIND_LABELS = {"person": "People", "organization": "Organizations", "place": "Places", "theme": "Themes"}


def get(conn, entity_id) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM entities WHERE id=?", (entity_id,)).fetchone()


def find(conn, kind, name) -> sqlite3.Row | None:
    name = name.strip()
    return conn.execute(
        "SELECT * FROM entities e WHERE kind=? AND (lower(name)=lower(?) OR EXISTS ("
        " SELECT 1 FROM json_each(e.aliases) WHERE lower(json_each.value)=lower(?)))",
        (kind, name, name),
    ).fetchone()


def get_or_create(conn, kind, name) -> int:
    if kind not in KINDS:
        raise ValueError(f"unknown entity kind: {kind}")
    row = find(conn, kind, name)
    if row:
        return row["id"]
    return conn.execute(
        "INSERT INTO entities (kind, name) VALUES (?, ?)", (kind, name.strip())
    ).lastrowid


def link(conn, item_id, kind, name, origin, accepted) -> int:
    entity_id = get_or_create(conn, kind, name)
    conn.execute(
        "INSERT OR IGNORE INTO item_entities (item_id, entity_id, origin, accepted)"
        " VALUES (?, ?, ?, ?)",
        (item_id, entity_id, origin, int(accepted)),
    )
    if accepted:
        conn.execute(
            "UPDATE item_entities SET accepted=1 WHERE item_id=? AND entity_id=?",
            (item_id, entity_id),
        )
    conn.commit()
    return entity_id


def suggest(conn, item_id, kind, name) -> int:
    """A Gemini suggestion: pending, unless the item already has that entity."""
    return link(conn, item_id, kind, name, "gemini", accepted=False)


def accept(conn, item_id, entity_id) -> None:
    conn.execute(
        "UPDATE item_entities SET accepted=1 WHERE item_id=? AND entity_id=?", (item_id, entity_id)
    )
    conn.commit()


def reject(conn, item_id, entity_id) -> None:
    conn.execute("DELETE FROM item_entities WHERE item_id=? AND entity_id=?", (item_id, entity_id))
    conn.execute(
        "DELETE FROM entities WHERE id=? AND aliases='[]' AND memo=''"  # a memo is worth keeping
        " AND NOT EXISTS (SELECT 1 FROM item_entities WHERE entity_id=?)",
        (entity_id, entity_id),
    )
    conn.commit()


def for_item(conn, item_id) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT e.id, e.kind, e.name, ie.origin, ie.accepted FROM item_entities ie"
        " JOIN entities e ON e.id = ie.entity_id WHERE ie.item_id=?"
        " ORDER BY e.kind, lower(e.name)",
        (item_id,),
    ).fetchall()


def names_by_kind(conn) -> dict[str, list[str]]:
    """Every entity name per kind, for the tag boxes' suggestions (the page leaves out the ones an item has)."""
    names: dict[str, list[str]] = {kind: [] for kind in KINDS}
    for row in conn.execute("SELECT kind, name FROM entities ORDER BY lower(name)"):
        names.setdefault(row["kind"], []).append(row["name"])
    return names


def accepted_names(conn, item_id) -> dict[str, list[str]]:
    names: dict[str, list[str]] = {kind: [] for kind in KINDS}
    for row in for_item(conn, item_id):
        if row["accepted"]:
            names[row["kind"]].append(row["name"])
    return names


def all_with_counts(conn, kind: str | None = None) -> list[sqlite3.Row]:
    where = " WHERE e.kind=?" if kind else ""
    return conn.execute(
        "SELECT e.*, count(ie.item_id) AS items FROM entities e"
        " LEFT JOIN item_entities ie ON ie.entity_id = e.id AND ie.accepted = 1"
        f"{where} GROUP BY e.id ORDER BY e.kind, lower(e.name)",
        (kind,) if kind else (),
    ).fetchall()


def page_with_counts(conn, kind=None, q="", page=1, size=100, sort="name") -> tuple[list[sqlite3.Row], int]:
    """One page of entities (optionally one kind, name or alias containing q) and the total."""
    clauses, params = [], []
    if kind:
        clauses.append("e.kind=?")
        params.append(kind)
    if q:
        clauses.append("(e.name LIKE ? OR e.aliases LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    total = conn.execute(f"SELECT count(*) FROM entities e{where}", params).fetchone()[0]
    order = "items DESC, lower(e.name)" if sort == "items" else "e.kind, lower(e.name)"
    rows = conn.execute(
        "SELECT e.*, (SELECT count(*) FROM item_entities ie WHERE ie.entity_id = e.id AND ie.accepted = 1)"
        f" AS items FROM entities e{where} ORDER BY {order} LIMIT ? OFFSET ?",
        [*params, size, (page - 1) * size]).fetchall()
    return rows, total


def names_of_kind(conn, kind) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM entities WHERE kind=? ORDER BY lower(name)", (kind,))]


def items_of(conn, entity_id) -> list[int]:
    return [r[0] for r in conn.execute(
        "SELECT item_id FROM item_entities WHERE entity_id=? ORDER BY item_id", (entity_id,)
    )]


def _move_highlights(conn, entity, name: str | None) -> list[int]:
    """A theme's highlights follow it (issue #35): renamed or merged to `name`, deleted when None.
    Highlights match by any of its names, ignoring case. Returns the items that had them."""
    if entity["kind"] != "theme":
        return []
    names = [n.lower() for n in [entity["name"], *json.loads(entity["aliases"])]]
    where = f"lower(theme) IN ({','.join('?' * len(names))})"
    affected = [r[0] for r in conn.execute(f"SELECT DISTINCT item_id FROM highlights WHERE {where}", names)]
    if name is not None:  # OR IGNORE: the same passage already filed under `name` stays once
        conn.execute(f"UPDATE OR IGNORE highlights SET theme=? WHERE {where}", [name, *names])
    conn.execute(f"DELETE FROM highlights WHERE {where} AND theme IS NOT ?", [*names, name])
    return affected


def merge(conn, source_id, target_id) -> list[int]:
    """Fold source into target: links move, source's names become target's aliases."""
    source, target = get(conn, source_id), get(conn, target_id)
    if source is None or target is None or source_id == target_id or source["kind"] != target["kind"]:
        raise ValueError("can only merge two different entities of the same kind")
    affected = items_of(conn, source_id)
    conn.execute(
        "INSERT OR IGNORE INTO item_entities (item_id, entity_id, origin, accepted)"
        " SELECT item_id, ?, origin, accepted FROM item_entities WHERE entity_id=?",
        (target_id, source_id),
    )
    conn.execute(
        "UPDATE item_entities SET accepted=1 WHERE entity_id=? AND item_id IN"
        " (SELECT item_id FROM item_entities WHERE entity_id=? AND accepted=1)",
        (target_id, source_id),
    )
    affected = sorted({*affected, *_move_highlights(conn, source, target["name"])})
    aliases = json.loads(target["aliases"])
    for name in [source["name"], *json.loads(source["aliases"])]:
        known = {target["name"].lower(), *(a.lower() for a in aliases)}
        if name.lower() not in known:
            aliases.append(name)
    memo = "\n\n".join(m for m in (target["memo"], source["memo"]) if m)  # memos join, nothing lost
    conn.execute("UPDATE entities SET aliases=?, memo=? WHERE id=?", (json.dumps(aliases), memo, target_id))
    conn.execute("DELETE FROM entities WHERE id=?", (source_id,))  # cascades its links
    conn.commit()
    return affected


def rename(conn, entity_id, name) -> list[int]:
    entity = get(conn, entity_id)
    if not name.strip():
        raise ValueError("a name can't be blank")
    clash = find(conn, entity["kind"], name)
    if clash and clash["id"] != entity_id:
        raise ValueError(f"{name!r} already exists; merge instead")
    moved = _move_highlights(conn, entity, name.strip())
    conn.execute("UPDATE entities SET name=? WHERE id=?", (name.strip(), entity_id))
    if name.strip() != entity["name"]:  # a renamed place is placed again by the next `carrel places --apply`
        conn.execute("UPDATE entities SET lat=NULL, lon=NULL, geonameid='', geo_name='', geo_how=''"
                     " WHERE id=?", (entity_id,))
    conn.commit()
    return sorted({*items_of(conn, entity_id), *moved})


def delete(conn, entity_id) -> list[int]:
    affected = sorted({*items_of(conn, entity_id), *_move_highlights(conn, get(conn, entity_id), None)})
    conn.execute("DELETE FROM entities WHERE id=?", (entity_id,))
    conn.commit()
    return affected
