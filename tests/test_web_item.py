import json
import re

from conftest import make_highlight, make_image, make_item, make_page

from carrel import entities, jobs, notes, versions

EDITABLE = ("title", "doc_type", "date", "creator", "recipient", "publisher", "archive",
            "collection", "box", "folder")


def gemini_item(conn, tmp_path):
    item_id = make_item(conn, title="Letter from Darlington to Wallop", date="1993-02-03",
                        creator="Jim Darlington", gemini_fields='["creator", "date"]')
    make_page(conn, item_id, make_image(tmp_path / "IMG_8233.png"))
    versions.add_transcription(
        conn, item_id, "<!-- page 1 -->\n\nDear Mandy:", origin="gemini",
        page_models=["gemini-3.8-flash"], prompt_id=versions.save_prompt(conn, "SECRET PROMPT"),
        metadata_model="gemini-3.8-flash", input_tokens=1200, output_tokens=350, cost=0.003,
        pipeline_version="abc1234",
    )
    return item_id


def current(conn, item_id):
    return versions.current_transcription(conn, item_id)


def test_item_page_shows_markers_and_provenance(conn, client, tmp_path):
    item_id = gemini_item(conn, tmp_path)
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert html.count("from LLM") == 2
    assert "Dear Mandy:" in html
    assert "<summary>Transcription prompt</summary>" in html and "SECRET PROMPT" in html
    assert "p1: gemini-3.8-flash" in html and "abc1234" in html and "$0.0030" in html
    assert client.get("/items/9999").status_code == 404


def test_fallback_pages_are_labelled(conn, client):
    item_id = make_item(conn)
    versions.add_transcription(conn, item_id, "x", origin="gemini",
                               page_models=["gemini-3.8-flash", "gemini-3.1-pro-preview"])
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert "p2: gemini-3.1-pro-preview (fallback)" in html


def test_metadata_edit_clears_only_changed_gemini_markers(conn, client, tmp_path):
    item_id = gemini_item(conn, tmp_path)
    form = {field: "" for field in EDITABLE}
    form.update(title="Letter from Darlington to Wallop", doc_type="letter", date="1993-02-04",
                creator="Jim Darlington")
    assert client.post(f"/items/{item_id}/metadata", data=form).status_code == 303
    item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    assert item["date"] == "1993-02-04"
    assert json.loads(item["gemini_fields"]) == ["creator"]
    client.post(f"/items/{item_id}/confirm")
    assert conn.execute("SELECT gemini_fields FROM items WHERE id=?", (item_id,)).fetchone()[0] == "[]"


def test_edit_refused_while_job_pending(conn, client, tmp_path):
    item_id = gemini_item(conn, tmp_path)
    jobs.enqueue(conn, [item_id])
    assert client.post(f"/items/{item_id}/transcription", data={"text": "my edit"}).status_code == 409
    assert current(conn, item_id)["text"] == "<!-- page 1 -->\n\nDear Mandy:"
    assert "Editing is locked" in client.get(f"/items/{item_id}").get_data(as_text=True)


def test_edit_review_and_retranscribe(conn, client, tmp_path):
    item_id = gemini_item(conn, tmp_path)
    client.post(f"/items/{item_id}/transcription", data={"text": "<!-- page 1 -->\r\n\r\nDear Mandy,"})
    assert (current(conn, item_id)["origin"], current(conn, item_id)["text"]) == \
        ("user", "<!-- page 1 -->\n\nDear Mandy,")
    client.post(f"/items/{item_id}/review")
    assert current(conn, item_id)["reviewed"] == 1 and not notes.ids_in(current(conn, item_id)["text"])
    assert client.post(f"/items/{item_id}/retranscribe").status_code == 409
    client.post(f"/items/{item_id}/retranscribe", data={"confirm": "1"})
    assert jobs.busy(conn, item_id)


def test_notes_ids_copy_links_and_vault_mirror(conn, client, cfg, tmp_path):
    item_id = gemini_item(conn, tmp_path)
    client.post(f"/items/{item_id}/notes", data={"text": "Grazing fee figures for 1990-92."})
    assert versions.current_notes(conn, item_id) == "Grazing fee figures for 1990-92."  # no id added
    # An id Obsidian added (e.g. brought back by resolving a conflict) is kept and offered as a link.
    client.post(f"/items/{item_id}/notes", data={"text": "Grazing fee figures for 1990-92. ^fees92"})
    assert "Send to the vault first" in client.get(f"/items/{item_id}").get_data(as_text=True)
    client.post(f"/items/{item_id}/send")
    note_file = cfg.vault_dir / "Letter from Darlington to Wallop 19930203.md"
    pid = "fees92"
    assert f"Grazing fee figures for 1990-92. ^{pid}" in note_file.read_text()
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert f'data-link="![[Letter from Darlington to Wallop 19930203#^{pid}]]"' in html
    client.post(f"/items/{item_id}/notes",
                data={"text": versions.current_notes(conn, item_id) + "\n\nA second thought."})
    assert "A second thought." not in note_file.read_text()  # Notes are the vault's once the note exists


def test_restore_versions(conn, client, tmp_path):
    item_id = gemini_item(conn, tmp_path)
    first = current(conn, item_id)["id"]
    client.post(f"/items/{item_id}/transcription", data={"text": "changed"})
    client.post(f"/items/{item_id}/restore/transcription/{first}")
    assert current(conn, item_id)["text"] == "<!-- page 1 -->\n\nDear Mandy:"
    one = versions.save_notes(conn, item_id, "One.")
    versions.save_notes(conn, item_id, "Two.")
    client.post(f"/items/{item_id}/restore/notes/{one}")
    assert versions.current_notes(conn, item_id).startswith("One.")


def test_entity_add_accept_reject(conn, client):
    item_id = make_item(conn)
    junk = entities.suggest(conn, item_id, "organization", "Board of Directors")
    good = entities.suggest(conn, item_id, "place", "Inyan Kara")
    client.post(f"/items/{item_id}/entities", data={"kind": "person", "name": "Mandy Arney"})
    client.post(f"/items/{item_id}/entities/{good}/accept")
    client.post(f"/items/{item_id}/entities/{junk}/reject")
    assert entities.accepted_names(conn, item_id) == {
        "person": ["Mandy Arney"], "organization": [], "place": ["Inyan Kara"], "theme": []}
    assert client.post(f"/items/{item_id}/entities", data={"kind": "event", "name": "x"}).status_code == 400


def test_restore_and_review_refused_while_job_pending(conn, client, tmp_path):
    item_id = gemini_item(conn, tmp_path)
    first = current(conn, item_id)["id"]
    client.post(f"/items/{item_id}/transcription", data={"text": "my edit"})
    jobs.enqueue(conn, [item_id])
    assert client.post(f"/items/{item_id}/restore/transcription/{first}").status_code == 409
    assert client.post(f"/items/{item_id}/review").status_code == 409
    assert current(conn, item_id)["text"] == "my edit" and not current(conn, item_id)["reviewed"]


def test_notes_preview_escapes_raw_html(conn, client):
    item_id = make_item(conn)
    client.post(f"/items/{item_id}/notes", data={"text": "Hello <script>alert(1)</script>\n\n> quoted"})
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script" in html and "<blockquote>" in html


def test_item_page_guards_unsaved_forms(conn, client):
    html = client.get(f"/items/{make_item(conn)}").get_data(as_text=True)
    assert "beforeunload" in html and html.count('" data-autosave="') == 3
    from carrel import web
    assert all(f'name="{field}"' in html for field in web.EDITABLE)  # the form lists its fields by hand


def test_notes_preview_has_no_javascript_links(conn, client):
    item_id = make_item(conn)
    versions.save_notes(conn, item_id, "[x](javascript:alert(1)) and [ok](https://e.example)")
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert 'href="javascript' not in html.lower() and 'href="https://e.example"' in html
    # read as a browser reads it: entities, tabs and odd schemes don't get through; plain paths do
    versions.save_notes(conn, item_id, "[a](&#106;avascript:alert(1)) [b](javascript&colon;alert(2))"
                                       " [c](java&#x09;script:alert(3)) [d](data:text/html,x) [e](/items/1) [f](notes.md)")
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert html.count('<a href="#">') == 4 and 'href="/items/1"' in html and 'href="notes.md"' in html


def test_metadata_save_is_refused_while_a_job_is_busy(conn, client):
    item_id = make_item(conn, title="Keep")
    jobs.enqueue(conn, [item_id])
    r = client.post(f"/items/{item_id}/metadata", data={"title": ""})
    assert r.status_code == 409
    assert conn.execute("SELECT title FROM items WHERE id=?", (item_id,)).fetchone()[0] == "Keep"


def test_icloud_thumb_and_full_page_show_placeholder_and_request_download(conn, client, tmp_path, monkeypatch):
    from carrel import files
    asked = []
    monkeypatch.setattr(files, "request_download", asked.append)
    item_id = make_item(conn)
    (tmp_path / ".stub.png.icloud").write_bytes(b"")
    page_id = make_page(conn, item_id, tmp_path / "stub.png")
    for url in (f"/thumb/{page_id}", f"/page/{page_id}/full"):
        r = client.get(url)
        assert r.mimetype == "image/svg+xml" and b"downloading" in r.data
    assert asked and asked[0] == tmp_path / "stub.png"


def test_item_page_lists_missing_files_and_disables_transcribe(conn, client, tmp_path):
    item_id = make_item(conn)
    make_page(conn, item_id, make_image(tmp_path / "ok.png"))
    make_page(conn, item_id, tmp_path / "lost.png")
    (tmp_path / ".cloud.png.icloud").write_bytes(b"")
    make_page(conn, item_id, tmp_path / "cloud.png")
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert str(tmp_path / "lost.png") in html and "downloading from iCloud" in html
    assert re.search(r"<button class=\"outline\" disabled[^>]*>Transcribe</button>", html)
    clean = make_item(conn)
    make_page(conn, clean, make_image(tmp_path / "ok2.png"))
    assert "<button disabled" not in client.get(f"/items/{clean}").get_data(as_text=True)


def test_bulk_transcribe_reports_skipped_missing_items(conn, client, tmp_path):
    ok, bad = make_item(conn), make_item(conn)
    make_page(conn, ok, make_image(tmp_path / "ok.png"))
    make_page(conn, bad, tmp_path / "gone.png")
    client.post("/bulk", data={"action": "transcribe", "item_id": [str(ok), str(bad)]})
    html = client.get("/activity").get_data(as_text=True)
    assert "Queued 1 for transcription; 1 skipped because files are missing or still downloading from iCloud." in html


def test_pages_load_vendored_assets_and_no_external_urls(conn, client, tmp_path):
    item_id = make_item(conn)
    make_page(conn, item_id, make_image(tmp_path / "p.png"))
    for url in ("/", f"/items/{item_id}", "/activity", "/upkeep", "/entities"):
        html = client.get(url).get_data(as_text=True)
        assert "/static/pico.min.css" in html and "/static/carrel.css" in html
        assert html.index("pico.min.css") < html.index("carrel.css")
        assert "http://" not in html and "https://" not in html
    for name in ("pico.min.css", "carrel.css", "panzoom.min.js", "viewer.js", "tags.js", "htmx.min.js"):
        assert client.get(f"/static/{name}").status_code == 200


def test_viewer_has_page_urls_and_zoom_controls(conn, client, tmp_path):
    item_id = make_item(conn)
    ids = [make_page(conn, item_id, make_image(tmp_path / f"p{n}.png")) for n in range(3)]
    html = client.get(f"/items/{item_id}?page=2").get_data(as_text=True)
    for pid in ids:
        assert f'data-full="/page/{pid}/full"' in html
    assert "Page 2 of 3" in html and 'href="/page/%d/full" target="_blank">Full size' % ids[1] in html
    for control in ('id="zoom-in"', 'id="zoom-out"', 'id="zoom-reset"', 'id="prev"', 'id="next"'):
        assert control in html
    assert "/static/panzoom.min.js" in html


def htmx(client, url, **data):
    return client.post(url, data=data, headers={"HX-Request": "true", "Origin": "http://localhost"},
                       base_url="http://localhost")


def test_tag_fragment_for_htmx_and_redirect_without(conn, client):
    item_id = make_item(conn)
    r = htmx(client, f"/items/{item_id}/entities", kind="person", name="Mandy Arney")
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and "Mandy Arney" in body and "<html" not in body
    assert "People" in body and "Organizations" in body and "Places" in body and "Themes" in body
    plain = client.post(f"/items/{item_id}/entities", data={"kind": "person", "name": "Jim Darlington"})
    assert plain.status_code == 303
    pending = entities.suggest(conn, item_id, "place", "Inyan Kara")
    assert 'class="tag pending"' in client.get(f"/items/{item_id}").get_data(as_text=True)
    body = htmx(client, f"/items/{item_id}/entities/{pending}/accept").get_data(as_text=True)
    assert "Inyan Kara" in body and "pending" not in body
    r = htmx(client, f"/items/{item_id}/entities/{pending}/reject")
    assert r.status_code == 200 and "Inyan Kara" not in r.get_data(as_text=True) and "<html" not in r.get_data(as_text=True)
    assert entities.accepted_names(conn, item_id)["place"] == []


def test_tag_suggestions_come_by_request_not_in_the_page(conn, client):
    item_id, other = make_item(conn), make_item(conn)
    entities.link(conn, item_id, "person", "Linked Person", "user", accepted=True)
    entities.link(conn, other, "person", "Linked Person", "user", accepted=True)
    entities.link(conn, other, "person", 'Quote "Q" O\'Neil <b>', "user", accepted=True)
    names = client.get("/entities/names").get_json()
    assert names["person"] == ["Linked Person", 'Quote "Q" O\'Neil <b>'] and names["place"] == []
    # The page has this item's own tags only; tags.js leaves those out of what it suggests.
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert "Linked Person</a>" in html and "Neil" not in html and "data-names" not in html


def test_tag_changes_mirror_to_vault(conn, client, cfg):
    item_id = make_item(conn)
    client.post(f"/items/{item_id}/send")
    htmx(client, f"/items/{item_id}/entities", kind="theme", name="Grazing fees")
    note = next(cfg.vault_dir.glob("*.md"))
    assert "Grazing fees" in note.read_text()


def test_blank_tag_name_and_bad_kind(conn, client):
    item_id = make_item(conn)
    r = htmx(client, f"/items/{item_id}/entities", kind="person", name="   ")
    assert r.status_code == 200 and "People" in r.get_data(as_text=True) and "<html" not in r.get_data(as_text=True)
    assert htmx(client, f"/items/{item_id}/entities", kind="event", name="x").status_code == 200
    assert client.post(f"/items/{item_id}/entities", data={"kind": "person", "name": "  "}).status_code == 400
    assert conn.execute("SELECT count(*) FROM entities").fetchone()[0] == 0
    assert 'pattern=".*\\S.*"' in client.get(f"/items/{item_id}").get_data(as_text=True)


def processed(conn, item_id):
    return conn.execute("SELECT processed FROM items WHERE id=?", (item_id,)).fetchone()[0]


def test_toggle_processed_on_and_off(conn, client):
    item_id = make_item(conn)
    r = client.post(f"/items/{item_id}/processed", data={"value": "1"})
    assert r.status_code == 303 and r.headers["Location"].endswith(f"/items/{item_id}")
    assert processed(conn, item_id) == 1
    assert "Processed ✓" in client.get(f"/items/{item_id}").get_data(as_text=True)
    client.post(f"/items/{item_id}/processed", data={"value": "0"})
    assert processed(conn, item_id) == 0
    assert "Mark processed" in client.get(f"/items/{item_id}").get_data(as_text=True)


def test_saving_metadata_leaves_processed_alone(conn, client):
    for start in (0, 1):
        item_id = make_item(conn, processed=start)
        form = {f: "x" for f in EDITABLE}
        assert client.post(f"/items/{item_id}/metadata", data=form).status_code == 303
        assert processed(conn, item_id) == start
        assert 'name="processed"' not in client.get(f"/items/{item_id}").get_data(as_text=True)


def test_item_page_prev_next_keep_filters(conn, client):
    a, b, c = (make_item(conn, title=t, collection="Papers") for t in "ABC")
    html = client.get(f"/items/{b}?collection=Papers&status=untranscribed").get_data(as_text=True)
    assert f'href="/items/{a}?collection=Papers&amp;status=untranscribed"' in html
    assert f'href="/items/{c}?collection=Papers&amp;status=untranscribed"' in html
    assert "2 of 3 in this list" in html
    html = client.get(f"/items/{a}?collection=Elsewhere").get_data(as_text=True)
    assert "in this list" not in html


def test_model_menus_and_fill_declined(conn, client, tmp_path):
    from carrel import gemini
    item_id = make_item(conn)
    make_page(conn, item_id, make_image(tmp_path / "p.png"))
    versions.add_transcription(conn, item_id, f"<!-- page 1 -->\n\n{gemini.DECLINED_PAGE}\n", origin="gemini",
                               page_models=[gemini.DECLINED])
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert 'value="claude-opus-5-5">Claude Opus 5.5</option>' in html and "Fill declined pages" in html
    assert client.post(f"/items/{item_id}/retranscribe", data={"model": "gpt-9", "confirm": "1"}).status_code == 400
    client.post(f"/items/{item_id}/retranscribe", data={"model": "claude-haiku-5-5", "scope": "declined", "confirm": "1"})
    job = conn.execute("SELECT model, only_declined FROM jobs WHERE item_id=?", (item_id,)).fetchone()
    assert tuple(job) == ("claude-haiku-5-5", 1)
    library_html = client.get("/").get_data(as_text=True)
    assert "Claude Sonnet 5.5 · ~$" not in library_html  # costs only beside 'Transcribe all here'


def test_skip_a_page_from_the_item_page(conn, client, tmp_path):
    item_id = make_item(conn)
    cover = make_page(conn, item_id, make_image(tmp_path / "folder.png"))
    make_page(conn, item_id, make_image(tmp_path / "letter.png"))
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert "Skip this page<" in html
    r = client.post(f"/items/{item_id}/pages/{cover}/skip", data={"skip": "1"})
    assert r.status_code == 303 and r.headers["Location"].endswith(f"/items/{item_id}?page=1")
    assert conn.execute("SELECT skip FROM pages WHERE id=?", (cover,)).fetchone()[0] == 1
    html = client.get(f"/items/{item_id}").get_data(as_text=True)
    assert "Include this page" in html and 'class="current skipped"' in html
    review = client.post("/transcribe/review", data={"item_id": [str(item_id)]}).get_data(as_text=True)
    assert "1</span> page." in review  # only the letter counts
    jobs.enqueue(conn, [item_id])
    assert client.post(f"/items/{item_id}/pages/{cover}/skip", data={"skip": "0"}).status_code == 409


def test_in_place_saves_find_their_sections_in_the_page_they_land_on(conn, client, tmp_path):
    """Item-page forms post with htmx and take hx-select / hx-select-oob ids from the redirected page."""
    item_id = gemini_item(conn, tmp_path)
    versions.add_transcription(conn, item_id, "<!-- page 1 -->\n\nThe fee increase will ruin every cattle rancher in the county.\n",
                               origin="user")
    assert make_highlight(conn, item_id, "grazing fees", "ruin every cattle rancher")  # a paragraph link
    html = client.post(f"/items/{item_id}/notes", data={"text": "Fees."}, follow_redirects=True,
                       headers={"HX-Request": "true"}).get_data(as_text=True)
    wanted = set(re.findall(r'hx-select(?:-oob)?="([^"]+)"', html))
    ids = {i.strip().lstrip("#") for w in wanted for i in w.split(",")}
    assert {"text-section", "notes-section", "paragraph-links", "history", "flashes"} <= ids
    for i in ids:
        assert html.count(f'id="{i}"') == 1, i
    assert 'action="/items/%d/notes"' % item_id in html and "Fees." in html


def test_autosave_posts_get_no_redirect(conn, client):
    from carrel import versions
    item_id = make_item(conn, title="Draft")
    headers = {"X-Autosave": "1"}
    r = client.post(f"/items/{item_id}/metadata", data={"title": "Draft, retitled"}, headers=headers)
    assert r.status_code == 200 and conn.execute("SELECT title FROM items WHERE id=?", (item_id,)).fetchone()[0] == "Draft, retitled"
    assert conn.execute("SELECT doc_type FROM items WHERE id=?", (item_id,)).fetchone()[0] == "letter"  # not posted: kept
    # The answer is the parts of the page the save changes, not the page.
    assert '<h1 id="item-title">Draft, retitled</h1>' in r.text and "<textarea" not in r.text and len(r.text) < 5000
    r = client.post(f"/items/{item_id}/transcription", data={"text": "first ^para-1"}, headers=headers)
    assert r.status_code == 200 and "Mark reviewed" in r.text and "^para-1" in r.text.split('id="paragraph-links"')[1]
    client.post(f"/items/{item_id}/transcription", data={"text": "first ^para-1"}, headers=headers)  # unchanged: no new version
    assert len(versions.transcription_history(conn, item_id)) == 1
    assert client.post(f"/items/{item_id}/notes", data={"text": "a note"}, headers=headers).status_code == 200
    assert client.post(f"/items/{item_id}/notes", data={"text": "a note"}).status_code == 303  # a plain post still redirects
