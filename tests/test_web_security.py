from conftest import make_item


def test_cross_site_posts_are_rejected(conn, client):
    item_id = make_item(conn)
    data = {"action": "transcribe", "item_id": [str(item_id)]}
    assert client.post("/bulk", data=data, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/bulk", data=data, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    r = client.post("/bulk", data=data, headers={"Origin": "http://localhost"}, base_url="http://localhost")
    assert r.status_code != 403
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1


def test_unknown_host_is_rejected(client):
    assert client.get("/", base_url="http://evil.example").status_code == 400
    assert client.get("/", base_url="http://localhost:5055").status_code == 200
