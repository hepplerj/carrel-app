"""Pages that can't be shown get a placeholder image, never an error."""

import os

from conftest import make_image, make_item, make_page

from carrel import cli, files, pages


def page_id(conn, tmp_path):
    return make_page(conn, make_item(conn), make_image(tmp_path / "p.png"))


def test_unreadable_file_gets_the_permissions_placeholder(conn, client, tmp_path, monkeypatch):
    pid = page_id(conn, tmp_path)
    def denied(*a, **k):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(pages, "thumbnail", denied)
    monkeypatch.setattr(pages, "render", denied)
    for url in (f"/thumb/{pid}", f"/page/{pid}/full"):
        r = client.get(url)
        assert r.status_code == 200 and r.mimetype == "image/svg+xml"
        assert b"can't read file" in r.data


def test_other_failures_get_a_placeholder_not_a_500(conn, client, tmp_path, monkeypatch):
    pid = page_id(conn, tmp_path)
    def broken(*a, **k):
        raise RuntimeError("cannot open broken document")
    monkeypatch.setattr(pages, "thumbnail", broken)
    monkeypatch.setattr(pages, "render", broken)
    for url in (f"/thumb/{pid}", f"/page/{pid}/full"):
        r = client.get(url)
        assert r.status_code == 200 and r.mimetype == "image/svg+xml"
        assert b"can't display this file" in r.data


def test_missing_file_still_says_not_found(conn, client, tmp_path):
    pid = make_page(conn, make_item(conn), tmp_path / "gone.png")
    assert b"file not found" in client.get(f"/thumb/{pid}").data


def test_readable_root(tmp_path, monkeypatch):
    make_image(tmp_path / "root" / "a.png")
    assert files.readable_root(tmp_path / "root")
    monkeypatch.setattr(files, "readable_file", lambda p: False)
    assert not files.readable_root(tmp_path / "root")
    monkeypatch.undo()
    def denied(path):
        raise PermissionError(1, "Operation not permitted", str(path))
    monkeypatch.setattr(os, "scandir", denied)
    assert not files.readable_root(tmp_path / "root")


def test_status_flags_unreadable_photo_roots(tmp_path, monkeypatch, capsys):
    home, root = tmp_path / "home", tmp_path / "root"
    home.mkdir()
    root.mkdir()
    (home / "config.toml").write_text(f'photo_roots = ["{root}"]\n')
    monkeypatch.setenv("CARREL_HOME", str(home))
    monkeypatch.setattr(files, "readable_root", lambda r: False)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "NOT READABLE" in out and "Privacy & Security" in out


def test_readable_file_only_opens(tmp_path, monkeypatch):
    f = make_image(tmp_path / "a.png")
    assert files.readable_file(f) and files.readable_file(tmp_path / "missing.png")
    real_open = open
    def no_read(path, mode="r", *a, **k):
        handle = real_open(path, mode, *a, **k)
        handle.read = lambda *x: (_ for _ in ()).throw(AssertionError("must not read"))
        return handle
    monkeypatch.setattr("builtins.open", no_read)
    assert files.readable_file(f)


def test_pdf_permission_error_wrapped_by_pymupdf_is_still_unreadable(conn, client, tmp_path, monkeypatch):
    pid = page_id(conn, tmp_path)
    def wrapped(*a, **k):
        raise RuntimeError("cannot open document")  # what PyMuPDF raises for a denied file
    monkeypatch.setattr(pages, "thumbnail", wrapped)
    monkeypatch.setattr(files, "readable_file", lambda p: False)
    assert b"can't read file" in client.get(f"/thumb/{pid}").data


def test_unknown_page_is_still_404(client):
    assert client.get("/thumb/99999").status_code == 404
    assert client.get("/page/99999/full").status_code == 404


def test_offloaded_file_that_fails_to_read_says_icloud_and_asks_for_it(conn, client, tmp_path, monkeypatch):
    pid = page_id(conn, tmp_path)
    def broken(*a, **k):
        raise OSError(11, "Resource deadlock avoided")
    monkeypatch.setattr(pages, "thumbnail", broken)
    monkeypatch.setattr(pages, "render", broken)
    asked = []
    monkeypatch.setattr(files, "dataless", lambda path: True)
    monkeypatch.setattr(files, "request_download", asked.append)
    for url in (f"/thumb/{pid}", f"/page/{pid}/full"):
        assert b"in iCloud" in client.get(url).data
    assert len(asked) == 2


def test_dataless_reads_the_flag(tmp_path):
    assert files.dataless(make_image(tmp_path / "local.png")) is False
    assert files.dataless(tmp_path / "nope.png") is False


def test_dataless_is_false_where_files_have_no_flags(monkeypatch):
    monkeypatch.setattr(files.os, "stat", lambda path: object())  # Linux: no st_flags
    assert files.dataless("scan.png") is False
