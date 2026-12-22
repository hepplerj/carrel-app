"""Several creators or recipients in one field, kept as "A; B"."""
import yaml
from conftest import make_item

from carrel import analysis, library, variants, vault
from carrel.web import EDITABLE

MEMO = dict(doc_type="memorandum", date="1980-03-01", creator="Alan Simpson",
            recipient="Mike Synar; George Darden; Chester Atkins")


def test_split_and_join():
    assert library.split_names(" A ; B;;A ") == ["A", "B", "A"]
    assert library.join_names(["A", " B", "A", ""]) == "A; B"
    assert library.split_names("") == []


def test_each_name_is_its_own_person(conn):
    memo = make_item(conn, **MEMO)
    other = make_item(conn, doc_type="letter", date="1980-04-01", creator="Mike Synar", recipient="Alan Simpson")
    links = {(l["source"], l["target"]) for l in analysis.network(conn)["links"]}
    assert links == {("Alan Simpson", "Mike Synar"), ("Alan Simpson", "George Darden"),
                     ("Alan Simpson", "Chester Atkins"), ("Mike Synar", "Alan Simpson")}
    assert {n["id"] for n in analysis.comentions(conn, min_shared=1)["nodes"]} >= {"Mike Synar", "Chester Atkins"}
    rows, _ = library.query_items(conn, creator="Mike Synar")
    assert [r["id"] for r in rows] == [other]
    assert variants.name_counts(conn, "person")["Mike Synar"] == 2
    note = yaml.safe_load(vault.render(conn, memo, port=5055, project="").split("---")[1])
    assert note["recipient"] == ["[[Mike Synar]]", "[[George Darden]]", "[[Chester Atkins]]"]


def test_merging_a_name_rewrites_it_inside_the_list(conn):
    memo = make_item(conn, **{**MEMO, "recipient": "Mike Synar; G. Darden; George Darden"})
    assert variants.merge_names(conn, "person", "George Darden", ["G. Darden"]) == [memo]
    assert conn.execute("SELECT recipient FROM items WHERE id=?", (memo,)).fetchone()[0] == "Mike Synar; George Darden"


def test_saving_tidies_the_list_and_the_page_shows_chips(conn, client):
    item_id = make_item(conn)
    form = {**{f: "" for f in EDITABLE}, "recipient": " Mike Synar ;George Darden; Mike Synar;"}
    assert client.post(f"/items/{item_id}/metadata", data=form).status_code == 303
    assert conn.execute("SELECT recipient FROM items WHERE id=?", (item_id,)).fetchone()[0] == "Mike Synar; George Darden"
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert 'aria-label="Remove George Darden"' in html and 'class="chip-add"' in html


def test_rename_a_value_everywhere(conn, client, cfg):
    a = make_item(conn, archive="Special Collections, UNLV Libraries, University of Nevada, Las Vegas")
    b = make_item(conn, archive="Special Collections, UNLV Libraries, University of Nevada, Las Vegas")
    c = make_item(conn, archive="Denver Public Library")
    assert ("Denver Public Library", 1) in library.field_values(conn)["archive"]
    r = client.post("/upkeep/rename", data={
        "old": "archive:Special Collections, UNLV Libraries, University of Nevada, Las Vegas",
        "new": "Special Collections and Archives, University Libraries, University of Nevada, Las Vegas"})
    assert r.status_code == 303
    archives = dict(conn.execute("SELECT id, archive FROM items").fetchall())
    assert archives[a] == archives[b] == "Special Collections and Archives, University Libraries, University of Nevada, Las Vegas"
    assert archives[c] == "Denver Public Library"
    assert list(cfg.backup_dir.glob("*.db"))
    client.post("/upkeep/rename", data={"old": "title:x", "new": "y"})  # only the four value fields
    html = client.get(f"/items/{c}").get_data(as_text=True)
    assert 'list="values-archive"' in html and '<option value="Denver Public Library">' in html


def test_rename_a_list(conn, client, cfg):
    a, b, c = make_item(conn), make_item(conn), make_item(conn)
    library.add_to_list(conn, [a, b], "Chaptr 2")
    library.add_to_list(conn, [b, c], "Chapter 2")
    assert "Chaptr 2 (2)" in client.get("/upkeep").get_data(as_text=True)
    r = client.post("/upkeep/rename-list", data={"old": "Chaptr 2", "new": "Chapter 2"})  # merges
    assert r.status_code == 303
    assert [(l["name"], l["n"]) for l in library.lists(conn)] == [("Chapter 2", 3)]
    assert list(cfg.backup_dir.glob("*.db"))
