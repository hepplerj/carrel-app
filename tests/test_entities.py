import json

import pytest
from conftest import make_item

from carrel import entities


def test_find_matches_name_and_alias_case_insensitively(conn):
    eid = entities.get_or_create(conn, "person", "Mandy Arney")
    conn.execute("UPDATE entities SET aliases=? WHERE id=?", (json.dumps(["Mandy Arnie"]), eid))
    assert entities.find(conn, "person", "mandy arney")["id"] == eid
    assert entities.find(conn, "person", " MANDY ARNIE ")["id"] == eid
    assert entities.find(conn, "place", "Mandy Arney") is None


def test_link_never_duplicates_or_downgrades(conn):
    item_id = make_item(conn)
    eid = entities.link(conn, item_id, "theme", "grasslands", "tropy", accepted=True)
    assert entities.suggest(conn, item_id, "theme", "Grasslands") == eid
    [row] = entities.for_item(conn, item_id)
    assert (row["origin"], row["accepted"]) == ("tropy", 1)


def test_accept_and_reject(conn):
    item_id = make_item(conn)
    keep = entities.suggest(conn, item_id, "organization", "Inyan Kara Grazing Association")
    junk = entities.suggest(conn, item_id, "organization", "Executive Committee")
    entities.accept(conn, item_id, keep)
    entities.reject(conn, item_id, junk)
    assert [(r["name"], r["accepted"]) for r in entities.for_item(conn, item_id)] == \
        [("Inyan Kara Grazing Association", 1)]
    assert entities.get(conn, junk) is None  # unused suggestion is dropped entirely


def test_merge_moves_links_and_keeps_alias_for_future_matches(conn):
    a, b, c = make_item(conn), make_item(conn), make_item(conn)
    arney = entities.link(conn, a, "person", "Mandy Arney", "tropy", accepted=True)
    arnie = entities.suggest(conn, b, "person", "Mandy Arnie")
    affected = entities.merge(conn, arnie, arney)
    assert affected == [b]
    assert entities.get(conn, arnie) is None
    assert json.loads(entities.get(conn, arney)["aliases"]) == ["Mandy Arnie"]
    assert [(r["id"], r["accepted"]) for r in entities.for_item(conn, b)] == [(arney, 0)]
    assert entities.suggest(conn, c, "person", "mandy arnie") == arney


def test_merge_and_rename_guards(conn):
    person = entities.get_or_create(conn, "person", "Wallop")
    place = entities.get_or_create(conn, "place", "Wallop")
    with pytest.raises(ValueError):
        entities.merge(conn, person, place)
    other = entities.get_or_create(conn, "person", "Malcolm Wallop")
    with pytest.raises(ValueError, match="merge"):
        entities.rename(conn, person, "malcolm wallop")
    entities.rename(conn, other, "Senator Malcolm Wallop")
    assert entities.get(conn, other)["name"] == "Senator Malcolm Wallop"
    with pytest.raises(ValueError):
        entities.get_or_create(conn, "event", "Sagebrush Rebellion")


def test_accepted_names_counts_and_delete(conn):
    item_id = make_item(conn)
    p = entities.link(conn, item_id, "person", "Jim Darlington", "tropy", accepted=True)
    entities.suggest(conn, item_id, "place", "Inyan Kara")
    names = entities.accepted_names(conn, item_id)
    assert names == {"person": ["Jim Darlington"], "organization": [], "place": [], "theme": []}
    counts = {r["name"]: r["items"] for r in entities.all_with_counts(conn)}
    assert counts == {"Jim Darlington": 1, "Inyan Kara": 0}
    assert [r["name"] for r in entities.all_with_counts(conn, "place")] == ["Inyan Kara"]
    assert entities.delete(conn, p) == [item_id]
    assert entities.accepted_names(conn, item_id)["person"] == []


def test_entities_page_is_paged_searchable_and_suggests_every_name(conn, client):
    for n in range(120):
        entities.get_or_create(conn, "person", f"Person {n:03d}")
    entities.get_or_create(conn, "place", "Elko")
    conn.commit()
    html = client.get("/entities?kind=person").get_data(as_text=True)
    assert "121 persons" not in html and "120 persons" in html and "Page 1 of 2" in html
    assert html.count('placeholder="Merge into…"') == 100
    assert '<option value="Person 119">' in html  # merge suggestions include names on later pages
    assert "Person 119</a>" not in html and "Person 119</a>" in client.get("/entities?kind=person&page=2").get_data(as_text=True)
    found = client.get("/entities?q=elk").get_data(as_text=True)
    assert "1 entities" in found and "Elko</a>" in found


def test_delete_ticked_names_from_a_duplicate_group(conn, client, cfg):
    item = make_item(conn, creator="A. P. Writer")
    other = make_item(conn)
    for i in (item, other):
        entities.suggest(conn, i, "organization", "Associated Press")
    entities.suggest(conn, item, "organization", "The Associated Press")
    conn.commit()
    r = client.post("/entities/variants/delete", data={"kind": "organization",
                                                      "names": ["Associated Press", "The Associated Press"]})
    assert r.status_code == 303
    assert entities.find(conn, "organization", "Associated Press") is None
    assert entities.find(conn, "organization", "The Associated Press") is None
    assert not entities.for_item(conn, other)
    assert list(cfg.backup_dir.glob("carrel-*.db"))
    flash = client.get("/entities/duplicates").get_data(as_text=True)
    assert "Deleted 2 names from 2 documents." in flash
    client.post("/entities/variants/delete", data={"kind": "person", "names": ["A. P. Writer"]})
    assert "only appears as a letter&#39;s sender or recipient" in client.get("/entities/duplicates").get_data(as_text=True)
    assert conn.execute("SELECT creator FROM items WHERE id=?", (item,)).fetchone()[0] == "A. P. Writer"


def test_accept_or_reject_all_suggestions_of_one_kind(conn, client):
    item = make_item(conn)
    for name in ("Alan Simpson", "Malcolm Wallop"):
        entities.link(conn, item, "person", name, "gemini", False)
    entities.link(conn, item, "person", "James Watt", "user", True)
    entities.link(conn, item, "place", "Cody", "gemini", False)
    conn.commit()
    html = client.get(f"/items/{item}").get_data(as_text=True)
    assert 'hx-confirm="Accept all 2 suggested people?"' in html
    assert "suggested places" not in html  # one suggestion needs no "all"
    assert client.post(f"/items/{item}/entities/all/person/reject").status_code == 303
    left = {(e["name"], e["accepted"]) for e in entities.for_item(conn, item)}
    assert left == {("James Watt", 1), ("Cody", 0)}
    client.post(f"/items/{item}/entities/all/place/accept")
    assert {(e["name"], e["accepted"]) for e in entities.for_item(conn, item)} == {("James Watt", 1), ("Cody", 1)}
    assert client.post(f"/items/{item}/entities/all/vibes/accept").status_code == 400
