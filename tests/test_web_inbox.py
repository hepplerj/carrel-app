import dataclasses

import pytest
from conftest import make_image

from carrel import web


@pytest.fixture
def root(tmp_path):
    return tmp_path / "photos"


@pytest.fixture
def inbox_client(cfg, conn, root):
    app = web.create_app(dataclasses.replace(cfg, photo_roots=(root,)))
    app.config["TESTING"] = True
    return app.test_client()


def test_inbox_browses_one_level_then_shows_the_table(inbox_client, root):
    img = make_image(root / "AHC/Barrett Papers/Box 5/Folder 4/IMG_1.jpeg")
    html = inbox_client.get("/inbox").get_data(as_text=True)
    assert "AHC / Barrett Papers / Box 5 / Folder 4" in html  # the backlog: folders with new scans
    html = inbox_client.get("/inbox?folder=AHC/Barrett Papers").get_data(as_text=True)
    assert "Box 5" in html and "data-path" not in html
    html = inbox_client.get("/inbox?folder=AHC/Barrett Papers/Box 5/Folder 4").get_data(as_text=True)
    assert f'data-path="{img.resolve()}"' in html and 'data-archive="AHC"' in html and 'data-box="5"' in html


def test_inbox_pasted_path_opens_its_folder(inbox_client, root, tmp_path):
    make_image(root / "A/C/IMG_1.jpeg")
    resp = inbox_client.get("/inbox", query_string={"path": f"{root}/A/C"})
    assert resp.status_code == 303 and resp.location.endswith("/inbox?folder=A/C")
    resp = inbox_client.get("/inbox", query_string={"path": str(tmp_path)}, follow_redirects=True)
    assert "isn&#39;t a folder under the photo folders" in resp.get_data(as_text=True)


def test_inbox_lists_recent_imports(inbox_client, root):
    img = make_image(root / "A/C/IMG_1.jpeg")
    inbox_client.post("/inbox/import", json={"one_item": True, "rows": [
        {"path": str(img), "angle": 0, "fields": {"archive": "Archive A", "collection": "Coll C"}}]})
    html = inbox_client.get("/inbox").get_data(as_text=True)
    assert "Recently imported" in html and "Coll C" in html and "?folder=A/C" in html
    assert "<td class=\"num\">1</td>" in html


def test_inbox_thumb_refuses_outside_roots(inbox_client, root, tmp_path):
    outside = make_image(tmp_path / "x.png")
    inside = make_image(root / "A/C/IMG_1.jpeg")
    assert inbox_client.get("/inbox/thumb", query_string={"path": str(outside)}).status_code == 404
    assert inbox_client.get("/inbox/thumb", query_string={"path": f"{root}/../x.png"}).status_code == 404
    resp = inbox_client.get("/inbox/thumb", query_string={"path": str(inside)})
    assert resp.status_code == 200 and resp.mimetype == "image/jpeg"


def test_inbox_import_creates_item_and_backs_up(inbox_client, root, cfg, ocr_calls):
    img = make_image(root / "A/C/IMG_1.jpeg")
    resp = inbox_client.post("/inbox/import", json={"one_item": True, "rows": [
        {"path": str(img), "angle": 0, "fields": {"archive": "A", "collection": "C"}}]})
    assert resp.status_code == 200
    item = resp.get_json()["items"][0]
    assert item["url"] == f"/items/{item['id']}"
    assert any(cfg.backup_dir.iterdir())
    assert ocr_calls == [[item["id"]]]  # read for search in the background
    assert str(img.resolve()) not in inbox_client.get("/inbox?folder=A/C").get_data(as_text=True)


def test_inbox_import_refused_is_400_json(inbox_client, root):
    img = make_image(root / "A/C/IMG_1.jpeg")
    resp = inbox_client.post("/inbox/import", json={"one_item": True, "rows": [
        {"path": str(img), "angle": 0, "fields": {"archive": "A", "collection": ""}}]})
    assert resp.status_code == 400 and "archive and collection" in resp.get_json()["error"]


def test_inbox_import_cross_site_is_403(inbox_client, root):
    img = make_image(root / "A/C/IMG_1.jpeg")
    resp = inbox_client.post("/inbox/import", headers={"Origin": "http://evil.example"}, json={
        "one_item": True, "rows": [{"path": str(img), "angle": 0, "fields": {"archive": "A", "collection": "C"}}]})
    assert resp.status_code == 403


def test_choose_in_finder_opens_the_picked_folder(inbox_client, root, monkeypatch):
    from carrel import inbox
    make_image(root / "A/C/IMG_1.jpeg")
    asked = []
    monkeypatch.setattr(inbox, "choose_folder", lambda start: asked.append(start) or f"{root}/A/C/")
    resp = inbox_client.post("/inbox/choose")
    assert resp.status_code == 303 and resp.location.endswith("/inbox?folder=A/C")
    assert asked == [root.resolve()]
    monkeypatch.setattr(inbox, "choose_folder", lambda start: None)  # cancelled
    resp = inbox_client.post("/inbox/choose")
    assert resp.status_code == 303 and resp.location.endswith("/inbox")
    assert inbox_client.get("/inbox/choose").status_code == 405


def test_choose_folder_runs_the_macos_picker(monkeypatch, tmp_path):
    import subprocess

    from carrel import inbox
    calls = []

    def fake(args, **kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="/x/A/C/\n", stderr="")
    monkeypatch.setattr(subprocess, "run", fake)
    assert inbox.choose_folder(tmp_path) == "/x/A/C/"
    assert calls[0][0] == "osascript" and str(tmp_path) in " ".join(calls[0])
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 1, "", "User canceled. (-128)"))
    assert inbox.choose_folder(tmp_path) is None


def test_backlog_counts_each_folder_and_skips_hide_it(inbox_client, conn, root):
    from conftest import make_item, make_page
    old = make_image(root / "A/C/Box 1/IMG_1.jpeg", color="red")
    make_image(root / "A/C/Box 1/IMG_2.jpeg", color="green")
    sent = make_image(root / "A/C/Box 2/IMG_3.jpeg", color="blue")
    make_image(root / "A/D/IMG_4.jpeg", color="white")
    make_image(root / ".hidden/IMG_5.jpeg")
    make_page(conn, make_item(conn), str(old))
    noted = make_item(conn)
    make_page(conn, noted, str(sent))
    conn.execute("UPDATE items SET vault_filename='n.md' WHERE id=?", (noted,))
    conn.commit()
    from carrel import inbox
    b = inbox.backlog(conn, [root])
    assert [(r["folder"], r["scans"], r["in_carrel"], r["noted"], r["new"]) for r in b["folders"]] == [
        ("A/C/Box 1", 2, 1, 0, 1), ("A/C/Box 2", 1, 1, 1, 0), ("A/D", 1, 0, 0, 1)]
    assert (b["scans"], b["in_carrel"], b["noted"], b["new"]) == (4, 2, 1, 2)
    html = inbox_client.get("/inbox").get_data(as_text=True)
    assert "A / C / Box 1" in html and "A / C / Box 2" not in html  # nothing new there
    inbox_client.post("/inbox/skip", data={"folder": "A/C"})
    inbox_client.post("/inbox/skip", data={"folder": "../elsewhere"})  # not a photo folder: ignored
    b = inbox.backlog(conn, [root])
    assert [r["folder"] for r in b["folders"]] == ["A/D"] and b["skips"] == [{"folder": "A/C", "new": 1}]
    html = inbox_client.get("/inbox").get_data(as_text=True)
    assert "Skipped (1)" in html and "A / C / Box 1" not in html
    inbox_client.post("/inbox/skip", data={"folder": "A/C", "undo": "1"})
    assert len(inbox.backlog(conn, [root])["folders"]) == 3
