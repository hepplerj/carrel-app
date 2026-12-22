"""Sortable library columns and lists."""

from conftest import make_item

from carrel import library


def titles(rows):
    return [r["title"] for r in rows]


def test_sort_by_date_and_creator_with_blanks_last(conn, client):
    make_item(conn, title="B", date="1981-03", creator="watt")
    make_item(conn, title="A", date="", creator="Andrus")
    make_item(conn, title="C", date="1979-12-26", creator="")
    make_item(conn, title="D", date="Summer 1981", creator="zz")
    assert titles(library.query_items(conn, sort="date")[0]) == ["C", "B", "A", "D"]
    assert titles(library.query_items(conn, sort="-date")[0]) == ["B", "C", "D", "A"]  # non-year dates after real ones
    assert titles(library.query_items(conn, sort="creator")[0]) == ["A", "B", "D", "C"]  # case-insensitive, blanks last
    assert library.order_by("bogus") == library.order_by("") == library.order_by("date")  # oldest first by default
    html = client.get("/?sort=date").get_data(as_text=True)
    assert 'href="/?sort=-date"' in html and "Date ↑" in html
    assert 'href="/?sort=title"' in html


def test_neighbors_follow_the_sort(conn):
    b = make_item(conn, title="B", date="1981")
    a = make_item(conn, title="A", date="1990")
    assert library.neighbors(conn, b, sort="-date")[:3] == (a, None, 2)


def test_lists_bulk_add_sidebar_filter_and_item_page(conn, client):
    a, b, c = (make_item(conn, title=t) for t in ("Alpha", "Beta", "Gamma"))
    client.post("/bulk", data={"action": "list", "list_name": "Chapter 2", "item_id": [str(a), str(b)]})
    assert [tuple(r) for r in library.lists(conn)] == [("Chapter 2", 2)]
    # In the sidebar the count is of what the link shows: within the other filters (another list aside).
    conn.execute("UPDATE items SET doc_type='memo' WHERE id=?", (a,))
    conn.commit()
    assert [tuple(r) for r in library.lists(conn, doc_type="memo", list="Chapter 9")] == [("Chapter 2", 1)]
    assert [tuple(r) for r in library.lists(conn, doc_type="report")] == [("Chapter 2", 0)]
    html = client.get("/").get_data(as_text=True)
    assert 'href="/?list=Chapter+2"' in html
    assert titles(library.query_items(conn, list="Chapter 2")[0]) == ["Alpha", "Beta"]
    client.post(f"/items/{c}/lists", data={"name": "Chapter 2"})
    assert library.item_lists(conn, c) == ["Chapter 2"]
    assert 'aria-label="Remove from Chapter 2"' in client.get(f"/items/{c}").get_data(as_text=True)
    for i in (a, b, c):
        client.post(f"/items/{i}/lists", data={"name": "Chapter 2", "remove": "1"})
    assert library.lists(conn) == []  # an emptied list disappears
    assert "Type a list name" in client.post("/bulk", data={"action": "list", "item_id": [str(a)]}).get_data(as_text=True)


def test_list_and_sort_survive_filtering_and_review(conn, client):
    a = make_item(conn, title="Alpha")
    client.post("/bulk", data={"action": "list", "list_name": "Cattle", "item_id": [str(a)]})
    html = client.get("/?list=Cattle&sort=-title").get_data(as_text=True)
    assert '<input type="hidden" name="list" value="Cattle">' in html
    assert '<input type="hidden" name="sort" value="-title">' in html
    assert f'/items/{a}?list=Cattle&amp;sort=-title' in html  # item links carry them


def test_recent_views_filter_count_and_order_newest_first(conn, client):
    old = make_item(conn, title="Old import")
    a = make_item(conn, title="New A")
    b = make_item(conn, title="New B")
    conn.execute("UPDATE items SET created_at=datetime('now', '-30 days') WHERE id=?", (old,))
    conn.execute("UPDATE items SET created_at=datetime('now', '-2 days') WHERE id=?", (a,))
    conn.execute("UPDATE items SET created_at=datetime('now', '-1 days') WHERE id=?", (b,))
    for item_id, origin, age in ((old, "gemini", "-1 days"), (a, "gemini", "-20 days"), (b, "user", "-1 days")):
        conn.execute("INSERT INTO transcriptions (item_id, text, origin, created_at) VALUES (?, 't', ?, datetime('now', ?))",
                     (item_id, origin, age))
    conn.commit()
    assert titles(library.query_items(conn, recent="added")[0]) == ["New B", "New A"]  # newest first
    assert titles(library.query_items(conn, recent="transcribed")[0]) == ["Old import"]  # Gemini runs only
    assert titles(library.query_items(conn, recent="added", sort="title")[0]) == ["New A", "New B"]  # a sort wins
    assert library.recent_counts(conn) == {"added": 2, "transcribed": 1}
    assert library.recent_counts(conn, list="none", recent="transcribed") == {"added": 0, "transcribed": 0}  # inside the filters
    assert library.neighbors(conn, b, recent="added")[:3] == (None, a, 1)
    html = client.get("/?recent=added").get_data(as_text=True)
    assert "Last 7 days" in html and '<input type="hidden" name="recent" value="added">' in html
    assert f'/items/{b}?recent=added' in html
