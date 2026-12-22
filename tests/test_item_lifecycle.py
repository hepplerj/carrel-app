"""Items that stay but are never transcribed, and deleting items."""

from conftest import make_image, make_item, make_page

from carrel import jobs, library, newspapers, versions


def test_no_transcribe_keeps_items_out_of_every_queue_path(conn, client, tmp_path):
    keep, skip = make_item(conn, title="Letter"), make_item(conn, title="Bulletin 12")
    for i in (keep, skip):
        make_page(conn, i, make_image(tmp_path / f"{i}.png"))
    client.post(f"/items/{skip}/no-transcribe", data={"value": "1"})
    assert library.status_label(library.item_row(conn, skip)) == "not transcribing"
    assert jobs.enqueue(conn, [skip]) == 0  # the shared enqueue refuses it
    client.post(f"/items/{skip}/retranscribe", data={"confirm": "1"})
    assert library.untranscribed_in(conn) == [keep]
    assert [r["id"] for r in library.query_items(conn, status="not transcribing")[0]] == [skip]
    assert "disabled title=\"Set to not transcribe\"" in client.get(f"/items/{skip}").get_data(as_text=True)
    assert not jobs.busy(conn, skip)
    client.post(f"/items/{skip}/no-transcribe", data={"value": "0"})  # undo
    assert jobs.enqueue(conn, [skip]) == 1


def test_delete_removes_item_and_its_history_but_not_files(conn, client, cfg, tmp_path):
    image = make_image(tmp_path / "scan.png")
    item_id = make_item(conn, title="Duplicate scan")
    make_page(conn, item_id, image, checksum="abc123")
    versions.add_transcription(conn, item_id, "text", origin="user")
    versions.save_notes(conn, item_id, "a note")
    response = client.post(f"/items/{item_id}/delete")
    assert response.status_code == 303
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 0
    for table in ("pages", "transcriptions", "notes", "search"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table
    assert image.exists()  # files on disk are never touched
    assert list(cfg.backup_dir.glob("carrel-*.db"))  # backed up first
    title, checksums = conn.execute("SELECT title, checksums FROM deleted_items").fetchone()
    assert (title, checksums) == ("Duplicate scan", '["abc123"]')


def test_delete_refused_while_a_job_is_queued(conn, client, tmp_path):
    item_id = make_item(conn)
    make_page(conn, item_id, make_image(tmp_path / "p.png"))
    jobs.enqueue(conn, [item_id])
    assert client.post(f"/items/{item_id}/delete").status_code == 409
    assert library.item_row(conn, item_id) is not None


def test_deleted_newspaper_files_are_not_reimported(conn, client, tmp_path):
    folder = tmp_path / "import-newspaper"
    make_image(folder / "The_Forum_1983_03_13_40.jpg")
    [clipping] = newspapers.plan(conn, folder).clippings
    item_id = newspapers.add(conn, clipping, "Newspapers.com")
    client.post(f"/items/{item_id}/delete")
    [clipping] = newspapers.plan(conn, folder).clippings
    assert clipping.status == "deleted" and "deleted in Carrel" in newspapers.report(newspapers.plan(conn, folder))
