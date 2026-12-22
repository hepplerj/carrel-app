"""Splitting one page of a multi-page item into its own item."""

import json

from conftest import make_image, make_item, make_page

from carrel import entities, jobs, library, versions

TEXT = "<!-- page 1 -->\n\nFirst article starts\n\n<!-- page 2 -->\n\nA different article\n\n<!-- page 3 -->\n\nFirst article ends\n"


def clipping(conn, tmp_path, pages=3):
    item_id = make_item(conn, title="Wetlands fight", doc_type="newspaper", date="1986-05-04",
                        publisher="Grand Forks Herald", page="9", collection="Newspapers.com", creator="AP")
    ids = [make_page(conn, item_id, make_image(tmp_path / f"p{n}.png")) for n in range(pages)]
    return item_id, ids


def test_split_text_moves_one_section_and_renumbers():
    assert versions.split_text(TEXT, 2, 3) == (
        "<!-- page 1 -->\n\nFirst article starts\n\n<!-- page 2 -->\n\nFirst article ends\n",
        "<!-- page 1 -->\n\nA different article\n")
    assert versions.split_text(TEXT, 1, 2) is None  # markers don't match the page count
    assert versions.split_text("No markers at all", 1, 2) is None


def test_split_page_moves_the_page_metadata_and_its_text(conn, tmp_path):
    item_id, (p1, p2, p3) = clipping(conn, tmp_path)
    versions.add_transcription(conn, item_id, TEXT, origin="gemini", reviewed=True,
                               page_models=["flash", "pro", "flash"], cost=0.01)
    entities.link(conn, item_id, "person", "Robert Wefald", "gemini", accepted=True)
    new_id = versions.split_page(conn, item_id, p2)

    new = library.item_row(conn, new_id)
    assert (new["title"], new["publisher"], new["date"], new["page"], new["collection"], new["doc_type"], new["creator"]) == \
        ("", "Grand Forks Herald", "1986-05-04", "9", "Newspapers.com", "newspaper", "")
    assert [r[0] for r in conn.execute("SELECT id FROM pages WHERE item_id=? ORDER BY position", (new_id,))] == [p2]
    assert [tuple(r) for r in conn.execute("SELECT id, position FROM pages WHERE item_id=? ORDER BY position", (item_id,))] == \
        [(p1, 1), (p3, 2)]
    moved, rest = versions.current_transcription(conn, new_id), versions.current_transcription(conn, item_id)
    assert moved["text"] == "<!-- page 1 -->\n\nA different article\n" and moved["reviewed"] == 1
    assert json.loads(moved["page_models"]) == ["pro"] and moved["cost"] is None
    assert "A different article" not in rest["text"] and json.loads(rest["page_models"]) == ["flash", "flash"]
    assert len(versions.transcription_history(conn, item_id)) == 2  # the combined text stays in history
    assert library.item_row(conn, item_id)["title"] == "Wetlands fight"
    assert entities.accepted_names(conn, item_id)["person"] == ["Robert Wefald"]
    assert entities.accepted_names(conn, new_id)["person"] == []


def test_split_untranscribed_and_unsplittable_text(conn, tmp_path):
    item_id, (p1, p2) = clipping(conn, tmp_path, pages=2)
    new_id = versions.split_page(conn, item_id, p1)
    assert versions.current_transcription(conn, new_id) is None
    other, (q1, q2) = clipping(conn, tmp_path / "b", pages=2)
    versions.add_transcription(conn, other, "Typed with no page markers", origin="user")
    new_id = versions.split_page(conn, other, q2)
    assert versions.current_transcription(conn, new_id) is None  # nothing guessed
    assert versions.current_transcription(conn, other)["text"] == "Typed with no page markers"


def test_split_route_guards_and_backup(conn, client, cfg, tmp_path):
    item_id, (p1, p2) = clipping(conn, tmp_path, pages=2)
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert "Split off as new item" in html and f'data-page-id="{p2}"' in html
    jobs.enqueue(conn, [item_id])
    assert client.post(f"/items/{item_id}/split", data={"page_id": p2}).status_code == 409
    conn.execute("DELETE FROM jobs")
    conn.commit()
    r = client.post(f"/items/{item_id}/split", data={"page_id": p2})
    new_id = conn.execute("SELECT max(id) FROM items").fetchone()[0]
    assert r.status_code == 303 and r.headers["Location"].endswith(f"/items/{new_id}")
    assert list(cfg.backup_dir.glob("carrel-*.db"))
    assert client.post(f"/items/{item_id}/split", data={"page_id": p1}).status_code == 400  # one page left
    assert "Split this page" not in client.get(f"/items/{item_id}").get_data(as_text=True)
