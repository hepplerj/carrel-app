"""Appending one item to another: the reverse of splitting a page off."""

import json

import pytest
from conftest import make_image, make_item, make_page

from carrel import analysis, entities, library, versions


def clipping(conn, tmp_path, name, pages, **fields):
    item_id = make_item(conn, doc_type="newspaper", date="1981-12-31", publisher="Argus Leader",
                        collection="Newspapers.com", **fields)
    return item_id, [make_page(conn, item_id, make_image(tmp_path / f"{name}{n}.png")) for n in range(pages)]


def test_append_carries_pages_text_and_names_and_the_source_steps_aside(conn, tmp_path):
    first, (a1, a2) = clipping(conn, tmp_path, "a", 2, title="Hunting group out of money", page="15", creator="")
    rest, (b1,) = clipping(conn, tmp_path, "b", 1, title="*Hunt", page="16", creator="Staff writer")
    versions.add_transcription(conn, first, "<!-- page 1 -->\n\nHunting group\n\n<!-- page 2 -->\n\nout of money\n",
                               origin="gemini", page_models=["flash", "flash"], reviewed=True, cost=0.02)
    versions.add_transcription(conn, rest, "<!-- page 1 -->\n\nContinued from page 15\n", origin="gemini",
                               page_models=["pro"], reviewed=True, cost=0.01)
    entities.link(conn, first, "place", "Sioux Falls", "gemini", accepted=False)
    entities.link(conn, rest, "place", "Sioux Falls", "user", accepted=True)
    entities.link(conn, rest, "person", "Bill Janklow", "gemini", accepted=False)
    library.add_to_list(conn, [rest], "Hunting")
    versions.save_notes(conn, rest, "### Content\nThe fees part.")

    versions.append_item(conn, rest, first)

    assert [r[0] for r in conn.execute("SELECT id FROM pages WHERE item_id=? ORDER BY position", (first,))] == [a1, a2, b1]
    t = versions.current_transcription(conn, first)
    assert t["text"] == ("<!-- page 1 -->\n\nHunting group\n\n<!-- page 2 -->\n\nout of money\n\n"
                         "<!-- page 3 -->\n\nContinued from page 15\n")
    assert (json.loads(t["page_models"]), t["origin"], t["reviewed"], t["cost"]) == (["flash", "flash", "pro"], "gemini", 1, None)
    row = library.item_row(conn, first)
    assert (row["title"], row["page"], row["creator"]) == ("Hunting group out of money", "15", "Staff writer")  # blanks filled
    names = {(e["name"], e["accepted"]) for e in entities.for_item(conn, first)}
    assert names == {("Sioux Falls", 1), ("Bill Janklow", 0)} and entities.for_item(conn, rest) == []
    assert library.item_lists(conn, first) == ["Hunting"] and library.item_lists(conn, rest) == []
    assert "### Notes from the appended pages" in versions.current_notes(conn, first)

    # The source keeps its history but steps aside: out of the Library and of Analytics.
    assert versions.current_transcription(conn, rest)["text"] == "<!-- page 1 -->\n\nContinued from page 15\n"
    assert [r["id"] for r in library.query_items(conn)[0]] == [first]
    assert [r["id"] for r in library.query_items(conn, status="archived")[0]] == [rest]
    assert analysis.terms_over_time(conn, ["Continued"])["series"][0]["total"] == 1


def test_append_refuses_what_it_cant_do_cleanly(conn, tmp_path):
    first, _ = clipping(conn, tmp_path, "a", 1, title="One")
    rest, _ = clipping(conn, tmp_path, "b", 1, title="Two")
    versions.add_transcription(conn, first, "<!-- page 1 -->\n\nText\n", origin="gemini")
    with pytest.raises(ValueError, match="transcribe it first"):
        versions.append_item(conn, rest, first)
    with pytest.raises(ValueError, match="itself"):
        versions.append_item(conn, first, first)


def test_append_route_suggests_the_same_paper_and_guards(conn, client, tmp_path):
    first, _ = clipping(conn, tmp_path, "a", 1, title="Hunting group out of money", page="15")
    rest, _ = clipping(conn, tmp_path, "b", 1, title="*Hunt", page="16")
    html = client.get(f"/items/{rest}").get_data(as_text=True)
    assert f'<option value="{first}">Argus Leader, p. 15: Hunting group out of money (#{first})</option>' in html
    conn.execute("INSERT INTO jobs (item_id, status) VALUES (?, 'queued')", (first,))
    conn.commit()
    assert client.post(f"/items/{rest}/append", data={"target": first}).status_code == 409
    conn.execute("DELETE FROM jobs")
    conn.commit()
    r = client.post(f"/items/{rest}/append", data={"target": first, "other": ""})
    assert r.status_code == 303 and r.location.endswith(f"/items/{first}")
    assert "Appended to" in client.get(f"/items/{rest}").get_data(as_text=True)
    assert "Append to another item" not in client.get(f"/items/{rest}").get_data(as_text=True)
