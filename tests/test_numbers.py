"""Spend and counts that add up, and importers that skip what they can't or shouldn't add."""

import pytest
from conftest import make_image, make_item
from test_jobs import StubProcessor, job_row, queued_item
from test_leads import fake_embed, notes_folder
from test_newspapers import folder_with
from test_obsidian import note, setup

from carrel import analysis, entities, jobs, leads, library, newspapers, obsidian, pages, places, topics, versions


def test_a_failed_job_keeps_what_it_spent_and_a_retry_adds_to_it(conn, client, monkeypatch):
    monkeypatch.setattr(pages, "to_part", lambda row: row["path"])
    item_id = queued_item(conn)

    class FailsAfterPages(StubProcessor):
        def transcribe(self, parts):
            super().transcribe(parts)
            raise RuntimeError("page 2: MAX_TOKENS")

    worker = jobs.Worker(None, lambda model: FailsAfterPages())
    worker.step(conn)
    job = job_row(conn, item_id)
    assert job["status"] == "failed" and job["cost"] == pytest.approx(0.002)
    assert "$0.0020" in client.get("/activity").get_data(as_text=True)  # this session's spend includes it
    jobs.retry(conn, job["id"])
    jobs.Worker(None, lambda model: StubProcessor()).step(conn)
    assert job_row(conn, item_id)["cost"] == pytest.approx(0.002 + 0.003)


def test_model_cards_count_a_run_once_however_often_it_is_reviewed(conn, client):
    item_id = make_item(conn)
    versions.add_transcription(conn, item_id, "<!-- page 1 -->\n\nA long enough paragraph of text here.\n",
                               origin="gemini", page_models=["gemini-3.8-flash"],
                               input_tokens=1000, output_tokens=300, cost=0.01)
    versions.mark_reviewed(conn, item_id)
    versions.mark_unreviewed(conn, item_id)
    assert conn.execute("SELECT count(*) FROM transcriptions WHERE origin='gemini'").fetchone()[0] == 3
    html = " ".join(client.get("/activity").get_data(as_text=True).split())
    assert "$0.01" in html and "$0.03" not in html


def test_from_year_alone_leaves_out_dates_that_are_not_years(conn):
    for date in ("1975", "1981-06-22", "c. 1975", "n.d.", "Summer 1981", ""):
        make_item(conn, date=date)
    rows, total = library.query_items(conn, year_from=1980)
    assert total == 1 and rows[0]["date"] == "1981-06-22"


def test_topics_leave_out_items_appended_to_another(conn):
    text = "<!-- page 1 -->\n\n" + "grazing permits allotment fees range cattle " * 20
    kept, gone = make_item(conn), make_item(conn)
    for item in (kept, gone):
        versions.add_transcription(conn, item, text, origin="user")
    conn.execute("UPDATE items SET extra=json_set(extra, '$.appended_to', ?) WHERE id=?", (kept, gone))
    conn.commit()
    assert {p["item"] for p in topics.passages(conn)} == {kept}


def test_context_finds_what_the_search_finds(conn):
    item_id = make_item(conn, date="1979-03-01")
    versions.add_transcription(conn, item_id, "They met in Cañon City to stop the land_grab at last.\n", origin="user")
    [doc] = analysis.term_context(conn, "Canon City", 1979)
    assert doc["hits"][0]["match"] == "Cañon City"
    [doc] = analysis.term_context(conn, "land grab", 1979)
    assert doc["hits"][0]["match"] == "land_grab"


def test_an_organization_that_wrote_the_document_has_no_line_to_itself(conn):
    item_id = make_item(conn, creator="Bureau of Land Management", date="1979-05-01")
    entities.suggest(conn, item_id, "organization", "Bureau of Land Management")
    conn.commit()
    net = analysis.comentions(conn, min_shared=1, orgs=True)
    assert all(link["source"] != link["target"] for link in net["links"])


def test_leads_embed_only_words_that_changed(tmp_path, conn):
    d = notes_folder(tmp_path)
    item_id = make_item(conn)
    versions.add_transcription(conn, item_id, "<!-- page 1 -->\n\n" + "grazing fees on the range " * 10, origin="gemini")
    assert leads.refresh(conn, d, fake_embed)["items_embedded"] == 1
    versions.mark_reviewed(conn, item_id)  # a new version, the same words
    sent = []
    again = leads.refresh(conn, d, lambda texts, task: sent.extend(texts) or fake_embed(texts, task))
    assert sent == [] and again["items_embedded"] == 0 and again["estimated_cost"] == 0
    latest = versions.current_transcription(conn, item_id)["id"]
    assert {r[0] for r in conn.execute("SELECT version_id FROM passage_vectors")} == {latest}


def test_newspapers_skip_a_late_continuation_and_a_file_under_two_names(conn, tmp_path):
    folder = folder_with(tmp_path, "The_Forum_1983_03_13_40.jpg")
    [first] = newspapers.plan(conn, folder).clippings
    newspapers.add(conn, first, "Newspapers")
    make_image(folder / "The_Forum_1983_03_13_40-2.jpg", color=(0, 90, 0))  # downloaded later
    twin = (folder / "Argus_1958_03_16_19.jpg")
    make_image(twin, color=(0, 0, 90))
    (folder / "Argus_1958_03_16_19 (1).jpg").write_bytes(twin.read_bytes())
    plan = newspapers.plan(conn, folder)
    assert sorted(c.status for c in plan.clippings) == ["duplicate", "new", "partly present"]
    assert "add the new page to that item by hand" in newspapers.report(plan)
    for c in plan.clippings:
        if c.status == "new":
            newspapers.add(conn, c, "Newspapers")  # no crash on the twin
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 2


def test_obsidian_skips_deleted_items_and_scans_it_cannot_show(tmp_path, conn):
    vault, index = setup(tmp_path)
    found = obsidian.plan(conn, vault, "Frank Barrett Papers", index)
    new = next(s for s in found if s.status == "new")
    conn.execute("INSERT INTO deleted_items (title, import_key, checksums) VALUES ('x', ?, '[]')", (new.key,))
    make_image(tmp_path / "photos" / "Frank Barrett Papers" / "IMG_2.png").rename(
        tmp_path / "photos" / "Frank Barrett Papers" / "IMG_2.tif")
    note(vault, "Memo on a tiff", "IMG_2.tif")
    from carrel import files
    found = obsidian.plan(conn, vault, "Frank Barrett Papers", files.build_index([tmp_path / "photos"]))
    status = {s.note.stem: s.status for s in found}
    assert status[new.note.stem] == "deleted" and status["Memo on a tiff"] == "unsupported files"
    text = obsidian.report(found, "Frank Barrett Papers")
    assert "1 deleted in Carrel" in text and "can't import: Memo on a tiff: IMG_2.tif" in text


def test_places_report_with_nothing_tagged():
    assert "No place names" in places.report([])
