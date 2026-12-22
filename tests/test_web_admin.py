import io
import json
import re

import pytest
from conftest import make_image, make_item

from carrel import entities, jobs, vault, versions, web


@pytest.fixture
def worker_client(cfg, conn):
    worker = jobs.Worker(cfg.db_path)  # never started; the test drives it
    app = web.create_app(cfg, worker)
    app.config["TESTING"] = True
    return app.test_client(), worker


def test_activity_lists_failures_and_retries(conn, client):
    item_id = make_item(conn, title="For the Record")
    jobs.enqueue(conn, [item_id])
    conn.execute("UPDATE jobs SET status='failed', error='page 1: RECITATION from gemini-3.1-pro-preview'")
    conn.commit()
    html = client.get("/activity").get_data(as_text=True)
    assert "For the Record" in html and "Gemini declined page 1: the text matched published material" in html
    assert '<option value="claude-sonnet-5-5" selected>' in html  # Gemini won't get past it again
    assert '<details class="failed" id="failed">' in html and "Failed (1)" in html  # folded away by default
    assert "1 item failed" in html and "1</span> recitation blocks" in html  # the banner, sorted by why
    assert 'name="model" value="claude-sonnet-5-5"' in html and "Retry 1 with Claude…" in html
    assert 'href="/?status=failed"' in html
    job_id = conn.execute("SELECT id FROM jobs").fetchone()[0]
    client.post(f"/jobs/{job_id}/retry")
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "queued"


def test_session_cost(conn, client):
    item_id = make_item(conn)
    jobs.enqueue(conn, [item_id])
    conn.execute("UPDATE jobs SET status='done', cost=0.0123, finished_at=datetime('now', '+1 minute')")
    conn.execute("INSERT INTO jobs (item_id, status, cost, finished_at) VALUES (?, 'done', 2.5, '2026-01-01')", (item_id,))
    conn.commit()
    html = client.get("/activity").get_data(as_text=True)
    assert 'this session <strong class="num">$0.0123</strong>' in html and 'all time <strong class="num">$2.51</strong>' in html


def test_paused_banner_everywhere_and_resume(worker_client):
    client, worker = worker_client
    worker.paused_reason = "3 jobs in a row failed with API errors"
    assert "3 jobs in a row failed with API errors" in client.get("/").get_data(as_text=True)
    client.post("/activity/resume")
    assert worker.paused_reason is None


def test_resolve_conflicts_in_bulk(conn, client, cfg):
    kw = dict(port=cfg.port, project=cfg.project)
    ids, paths = [], []
    for n in range(4):
        item_id = make_item(conn, title=f"Conflicted {n}")
        versions.add_transcription(conn, item_id, f"Original {n}.", origin="user")
        path = vault.send(conn, item_id, cfg.vault_dir, **kw)
        path.write_text(path.read_text().replace(f"Original {n}.", f"Edited {n}."))
        assert not vault.sync_safely(conn, item_id, cfg.vault_dir, **kw)
        ids.append(item_id)
        paths.append(path)
    html = client.get("/upkeep").get_data(as_text=True)
    assert "Select all vault" in html and f'name="choice-{ids[0]}"' in html
    jobs.enqueue(conn, [ids[3]])
    before = len(list(cfg.backup_dir.glob("carrel-*.db")))
    r = client.post("/upkeep/conflicts", data={f"choice-{ids[0]}": "keep-vault", f"choice-{ids[1]}": "overwrite",
                                                f"choice-{ids[3]}": "keep-vault"}, follow_redirects=True)
    body = r.get_data(as_text=True)
    assert "Resolved 2 conflicts." in body and "1 skipped" in body
    assert len(list(cfg.backup_dir.glob("carrel-*.db"))) == before + 1
    assert versions.current_transcription(conn, ids[0])["text"] == "Edited 0."
    assert "Original 1." in paths[1].read_text() and "Edited 1." not in paths[1].read_text()
    flags = dict(conn.execute("SELECT id, vault_conflict FROM items"))
    assert [flags[i] for i in ids] == [0, 0, 1, 1]  # unpicked and busy stay listed
    assert "Nothing chosen" in client.post("/upkeep/conflicts", data={}, follow_redirects=True).get_data(as_text=True)


def test_import_upload(conn, client, cfg, tmp_path):
    image = make_image(tmp_path / "scans" / "IMG_1.png")
    export = {"@graph": [{"@type": "Item", "title": "Uploaded item", "photo": [
        {"path": str(image), "checksum": "c1", "mimetype": "image/png", "page": 0,
         "width": 400, "height": 300, "angle": 0}]}]}
    response = client.post(
        "/import", data={"export": (io.BytesIO(json.dumps(export).encode()), "export.json")},
        content_type="multipart/form-data", follow_redirects=True)
    assert "Imported 1 new items" in response.get_data(as_text=True)
    assert conn.execute("SELECT title FROM items").fetchone()[0] == "Uploaded item"
    assert list(cfg.backup_dir.glob("carrel-*.db"))  # backed up before importing


def test_entities_merge_rename_delete(conn, client):
    a, b = make_item(conn), make_item(conn)
    arney = entities.link(conn, a, "person", "Mandy Arney", "tropy", accepted=True)
    arnie = entities.link(conn, b, "person", "Mandy Arnie", "gemini", accepted=True)
    html = client.get("/entities?kind=person").get_data(as_text=True)
    assert "Mandy Arney" in html and "Mandy Arnie" in html
    client.post(f"/entities/{arnie}/merge", data={"target": "Mandy Arney"})
    assert entities.get(conn, arnie) is None and entities.items_of(conn, arney) == [a, b]
    response = client.post(f"/entities/{arney}/merge", data={"target": "Nobody"}, follow_redirects=True)
    assert "No person named" in response.get_data(as_text=True)
    other = entities.link(conn, a, "person", "Jim Darlington", "tropy", accepted=True)
    response = client.post(f"/entities/{other}/rename", data={"name": "mandy arney"}, follow_redirects=True)
    assert response.status_code == 200 and "merge instead" in response.get_data(as_text=True)
    client.post(f"/entities/{other}/delete")
    assert entities.get(conn, other) is None


@pytest.mark.parametrize("content", [b"not json", b'{"items": []}'])
def test_import_rejects_files_that_are_not_tropy_exports(conn, client, cfg, content):
    response = client.post("/import", data={"export": (io.BytesIO(content), "export.json")},
                           content_type="multipart/form-data", follow_redirects=True)
    assert response.status_code == 200 and "isn&#39;t a Tropy JSON-LD export" in response.get_data(as_text=True)
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 0
    assert not list((cfg.data_dir / "imports").glob("*"))


def test_relink_endpoint_flashes_counts(conn, cfg, tmp_path):
    import dataclasses
    from conftest import make_page
    root = tmp_path / "root"
    app = web.create_app(dataclasses.replace(cfg, photo_roots=(root,)))
    client = app.test_client()
    make_page(conn, make_item(conn), tmp_path / "old" / "a.png", missing=1)
    make_page(conn, make_item(conn), tmp_path / "old" / "b.png", missing=1)
    make_image(root / "a.png")
    r = client.post("/relink")
    assert r.status_code == 303 and r.headers["Location"].endswith("/upkeep")
    html = client.get("/upkeep").get_data(as_text=True)
    assert "Re-linked 1 files; 1 still missing." in html and "Re-link missing files" in html
    assert '<a href="/?status=missing%20files">1 item</a> with missing files.' in html
    assert "Re-link" not in client.get("/activity").get_data(as_text=True)


def test_import_upload_reports_relinked_and_missing(conn, cfg, tmp_path):
    import dataclasses
    root = tmp_path / "root"
    make_image(root / "a.png")
    export = {"@graph": [
        {"title": "Moved", "photo": [{"path": str(tmp_path / "old" / "a.png"), "checksum": "a"}]},
        {"title": "Lost", "photo": [{"path": str(tmp_path / "old" / "b.png"), "checksum": "b"}]}]}
    client = web.create_app(dataclasses.replace(cfg, photo_roots=(root,))).test_client()
    client.post("/import", data={"export": (io.BytesIO(json.dumps(export).encode()), "e.json")},
                content_type="multipart/form-data")
    html = client.get("/upkeep").get_data(as_text=True)
    assert "Imported 2 new items" in html and "1 photos re-linked" in html
    assert "1 items with missing files" in html and "Lost" in html


def test_cost_by_model_cards(conn, client):
    item_id = make_item(conn)
    rows = [('["flash", "flash", "pro"]', 300, 0.03), ('["flash"]', 100, 0.01), ('["local"]', 50, None)]
    for models, tokens, cost in rows:
        conn.execute("INSERT INTO transcriptions (item_id, text, origin, page_models, input_tokens, cost)"
                     " VALUES (?, '', 'gemini', ?, ?, ?)", (item_id, models, tokens, cost))
    conn.execute("INSERT INTO transcriptions (item_id, text, origin) VALUES (?, '', 'user')", (item_id,))
    conn.commit()
    html = client.get("/activity").get_data(as_text=True)
    flash = html[html.index('<td class="num">flash</td>'):html.index('<td class="num">pro</td>')]
    assert ">3<" in flash and ">100<" in flash and "$0.03" in flash and ">1.00<" in flash  # tokens and cents per page
    assert '<td class="num">local</td>' in html and "unknown" in html


def test_transcription_state_bar(conn, client):
    done = make_item(conn, title="Done")
    make_item(conn, title="Waiting")
    skipped = make_item(conn, title="Skipped")
    conn.execute("UPDATE items SET transcribed=1 WHERE id=?", (done,))
    conn.execute("UPDATE items SET no_transcribe=1 WHERE id=?", (skipped,))
    conn.commit()
    html = client.get("/activity").get_data(as_text=True)
    assert "3 items" in html and 'aria-label="transcribed 1, untranscribed 1, not transcribing 1"' in html
    assert '<a href="/?badge=not%20transcribing">not transcribing</a>' in html  # each segment opens its own items


def test_pause_and_clear_the_queue(conn, worker_client):
    client, worker = worker_client
    a, b = make_item(conn), make_item(conn)
    jobs.enqueue(conn, [a])
    conn.execute("INSERT INTO jobs (item_id, status) VALUES (?, 'running')", (b,))
    conn.commit()
    html = client.get("/activity").get_data(as_text=True)
    assert "Pause queue" in html and "Clear the queue (1)" in html and "Running · " in html
    client.post("/activity/pause")
    assert worker.paused_reason and worker.step(conn) is False  # nothing new starts
    assert "Resume the queue" in client.get("/activity").get_data(as_text=True)
    client.post("/activity/clear")
    assert [r[0] for r in conn.execute("SELECT status FROM jobs")] == ["running"]  # the running one is left
    assert worker.paused_reason is None  # a cleared queue starts fresh, e.g. on another model


def test_console_shows_newest_line_first(worker_client):
    from carrel import gemini
    client, _ = worker_client
    gemini.CONSOLE.clear()
    assert "Nothing yet" in client.get("/activity/console").get_data(as_text=True)
    client.post("/activity/pause")
    gemini.say("failed: <quota>", "ERR", 154)
    client.post("/activity/clear")
    assert "cleared 0 queued jobs" in client.get("/activity/console").get_data(as_text=True)
    html = client.get("/activity/console").get_data(as_text=True)
    assert html.index('<a href="/items/154">#154</a> failed: &lt;quota&gt;') < html.index("queue paused")
    assert 'hx-get="/activity/console"' in client.get("/activity").get_data(as_text=True)


def test_transcription_page_refreshes_parts_it_has(worker_client):
    client, _ = worker_client
    html = client.get("/activity").get_data(as_text=True)
    [ids] = re.findall(r'hx-select-oob="([^"]+)"', html)
    for i in ids.split(","):
        assert html.count(f'id="{i.lstrip("#")}"') == 1, i



def test_activity_works_its_slow_numbers_out_only_after_a_change(conn, client, monkeypatch):
    from carrel import library
    calls = []
    counts = library.status_counts
    monkeypatch.setattr(library, "status_counts", lambda c: calls.append(1) or counts(c))
    make_item(conn, title="First")
    for _ in range(3):  # the page asks again every 5 s
        assert "Where 1 items stand" in client.get("/activity").get_data(as_text=True)
    assert len(calls) == 1
    make_item(conn, title="Second")  # anything saved, by any connection
    assert "Where 2 items stand" in client.get("/activity").get_data(as_text=True) and len(calls) == 2
