"""Name variants: grouping likely duplicates and merging them everywhere."""

import json

from conftest import make_item

from carrel import entities, variants


def test_person_keys_ignore_titles_suffixes_order_and_accents():
    k = variants.person_key
    assert k("James G. Watt") == k("Watt, James") == k("Sen. James Watt Jr.") == ("watt", "james")
    assert k("J. G. Watt") == ("watt", "j")
    assert k("Étienne Laplace") == ("laplace", "etienne")
    assert k("Watt") is None  # a lone surname is too ambiguous to group


def test_groups_people_from_entities_and_letter_fields(conn):
    make_item(conn, creator="James G. Watt", recipient="Malcolm Wallop")
    make_item(conn, creator="Watt, James", recipient="Malcolm R. Wallop")
    entities.link(conn, make_item(conn), "person", "J. G. Watt", "gemini", accepted=True)
    make_item(conn, creator="John Smith", recipient="Jane Smith")  # same surname, different people
    groups = {frozenset(n for n, _ in g) for g in variants.groups(conn, "person")}
    assert frozenset({"James G. Watt", "Watt, James", "J. G. Watt"}) in groups
    assert frozenset({"Malcolm Wallop", "Malcolm R. Wallop"}) in groups
    assert not any("John Smith" in g for g in groups)


def test_groups_organizations_by_normalized_name(conn):
    for name in ("The Sierra Club", "Sierra Club", "U.S. Forest Service", "U. S. Forest Service", "Forest Trust"):
        entities.link(conn, make_item(conn), "organization", name, "gemini", accepted=True)
    groups = {frozenset(n for n, _ in g) for g in variants.groups(conn, "organization")}
    assert groups == {frozenset({"The Sierra Club", "Sierra Club"}),
                      frozenset({"U.S. Forest Service", "U. S. Forest Service"})}


def test_merge_names_rewrites_letters_and_merges_entities(conn):
    a = make_item(conn, creator="Watt, James", recipient="")
    b = make_item(conn, creator="Cecil Andrus", recipient="J. G. Watt")
    entities.link(conn, b, "person", "J. G. Watt", "gemini", accepted=True)
    affected = variants.merge_names(conn, "person", "James G. Watt", ["Watt, James", "J. G. Watt"])
    assert set(affected) == {a, b}
    rows = {r["id"]: (r["creator"], r["recipient"]) for r in conn.execute("SELECT * FROM items")}
    assert rows[a] == ("James G. Watt", "") and rows[b] == ("Cecil Andrus", "James G. Watt")
    watt = entities.find(conn, "person", "James G. Watt")
    assert "J. G. Watt" in json.loads(watt["aliases"]) and entities.find(conn, "person", "J. G. Watt")["id"] == watt["id"]
    assert entities.accepted_names(conn, b)["person"] == ["James G. Watt"]


def test_entities_page_and_merge_route(conn, client, cfg):
    make_item(conn, creator="Alan Simpson")
    make_item(conn, creator="Alan K. Simpson")
    assert "Possible duplicates" not in client.get("/entities").get_data(as_text=True)
    html = client.get("/entities/duplicates").get_data(as_text=True)
    assert "groups of person names" in html and 'value="Alan K. Simpson"' in html
    client.post("/entities/variants", data={"kind": "person", "keep": "Alan K. Simpson",
                                            "names": ["Alan Simpson", "Alan K. Simpson"]})
    assert {r[0] for r in conn.execute("SELECT creator FROM items")} == {"Alan K. Simpson"}
    assert list(cfg.backup_dir.glob("carrel-*.db"))
    assert "Tick at least two" in client.post(
        "/entities/variants", data={"kind": "person", "keep": "X", "names": ["X"]}, follow_redirects=True).get_data(as_text=True)


def test_merging_a_person_on_the_entities_table_rewrites_letters(conn, client):
    letter = make_item(conn, creator="Cecil Andrus", recipient="AKS")
    entities.link(conn, letter, "person", "AKS", "tropy", accepted=True)
    entities.link(conn, make_item(conn, creator="Alan K. Simpson"), "person", "Alan K. Simpson", "tropy", accepted=True)
    aks = entities.find(conn, "person", "AKS")
    client.post(f"/entities/{aks['id']}/merge", data={"target": "Alan K. Simpson"})
    assert conn.execute("SELECT recipient FROM items WHERE id=?", (letter,)).fetchone()[0] == "Alan K. Simpson"
    assert entities.find(conn, "person", "AKS")["name"] == "Alan K. Simpson"  # AKS is now an alias
    assert entities.accepted_names(conn, letter)["person"] == ["Alan K. Simpson"]
