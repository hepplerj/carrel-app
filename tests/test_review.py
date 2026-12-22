"""Review mode, fallback titles, j/k links and select-all."""

from conftest import make_image, make_item, make_page

from carrel import jobs, library, versions


def transcribed(conn, tmp_path, title, text="<!-- page 1 -->\n\nDear Mandy:"):
    item_id = make_item(conn, title=title, collection="X")
    make_page(conn, item_id, make_image(tmp_path / f"{title}.png"))
    versions.add_transcription(conn, item_id, text, origin="gemini")
    return item_id


def test_display_title_falls_back_to_publisher_date_page(conn):
    def row(title, publisher="The Forum", date="1983-03-13", page="40"):
        return conn.execute("SELECT ? AS title, ? AS publisher, ? AS date, ? AS page",
                            (title, publisher, date, page)).fetchone()
    assert library.display_title(row("")) == "The Forum, 1983-03-13, p. 40"
    assert library.display_title(row("Wefald sees value")) == "Wefald sees value"
    assert library.display_title(row("", "", "", "")) == "Untitled"
    assert library.display_title(conn.execute("SELECT '' AS title").fetchone()) == "Untitled"  # job rows etc.


def test_untitled_newspaper_shows_its_fallback_title(conn, client):
    make_item(conn, title="", publisher="The Forum", date="1983-03-13", page="40", collection="Newspapers.com")
    assert "The Forum, 1983-03-13, p. 40" in client.get("/").get_data(as_text=True)


def test_review_marks_reviewed_saves_edits_and_moves_through_the_filter(conn, client, tmp_path):
    a, b = transcribed(conn, tmp_path, "A letter"), transcribed(conn, tmp_path, "B letter")
    html = client.get(f"/items/{a}/review?status=unreviewed").get_data(as_text=True)
    assert 'name="text"' in html and "Mark reviewed &amp; next" in html and 'data-key="j"' in html
    assert "beforeunload" in html  # leaving with an edit or a held code asks first
    r = client.post(f"/items/{a}/review-next",
                    data={"text": "<!-- page 1 -->\r\n\r\nDear Mandy,", "action": "next", "status": "unreviewed"})
    assert r.status_code == 303 and r.headers["Location"].endswith(f"/items/{b}/review?status=unreviewed")
    current = versions.current_transcription(conn, a)
    assert current["reviewed"] == 1 and current["text"] == "<!-- page 1 -->\n\nDear Mandy,"
    # The last item in the list goes back to the library.
    r = client.post(f"/items/{b}/review-next", data={"action": "next", "status": "unreviewed"})
    assert r.headers["Location"].endswith("/?status=unreviewed")
    assert versions.current_transcription(conn, b)["reviewed"] == 1


def test_review_save_stays_and_busy_items_are_locked(conn, client, tmp_path):
    a = transcribed(conn, tmp_path, "A letter")
    r = client.post(f"/items/{a}/review-next", data={"text": "edited", "action": "save"})
    assert r.headers["Location"].endswith(f"/items/{a}/review")
    assert versions.current_transcription(conn, a)["reviewed"] == 0
    jobs.enqueue(conn, [a])
    assert client.post(f"/items/{a}/review-next", data={"action": "next"}).status_code == 409


def test_library_has_select_all_and_review_entry(conn, client, tmp_path):
    a = transcribed(conn, tmp_path, "A letter")
    html = client.get("/?status=unreviewed").get_data(as_text=True)
    assert 'aria-label="Select all on this page"' in html
    assert f'href="/items/{a}/review?status=unreviewed"' in html
    item_html = client.get(f"/items/{a}?status=unreviewed").get_data(as_text=True)
    assert "Review mode" in item_html
