"""Deletes that keep a copy, highlights that follow their text, and guards that were missing."""

import pytest
from conftest import make_highlight, make_image, make_item, make_page
from test_jobs import METADATA, StubProcessor, job_row, queued_item

from carrel import entities, jobs, pages, versions

TEXT = ("<!-- page 1 -->\n\nThe fee increase will ruin every cattle rancher in the county.\n\n"
        "<!-- page 2 -->\n\nA different article about the wetlands drainage program.\n")


def letter(conn, tmp_path, pages=2, text=TEXT):
    item_id = make_item(conn, title="Rancher letter")
    ids = [make_page(conn, item_id, make_image(tmp_path / f"{item_id}-{n}.png")) for n in range(pages)]
    versions.add_transcription(conn, item_id, text, origin="gemini", page_models=["flash"] * pages)
    return item_id, ids


def themes_of(conn, item_id):
    return [(h["theme"], h["page"]) for h in conn.execute(
        "SELECT theme, page FROM highlights WHERE item_id=? ORDER BY id", (item_id,))]


def test_removing_a_tag_keeps_a_code_with_a_memo(conn):
    item_id = make_item(conn)
    entities.link(conn, item_id, "theme", "fees", "user", accepted=True)
    entities.link(conn, item_id, "theme", "passing", "user", accepted=True)
    fees, passing = (entities.find(conn, "theme", n)["id"] for n in ("fees", "passing"))
    conn.execute("UPDATE entities SET memo='Why fees matter.' WHERE id=?", (fees,))
    entities.reject(conn, item_id, fees)
    entities.reject(conn, item_id, passing)
    assert entities.find(conn, "theme", "fees")["memo"] == "Why fees matter."
    assert entities.find(conn, "theme", "passing") is None  # nothing to keep


def test_a_blank_rename_is_refused(conn):
    item_id = make_item(conn)
    entities.link(conn, item_id, "theme", "fees", "user", accepted=True)
    with pytest.raises(ValueError):
        entities.rename(conn, entities.find(conn, "theme", "fees")["id"], "   ")
    assert entities.find(conn, "theme", "fees")


def test_a_metadata_failure_keeps_the_transcription(conn, monkeypatch):
    monkeypatch.setattr(pages, "to_part", lambda row: row["path"])
    item_id = queued_item(conn, title="")

    class NoMetadata(StubProcessor):
        def extract_metadata(self, text):
            raise RuntimeError("RECITATION")

    jobs.Worker(None, lambda model: NoMetadata()).step(conn)
    job = job_row(conn, item_id)
    assert job["status"] == "done" and "metadata not extracted: RECITATION" in job["error"]
    assert job["cost"] == pytest.approx(0.002)
    assert versions.current_transcription(conn, item_id)["text"].endswith("Dear Mandy:")
    assert conn.execute("SELECT title FROM items WHERE id=?", (item_id,)).fetchone()[0] == ""
    assert METADATA["title"]  # the fields are simply left for a later run


def test_append_takes_the_highlights_along(conn, tmp_path):
    source, _ = letter(conn, tmp_path)
    target, _ = letter(conn, tmp_path, text=TEXT.replace("cattle", "sheep"))
    block = make_highlight(conn, source, "fees", "ruin every cattle rancher", page=1)
    versions.append_item(conn, source, target)
    assert themes_of(conn, source) == [] and themes_of(conn, target) == [("fees", 3)]
    assert f"^{block}" in versions.current_transcription(conn, target)["text"]


def test_split_takes_the_pages_highlights_along(conn, tmp_path):
    item_id, (p1, p2) = letter(conn, tmp_path)
    block = make_highlight(conn, item_id, "fees", "ruin every cattle rancher", page=1)
    make_highlight(conn, item_id, "wetlands", "the wetlands drainage program", page=2)
    new_id = versions.split_page(conn, item_id, p1)
    assert themes_of(conn, new_id) == [("fees", 1)] and themes_of(conn, item_id) == [("wetlands", 1)]
    assert entities.accepted_names(conn, new_id)["theme"] == ["fees"]
    assert f"^{block}" in versions.current_transcription(conn, new_id)["text"]


def test_guards_while_a_job_is_busy(conn, client):
    item_id = make_item(conn, title="Busy letter")
    conn.execute("INSERT INTO jobs (item_id) VALUES (?)", (item_id,))
    conn.commit()
    idle = make_item(conn)
    client.post("/bulk", data={"item_id": [item_id, idle], "action": "no-transcribe"})
    assert [r[0] for r in conn.execute("SELECT no_transcribe FROM items WHERE id IN (?, ?) ORDER BY id",
                                       (item_id, idle))] == [0, 1]


def test_relink_backs_up_first(conn, client, cfg):
    client.post("/relink")
    assert list(cfg.backup_dir.glob("carrel-*.db"))
