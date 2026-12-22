import io

from conftest import make_image, make_item, make_page
from PIL import Image

from carrel import jobs, library, pages, versions


def newspaper(conn, tmp_path, page="4"):
    item_id = make_item(conn, title="", doc_type="newspaper", date="1983-04-02",
                        publisher="The Jamestown Sun", collection="Newspapers", page=page)
    conn.execute("INSERT INTO tags VALUES (?, 'grazing')", (item_id,))
    image = make_image(tmp_path / f"sun-{page}.png", size=(400, 300))
    im = Image.open(image)
    im.paste((255, 0, 0), (20, 30, 120, 80))  # the "article"
    im.save(image)
    return item_id, make_page(conn, item_id, image)


def cut(client, page_id, **form):
    return client.post(f"/pages/{page_id}/regions", data={"x": 20, "y": 30, "w": 100, "h": 50, **form})


def pages_of(conn, item_id):
    return conn.execute("SELECT * FROM pages WHERE item_id=? ORDER BY position", (item_id,)).fetchall()


def test_cut_makes_article_and_archives_the_page(conn, client, tmp_path):
    item_id, page_id = newspaper(conn, tmp_path)
    r = cut(client, page_id, page=1)
    assert r.status_code == 303 and r.location.endswith(f"/items/{item_id}?page=1")
    article = conn.execute("SELECT * FROM items WHERE id != ?", (item_id,)).fetchone()
    assert (article["title"], article["date"], article["publisher"], article["page"]) == \
        ("", "1983-04-02", "The Jamestown Sun", "4")
    assert conn.execute("SELECT tag FROM tags WHERE item_id=?", (article["id"],)).fetchone()[0] == "grazing"
    [piece] = pages_of(conn, article["id"])
    assert (piece["crop_x"], piece["crop_y"], piece["crop_w"], piece["crop_h"]) == (20, 30, 100, 50)
    assert piece["source_page_id"] == page_id
    # What a transcription job sends is the region only.
    im = pages.render(piece)
    assert im.size == (100, 50) and im.getpixel((50, 25)) == (255, 0, 0)

    ids = [r["id"] for r in library.query_items(conn)[0]]
    assert ids == [article["id"]]
    assert [r["id"] for r in library.query_items(conn, status="archived")[0]] == [item_id]
    assert library.untranscribed_in(conn) == [article["id"]]
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert "Archived: cut into 1 article" in html
    assert f'Region saved to article <a href="/items/{article['id']}">{article['id']}</a>.' in html


def test_continuation_from_another_page_joins_the_article(conn, client, tmp_path):
    _, first = newspaper(conn, tmp_path, page="1")
    other_id, second = newspaper(conn, tmp_path, page="12")
    cut(client, first)
    article_id = conn.execute("SELECT item_id FROM pages WHERE source_page_id=?", (first,)).fetchone()[0]
    assert f'value="{article_id}"' in client.get(f"/items/{other_id}").get_data(as_text=True)
    cut(client, second, article=article_id)
    assert [p["source_page_id"] for p in pages_of(conn, article_id)] == [first, second]


def test_adjust_and_remove(conn, client, tmp_path):
    _, page_id = newspaper(conn, tmp_path)
    cut(client, page_id)
    piece = conn.execute("SELECT * FROM pages WHERE source_page_id=?", (page_id,)).fetchone()
    thumb = tmp_path / "thumbs" / f"{piece['id']}-240.jpg"
    client.get(f"/thumb/{piece['id']}")
    assert thumb.exists()
    assert client.post(f"/pages/{piece['id']}/region", data={"x": 0, "y": 0, "w": 50, "h": 40}).status_code == 303
    assert conn.execute("SELECT crop_w, crop_h FROM pages WHERE id=?", (piece["id"],)).fetchone()[:] == (50, 40)
    assert not thumb.exists()

    jobs.enqueue(conn, [piece["item_id"]])
    assert client.post(f"/pages/{piece['id']}/region/delete").status_code == 409
    conn.execute("UPDATE jobs SET status='done'")
    conn.commit()
    assert client.post(f"/pages/{piece['id']}/region/delete").status_code == 303
    assert conn.execute("SELECT 1 FROM items WHERE id=?", (piece["item_id"],)).fetchone() is None
    assert library.query_items(conn, status="archived")[1] == 0


def test_reviewed_article_keeps_its_region(conn, client, tmp_path):
    _, page_id = newspaper(conn, tmp_path)
    cut(client, page_id)
    piece = conn.execute("SELECT * FROM pages WHERE source_page_id=?", (page_id,)).fetchone()
    versions.add_transcription(conn, piece["item_id"], "text", origin="user")
    versions.mark_reviewed(conn, piece["item_id"])
    assert client.post(f"/pages/{piece['id']}/region/delete").status_code == 409


def test_bad_regions_refused(conn, client, tmp_path):
    item_id, page_id = newspaper(conn, tmp_path)
    assert cut(client, page_id, w=5).status_code == 400
    assert cut(client, page_id, x="abc").status_code == 400
    cropped = make_page(conn, item_id, tmp_path / "sun-4.png", crop_x=0, crop_y=0, crop_w=50, crop_h=50)
    assert cut(client, cropped).status_code == 400  # a Tropy selection, not a whole page
    assert client.post(f"/pages/{cropped}/region", data={"x": 0, "y": 0, "w": 50, "h": 50}).status_code == 400
    assert cut(client, page_id, article=9999).status_code == 404
    r = client.post(f"/pages/{page_id}/regions", data={"x": 1, "y": 1, "w": 20, "h": 20},
                    headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403


def test_whole_page_ignores_crop(conn, client, tmp_path):
    item_id, _ = newspaper(conn, tmp_path)
    cropped = make_page(conn, item_id, tmp_path / "sun-4.png", crop_x=0, crop_y=0, crop_w=50, crop_h=50, angle=90)
    size = lambda url: Image.open(io.BytesIO(client.get(url).get_data())).size
    assert size(f"/page/{cropped}/full") == (50, 50)
    assert size(f"/page/{cropped}/full?whole=1") == (400, 300)
