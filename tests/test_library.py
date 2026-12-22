from conftest import make_image, make_item, make_page

from carrel import db, jobs, library, versions


def indexed(conn, **fields):
    item_id = make_item(conn, **fields)
    db.reindex(conn, item_id)
    conn.commit()
    return item_id


def test_fts_query_quotes_every_word():
    assert library.fts_query('Post-Dispatch "wild NCA:') == '"Post"* "Dispatch"* "wild"* "NCA"*'
    assert library.fts_query("---") == ""


def test_fts_query_trims_endings_and_reads_title_prefix():
    assert library.fts_query("curtailing lands fed") == '"curtail"* "land"* "fed"*'
    assert library.fts_query("Title: grazing fees") == 'title : ("graz"* "fees"*)'
    assert library.fts_query("title:") == ""


def test_apostrophes_add_no_stray_one_letter_terms(conn):
    assert library.fts_query("Watt's letter") == '"Watt"* "letter"*'
    assert library.fts_query("O’Mahoney's bills") == '"O Mahoney"* "bill"*'
    assert library.fts_query("title: don't") == 'title : ("don t")'
    senator = indexed(conn, title="Senator O'Mahoney's grazing bill")
    watt = indexed(conn, title="Letter from Watt to Santini")
    found = lambda q: [r["id"] for r in library.query_items(conn, q=q)[0]]
    assert found("o'mahoney") == found("O’Mahoney's bill") == [senator] and found("mahoney") == [senator]
    assert found("Watt's letter") == [watt] and found("o'malley") == []


def test_search_orders_best_match_first_with_titles_counting_most(conn):
    body = indexed(conn, title="American Cattle Producer", date="1943")
    conn.execute("UPDATE search SET transcription = ? WHERE rowid = ?",
                 ("federal ownership " + "cattle " * 500 + "curtailed", body))
    hit = indexed(conn, title="House OKs curtailing federal land ownership", date="1981")
    rows, total = library.query_items(conn, q="curtailing federal ownership")
    assert total == 2 and [r["id"] for r in rows] == [hit, body]
    assert library.neighbors(conn, hit, q="curtailing federal ownership") == (None, body, 1, 2)  # previous/next go the same way
    assert [r["id"] for r in library.query_items(conn, q="title: curtailing")[0]] == [hit]
    assert [r["id"] for r in library.query_items(conn, q="curtailing federal ownership", sort="date")[0]] == [body, hit]


def test_status_labels():
    base = {"job_status": None, "transcribed": 1, "processed": 0, "reviewed": 0,
            "missing": 0, "no_transcribe": 0, "partial": 0}
    assert library.status_label({**base, "transcribed": 0}) == "untranscribed"
    assert library.status_label({**base, "transcribed": 0, "no_transcribe": 1}) == "not transcribing"
    assert library.status_label(base) == "transcribed"
    assert library.status_label({**base, "reviewed": 1}) == "reviewed"
    assert library.status_label({**base, "processed": 1}) == "processed"
    assert library.status_label({**base, "job_status": "running"}) == "running"
    assert library.status_label({**base, "transcribed": 0, "job_status": "failed"}) == "failed"
    assert library.status_label({**base, "transcribed": 0, "missing": 1}) == "missing files"
    assert library.status_label({**base, "missing": 1}) == "transcribed"
    assert library.status_label({**base, "transcribed": 0, "missing": 1, "job_status": "queued"}) == "queued"
    assert library.status_label({**base, "partial": 1, "reviewed": 1}) == "partial"  # incomplete beats reviewed


def test_badge_filter_and_state_counts_agree_with_the_badges(conn, client):
    """LABEL is status_label in SQL: the Library's badge filter and the Transcription page's counts must give
    every item the badge its row wears."""
    from carrel import gemini

    def item(title, text=None, job=None, missing=False, **fields):
        item_id = make_item(conn, title=title, transcribed=int(text is not None), **fields)
        if text is not None:
            versions.add_transcription(conn, item_id, text, origin="gemini",
                                       page_models=[gemini.DECLINED] if gemini.DECLINED_PAGE in text else ["flash"])
        if job:
            conn.execute("INSERT INTO jobs (item_id, status) VALUES (?, ?)", (item_id, job))
        if missing:
            conn.execute("INSERT INTO pages (item_id, position, path, missing) VALUES (?, 0, ?, 1)", (item_id, f"/gone/{item_id}.jpg"))
        conn.commit()
        return item_id

    item("untranscribed")
    item("not transcribing", no_transcribe=1)
    item("transcribed", "text")
    item("transcribed, though set aside since and a file has gone", "text", no_transcribe=1, missing=True)
    reviewed = item("reviewed", "text")
    versions.mark_reviewed(conn, reviewed)
    item("processed", "text", processed=1)
    partial = item("partial, though reviewed and processed", gemini.DECLINED_PAGE, processed=1)
    versions.mark_reviewed(conn, partial)
    item("failed", job="failed")
    item("missing files", missing=True)
    item("queued, whatever else", "text", job="queued", processed=1)
    item("running", job="running", missing=True)
    rows = conn.execute(f"SELECT {library.ROW_COLUMNS}, {library.LABEL} AS label FROM items i").fetchall()
    for row in rows:
        assert row["label"] == library.status_label(row), row["title"]
    counts = dict(library.status_counts(conn))
    assert set(counts) == set(library.STATES) and sum(counts.values()) == len(rows)
    for badge, n in counts.items():
        assert library.query_items(conn, badge=badge)[1] == n, badge
    html = client.get("/?badge=reviewed").get_data(as_text=True)
    assert "<i>Badge</i> reviewed" in html and html.count('class="title"') == 1
    assert library.query_items(conn, badge="nonsense")[1] == len(rows)  # not a badge: no filter


def test_partial_until_the_declined_page_is_typed_in(conn, client):
    from carrel import gemini
    item_id = indexed(conn, title="Clipping with a blocked page")
    versions.add_transcription(conn, item_id, f"<!-- page 1 -->\n\nText\n\n<!-- page 2 -->\n\n{gemini.DECLINED_PAGE}",
                               origin="gemini", page_models=["flash", gemini.DECLINED])
    assert library.status_label(library.item_row(conn, item_id)) == "partial"
    assert "Clipping with a blocked page" in client.get("/?status=partial").get_data(as_text=True)
    versions.edit_transcription(conn, item_id, "<!-- page 1 -->\n\nText\n\n<!-- page 2 -->\n\nTyped in by hand.")
    assert library.status_label(library.item_row(conn, item_id)) == "transcribed"


def test_friendly_error():
    assert library.friendly_error("page 3: incomplete response (FinishReason.RECITATION) from gemini-3.1-pro-preview") == (
        "Gemini declined page 3: the text matched published material (its recitation filter)."
        " Gemini may refuse it again; a Claude model usually won't.")
    assert library.friendly_error("every page: incomplete response (RECITATION) from x").startswith("Gemini declined every page:")
    assert library.friendly_error("Server disconnected without sending a response.") == "Server disconnected without sending a response."


def test_library_lists_filters_and_counts(conn, client):
    indexed(conn, title="Letter from Darlington to Wallop", collection="Michael Wallop Papers",
            summary="Grazing fee figures.")
    anca = indexed(conn, title="ANCA -- 75 Years Old",
                   collection="National Cattlemen's Association Records")
    versions.add_transcription(conn, anca, "text", origin="gemini")
    html = client.get("/").get_data(as_text=True)
    assert "Letter from Darlington to Wallop" in html and "ANCA -- 75 Years Old" in html
    assert "Grazing fee figures." not in html  # the summary is in the row's slide-out now
    assert "Transcribe 1 untranscribed…" in html
    html = client.get("/?status=untranscribed").get_data(as_text=True)
    assert "Darlington to Wallop" in html and "75 Years Old" not in html
    html = client.get("/", query_string={"collection": "National Cattlemen's Association Records"}).get_data(as_text=True)
    assert "75 Years Old" in html and "Darlington to Wallop" not in html


def test_search_tolerates_fts_syntax(conn, client):
    indexed(conn, title="St. Louis Post-Dispatch clipping")
    for q in ["Post-Dispatch", '"wild west', "NCA:", "Wallop's", "---", "AND OR NOT"]:
        assert client.get("/", query_string={"q": q}).status_code == 200
    html = client.get("/", query_string={"q": "post-disp"}).get_data(as_text=True)
    assert "Post-Dispatch clipping" in html


def test_thumbnails_and_missing_placeholder(conn, client, tmp_path):
    item_id = make_item(conn)
    ok = make_page(conn, item_id, make_image(tmp_path / "p.png"))
    gone = make_page(conn, item_id, tmp_path / "gone.png")
    r = client.get(f"/thumb/{ok}")
    assert r.status_code == 200 and r.mimetype == "image/jpeg"
    r = client.get(f"/thumb/{gone}")
    assert r.status_code == 200 and r.mimetype == "image/svg+xml"
    assert client.get("/thumb/9999").status_code == 404


def test_bulk_transcribe_and_live_badge(conn, client):
    item_id = make_item(conn)
    r = client.post("/bulk", data={"action": "transcribe", "item_id": [str(item_id)]})
    assert r.headers["HX-Refresh"] == "true"
    assert jobs.busy(conn, item_id)
    badge = client.get(f"/badge/{item_id}").get_data(as_text=True)
    assert "queued" in badge and 'hx-trigger="every 3s"' in badge


def test_untranscribed_in_finds_only_untranscribed(conn):
    a = make_item(conn, collection="X")
    b = make_item(conn, collection="X")
    make_item(conn, collection="Y")
    versions.add_transcription(conn, b, "t", origin="gemini")
    assert library.untranscribed_in(conn, collection="X") == [a]


def test_untranscribed_in_skips_items_whose_last_attempt_failed(conn):
    failed, retried = make_item(conn, collection="X"), make_item(conn, collection="X")
    jobs.enqueue(conn, [failed, retried])
    conn.execute("UPDATE jobs SET status='failed'")
    conn.execute("INSERT INTO jobs (item_id) VALUES (?)", (retried,))  # retried, now queued again
    conn.execute("UPDATE jobs SET status='done' WHERE status='queued'")  # ...and its newer job finished
    conn.commit()
    assert library.untranscribed_in(conn, collection="X") == [retried]


def test_bulk_processed_and_send(conn, client, cfg):
    item_id = make_item(conn, title="Letter from Darlington to Wallop")
    client.post("/bulk", data={"action": "processed", "item_id": [str(item_id)]})
    assert conn.execute("SELECT processed FROM items WHERE id=?", (item_id,)).fetchone()[0] == 1
    client.post("/bulk", data={"action": "send", "item_id": [str(item_id)]})
    note = cfg.vault_dir / "Letter from Darlington to Wallop.md"
    assert note.exists() and "processed: true" in note.read_text()


def test_bulk_select_all_matching(conn, client):
    ids = [make_item(conn, title=f"Item {n:03d}", collection="X") for n in range(105)]
    other = make_item(conn, title="Elsewhere", collection="Y")
    page = client.get("/?collection=X").get_data(as_text=True)
    assert "Select all 105" in page
    client.post("/bulk", data={"action": "processed", "scope": "all", "collection": "X", "item_id": [str(ids[0])]})
    done = {r[0] for r in conn.execute("SELECT id FROM items WHERE processed=1")}
    assert done == set(ids) and other not in done
    assert 'id="select-all"' not in client.get("/?collection=Y").get_data(as_text=True)  # one page: no offer


def test_paging(conn, client):
    for n in range(105):
        make_item(conn, title=f"Item {n:03d}")
    page_two = client.get("/?page=2").get_data(as_text=True)
    assert "Item 104" in page_two and "Item 000" not in page_two
    assert "Previous" in page_two
    assert page_two.count('class="pager"') == 2 and "Page 2 of 2" in page_two  # above and below the table
    assert 'class="pager"' not in client.get("/?q=Item+001").get_data(as_text=True)  # one page: no pager


def test_bulk_send_survives_one_failing_item(conn, client, cfg, monkeypatch):
    from carrel import vault
    good = make_item(conn, title="Good letter")
    bad = make_item(conn, title="Bad letter")
    real = vault.send

    def send(conn, item_id, *a, **kw):
        if item_id == bad:
            raise OSError("disk full")
        return real(conn, item_id, *a, **kw)

    monkeypatch.setattr(vault, "send", send)
    r = client.post("/bulk", data={"action": "send", "item_id": [str(bad), str(good)]})
    assert (cfg.vault_dir / "Good letter.md").exists()
    assert "1 failed: disk full" in r.get_data(as_text=True)


def test_missing_files_filter_and_badge(conn, client, tmp_path):
    bad = make_item(conn, title="Has a gap")
    make_page(conn, bad, tmp_path / "gone.png", missing=1)
    good = make_item(conn, title="Whole one")
    make_page(conn, good, make_image(tmp_path / "ok.png"))
    rows, total = library.query_items(conn, status="missing files")
    assert [r["title"] for r in rows] == ["Has a gap"] and total == 1
    assert library.status_label(rows[0]) == "missing files"
    assert library.status_label(library.item_row(conn, good)) == "untranscribed"
    html = client.get("/", query_string={"status": "missing files"}).get_data(as_text=True)
    assert "Has a gap" in html and "Whole one" not in html and "missing files</option>" in html
    jobs.enqueue(conn, [good])
    conn.execute("INSERT INTO jobs (item_id) VALUES (?)", (bad,))
    assert library.status_label(library.item_row(conn, bad)) == "queued"


def test_row_shows_one_thumbnail_and_more_count(conn, client, tmp_path):
    item_id = make_item(conn, title="Three pager")
    for n in range(3):
        make_page(conn, item_id, make_image(tmp_path / f"p{n}.png"))
    single = make_item(conn, title="One pager")
    make_page(conn, single, make_image(tmp_path / "solo.png"))
    html = client.get("/").get_data(as_text=True)
    rows = html.split("<tr data-peek=")[1:]
    assert [r.count("<img") for r in rows] == [1, 1]
    assert html.count("+2") == 1 and "+1" not in html and "+0" not in html


def test_creator_filter_link_chip_and_paging(conn, client):
    for n in range(105):
        make_item(conn, title=f"Darlington {n:03d}", creator="Jim Darlington", date="1993-02-03")
    make_item(conn, title="Other letter", creator="Mandy Arney")
    html = client.get("/").get_data(as_text=True)
    assert 'href="/?creator=Jim+Darlington"' in html and "1993-02-03" in html
    html = client.get("/", query_string={"creator": "Jim Darlington"}).get_data(as_text=True)
    assert "Other letter" not in html and "105 items" in html
    assert '<i>Creator</i> Jim Darlington' in html
    assert "Transcribe 105 untranscribed…" in html
    assert 'name="creator" value="Jim Darlington"' in html
    assert "creator=Jim+Darlington" in html.split('class="pager"')[1]
    page2 = client.get("/", query_string={"creator": "Jim Darlington", "page": 2}).get_data(as_text=True)
    assert "Darlington 104" in page2 and "Other letter" not in page2


def test_neighbors_first_middle_last_and_missing(conn):
    a, b, c = (indexed(conn, title=t, collection="Papers") for t in "ABC")
    other = indexed(conn, title="D", collection="Other")
    assert library.neighbors(conn, other) == (c, None, 4, 4)  # all undated: order added
    assert library.neighbors(conn, b, collection="Papers") == (a, c, 2, 3)
    assert library.neighbors(conn, c, collection="Papers") == (b, None, 3, 3)
    assert library.neighbors(conn, other, collection="Papers") == (None, None, 0, 3)


def test_library_links_carry_filters_and_new_markup(conn, client):
    item = indexed(conn, title="Darlington letter", archive="Wyoming Archives",
                   collection="Papers", box="1", date="1993-02-04")
    html = client.get("/?q=Darlington&status=untranscribed").get_data(as_text=True)
    assert f'href="/items/{item}?q=Darlington&amp;status=untranscribed"' in html
    assert f'data-peek="/items/{item}/peek?q=Darlington&amp;status=untranscribed"' in html
    assert "c-date" in html
    assert '<button class="outline" name="action" value="send">' in html


def test_obsidian_filter_keeps_sent_or_unsent_items(conn, client):
    make_item(conn, title="Sent letter", vault_filename="Sent letter 19800101.md")
    make_item(conn, title="Unsent memo")
    html = client.get("/?vault=sent").get_data(as_text=True)
    assert "Sent letter" in html and "Unsent memo" not in html
    assert "<i>Obsidian</i> sent " in html and 'aria-label="Clear obsidian"' in html  # its chip
    html = client.get("/?vault=unsent").get_data(as_text=True)
    assert "Unsent memo" in html and "Sent letter" not in html
    html = client.get("/?vault=bogus").get_data(as_text=True)  # unknown value ignored
    assert "Unsent memo" in html and "Sent letter" in html


def test_length_filter_and_transcribing_only_short_documents(conn, client, tmp_path):
    def item_with_pages(title, n):
        item_id = make_item(conn, title=title)
        image = make_image(tmp_path / f"{title}.png")
        for _ in range(n):
            make_page(conn, item_id, image)
        return item_id
    short = item_with_pages("Short letter", 3)
    medium = item_with_pages("Medium report", 25)
    long = item_with_pages("Long hearing", 60)
    html = client.get("/?length=20").get_data(as_text=True)
    assert "Short letter" in html and "Medium report" not in html and "Long hearing" not in html
    assert "Transcribe 1 untranscribed…" in html
    html = client.get("/?length=over50").get_data(as_text=True)
    assert "Long hearing" in html and "Short letter" not in html
    assert "up to 20 pages" in client.get("/").get_data(as_text=True)
    assert "Short letter" in client.get("/?length=bogus").get_data(as_text=True)  # unknown value ignored
    todo = library.untranscribed_in(conn, length="50")
    assert medium in todo and short in todo and long not in todo


def test_sent_items_get_a_vault_link(conn, client, cfg):
    sent = indexed(conn, title="Sent letter")
    indexed(conn, title="Unsent letter")
    conn.execute("UPDATE items SET vault_filename='Sent letter.md' WHERE id=?", (sent,))
    conn.commit()
    html = client.get("/").get_data(as_text=True)
    path = str(cfg.vault_dir / "Sent letter.md").replace(" ", "%20")
    assert html.count('<use href="#vault-gem"/>') == 1 and f'href="obsidian://open?path={path}"' in html


def test_review_dialog_then_queue(conn, client, tmp_path):
    from carrel import gemini, jobs
    ready = make_item(conn, collection="X")
    make_page(conn, ready, make_image(tmp_path / "a.png"))
    make_page(conn, ready, make_image(tmp_path / "b.png"))
    partial = make_item(conn, collection="X")
    make_page(conn, partial, make_image(tmp_path / "c.png"))
    versions.add_transcription(conn, partial, f"<!-- page 1 -->\n\n{gemini.DECLINED_PAGE}\n", origin="gemini")
    off = make_item(conn, collection="X", no_transcribe=1)
    html = client.post("/transcribe/review", data={"item_id": [str(ready), str(partial), str(off)]}).get_data(as_text=True)
    assert "Transcribe 2 items" in html and "3</span> pages" in html and "Skipping 1 set to not transcribe" in html
    assert "Only the 1 declined page" in html and 'value="claude-opus-5-5"' in html and "~$0.12" in html
    assert not jobs.busy(conn, ready)  # reviewing queues nothing
    client.post("/transcribe/queue", data={"item_id": [str(ready), str(partial)], "partial_id": [str(partial)],
                                           "pages": "declined", "model": "claude-sonnet-5-5"})
    assert not jobs.busy(conn, ready)
    job = conn.execute("SELECT model, only_declined FROM jobs WHERE item_id=?", (partial,)).fetchone()
    assert tuple(job) == ("claude-sonnet-5-5", 1)
    matching = client.post("/transcribe/review", data={"scope": "matching", "collection": "X"}).get_data(as_text=True)
    assert "Transcribe 1 item" in matching and "Skipping" not in matching  # the untranscribed one; partial is busy now
    assert "Check some items first" in client.post("/transcribe/review", data={}).get_data(as_text=True)


def test_library_defaults_to_oldest_date_first(conn, client):
    indexed(conn, title="Later letter", date="1985-03-01")
    indexed(conn, title="Undated memo", date="")
    indexed(conn, title="Earlier letter", date="1972-06-08")
    html = client.get("/").get_data(as_text=True)
    assert html.index("Earlier letter") < html.index("Later letter") < html.index("Undated memo")
    assert "Date ↑" in html
    newest = client.get("/?sort=-date").get_data(as_text=True)
    assert newest.index("Later letter") < newest.index("Earlier letter")


def test_year_range_filter(conn):
    for d in ("1975-03-01", "1980", "1980-12-31", "1985-01", ""):
        make_item(conn, date=d)
    dates = lambda **f: sorted(r["date"] for r in library.query_items(conn, **f)[0])
    assert dates(year_from=1980) == ["1980", "1980-12-31", "1985-01"]
    assert dates(year_to=1980) == ["1975-03-01", "1980", "1980-12-31"]
    assert dates(year_from=1980, year_to=1980) == ["1980", "1980-12-31"]


def test_bulk_allow_transcribing_undoes_dont_transcribe(conn, client):
    item = make_item(conn)
    client.post("/bulk", data={"item_id": [item], "action": "no-transcribe"})
    assert "Allow transcribing" in client.get("/?status=not+transcribing").get_data(as_text=True)
    client.post("/bulk", data={"item_id": [item], "action": "allow-transcribe"})
    assert conn.execute("SELECT no_transcribe FROM items WHERE id=?", (item,)).fetchone()[0] == 0


def test_bulk_routes_ignore_ids_that_are_gone_or_not_numbers(conn, client):
    item = make_item(conn)
    stale = {"item_id": [str(item), "99999", "abc"]}
    assert client.post("/bulk", data={**stale, "action": "list", "list_name": "Keep"}).status_code == 200
    assert [r[0] for r in conn.execute("SELECT item_id FROM tags")] == [item]
    assert client.post("/bulk", data={**stale, "action": "transcribe"}).status_code == 200
    assert client.post("/transcribe/review", data=stale).status_code == 200
    assert client.post("/transcribe/queue", data=stale).status_code == 200


def test_untitled_status_finds_empty_and_untitled_titles(conn, client):
    make_item(conn, title="", doc_type="newspaper", publisher="The Forum", date="1980-01-25", page="8")
    make_item(conn, title="Untitled")
    make_item(conn, title="A titled letter")
    html = client.get("/?status=untitled").get_data(as_text=True)
    assert "The Forum, 1980-01-25, p. 8" in html and "Untitled" in html and "A titled letter" not in html


def test_peek_shows_metadata_and_summary(conn, client):
    item_id = make_item(conn, title="Grazing fees", collection="Watt papers", box="12")
    conn.execute("UPDATE items SET summary='Watt on fees.' WHERE id=?", (item_id,))
    library.add_to_list(conn, [item_id], "Chapter 3")
    html = client.get(f"/items/{item_id}/peek", query_string={"q": "fees"}).get_data(as_text=True)
    assert "Watt papers" in html and "Watt on fees." in html and "Chapter 3" in html
    assert f"/items/{item_id}?q=fees" in html
    assert client.get("/items/999999/peek").status_code == 404
    library_html = client.get("/").get_data(as_text=True)
    assert f'data-peek="/items/{item_id}/peek"' in library_html and "Watt on fees." not in library_html


def test_failure_kinds_and_failed_filter(conn):
    assert library.failure_kind("page 1: incomplete response (FinishReason.RECITATION) from g") == "recitation"
    assert library.failure_kind("[Errno 60] Operation timed out") == "network"
    assert library.failure_kind("Server disconnected without sending a response.") == "network"
    assert library.failure_kind("Error code: 400 - invalid image") == "other"
    failed, retried = make_item(conn, title="Failed"), make_item(conn, title="Retried")
    jobs.enqueue(conn, [failed, retried])
    conn.execute("UPDATE jobs SET status='failed', error='x'")
    jobs.enqueue(conn, [retried])  # a newer job: not failed any more
    rows, total = library.query_items(conn, status="failed")
    assert [r["title"] for r in rows] == ["Failed"] and library.status_label(rows[0]) == "failed"


def test_sidebar_quick_filters_and_view_actions(conn, client):
    done = make_item(conn, title="Done one")
    make_item(conn, title="Waiting one")
    conn.execute("UPDATE items SET transcribed=1 WHERE id=?", (done,))
    versions.add_transcription(conn, done, "text", origin="gemini")
    conn.commit()
    assert library.quick_counts(conn) == {"": 2, "unreviewed": 1, "failed": 0, "not transcribing": 0}
    # As the links go: inside the other filters, whatever status, list or recent view is showing now.
    conn.execute("UPDATE items SET doc_type='memo' WHERE id=?", (done,))
    assert library.quick_counts(conn, doc_type="memo", status="failed", list="none") == {
        "": 1, "unreviewed": 1, "failed": 0, "not transcribing": 0}
    assert library.quick_counts(conn, doc_type="report")[""] == 0
    html = client.get("/").get_data(as_text=True)
    assert "Needs review" in html and "Failed transcription" in html and 'class="library-actions' in html
    assert "Transcribe 1 untranscribed…" in html and "Export xlsx" in html and "Review items" in html
    html = client.get("/?status=unreviewed").get_data(as_text=True)
    assert 'class="active">Needs review' in html and "Transcribe 1 untranscribed" not in html


def test_jump_to_items_names_and_lists(conn, client):
    from carrel import entities, library
    letter = make_item(conn, title="Letter from Casement to Knollenberg", date="1934-12-24")
    make_item(conn, title="Casement's 100% plan")
    entities.link(conn, letter, "person", "Dan C. Casement", "user", True)
    library.add_to_list(conn, [letter], "Casement letters")
    found = library.jump(conn, "casement")
    assert [r["id"] for r in found["items"]][0] in (letter, letter + 1) and len(found["items"]) == 2
    assert [e["name"] for e in found["entities"]] == ["Dan C. Casement"] and found["entities"][0]["n"] == 1
    assert [l["name"] for l in found["lists"]] == ["Casement letters"]
    assert [r["id"] for r in library.jump(conn, f"#{letter}")["items"]] == [letter]  # by number
    assert [r["title"] for r in library.jump(conn, "100%")["items"]] == ["Casement's 100% plan"]  # % taken literally
    assert library.jump(conn, "knollenberg casement")["items"][0]["id"] == letter  # every word, any order
    html = client.get("/jump", query_string={"q": "casement"}).get_data(as_text=True)
    assert 'data-q="casement"' in html  # the box checks its matches are for what's typed now
    assert f'href="/items/{letter}"' in html and "Search the Library for “casement”" in html
    assert client.get("/jump?q=").get_data(as_text=True).strip() == ""
    assert 'id="jump"' in client.get("/").get_data(as_text=True)


def test_row_subqueries_use_indexes(conn):
    """The latest job and the archived check run once per item row: neither may scan its table."""
    plan = " ".join(r[3] for r in conn.execute(
        f"EXPLAIN QUERY PLAN SELECT {library.LATEST_JOB} FROM items i WHERE NOT {library.ARCHIVED}"))
    assert "jobs_item" in plan and "pages_source" in plan and "SCAN j" not in plan


def test_app_sidebar_on_every_page(conn, client):
    item = make_item(conn, title="Letter")
    library.add_to_list(conn, [item], "Grasslands")
    conn.execute("UPDATE items SET vault_conflict=1 WHERE id=?", (item,))
    conn.commit()
    for path in ("/", "/activity", "/entities", f"/items/{item}"):
        html = client.get(path).get_data(as_text=True)
        assert 'class="app-nav' in html and "<header>" not in html, path
        assert 'id="jump"' in html and 'href="/analysis/network"' in html and 'href="/upkeep"' in html
        assert "Grasslands" in html and "1 vault conflict" in html


def test_sidebar_counts_only_on_library_and_none_for_htmx(conn, client):
    item = make_item(conn, title="One")
    conn.execute("UPDATE items SET vault_conflict=1 WHERE id=?", (item,)); conn.commit()
    assert 'Needs review <span class="meta">' in client.get("/").get_data(as_text=True)
    assert 'Needs review <span class="meta">' not in client.get("/activity").get_data(as_text=True)
    library.add_to_list(conn, [item], "Grasslands"); conn.commit()
    for h in ({"HX-Request": "true"}, {"X-Autosave": "1"}):
        html = client.get("/activity", headers=h).get_data(as_text=True)
        assert "Grasslands" not in html and "vault conflict" not in html
    assert "vault conflict" in client.get("/activity").get_data(as_text=True)


def test_no_page_starts_with_the_sidebar_collapsed(conn, client):
    item = make_item(conn, title="Letter"); conn.commit()
    for url in (f"/items/{item}", f"/items/{item}/review", "/analysis/network", "/"):
        html = client.get(url).get_data(as_text=True)
        assert "data-nav-default" not in html  # only [ or the toggle hides it (and that is remembered)


def test_no_script_queries_the_removed_header():
    from pathlib import Path
    for f in Path(__file__).parent.parent.glob("carrel/static/*.js"):
        assert "body > header" not in f.read_text(), f.name


def test_filter_chips_clear_one_filter_each(conn, client):
    make_item(conn, title="A", doc_type="memo", collection="Frank Gregg Papers"); conn.commit()
    html = client.get("/?status=unreviewed&collection=Frank+Gregg+Papers&from=1978").get_data(as_text=True)
    assert 'class="chips"' in html
    assert 'href="/?collection=Frank+Gregg+Papers&amp;from=1978"' in html  # Status's ×
    assert 'href="/?status=unreviewed&amp;from=1978"' in html                # Collection's ×
    assert 'class="chips"' not in client.get("/").get_data(as_text=True)


def test_view_header_names_the_view(conn, client):
    item = make_item(conn, title="A"); library.add_to_list(conn, [item], "Wetlands"); conn.commit()
    assert '<h1 class="view-name">All items' in client.get("/").get_data(as_text=True)
    assert '<h1 class="view-name">Wetlands' in client.get("/?list=Wetlands").get_data(as_text=True)
    assert '<h1 class="view-name">Needs review' in client.get("/?status=unreviewed").get_data(as_text=True)


def test_rows_show_status_icons_that_stay_icons(conn, client):
    item = make_item(conn, title="Queued one")
    conn.execute("INSERT INTO jobs (item_id, status) VALUES (?, 'queued')", (item,)); conn.commit()
    html = client.get("/").get_data(as_text=True)
    assert 'class="status-icon queued"' in html and f'/badge/{item}?icon=1' in html
    assert 'class="status-icon queued"' in client.get(f"/badge/{item}?icon=1").get_data(as_text=True)
    assert 'class="badge queued"' in client.get(f"/badge/{item}").get_data(as_text=True)


def test_year_groups_only_when_sorted_by_date(conn, client):
    make_item(conn, title="A", date="1934-10-08"); make_item(conn, title="B", date="1934-12-24")
    make_item(conn, title="C", date="1978"); make_item(conn, title="D", date=""); conn.commit()
    html = client.get("/?sort=date").get_data(as_text=True)
    assert html.count('class="year-group"') == 3 and ">1934<" in html and ">No date<" in html
    assert 'class="year-group"' not in client.get("/?sort=title").get_data(as_text=True)


def test_year_groups_other_dates_and_unknown_sort(conn, client):
    for title, date in [("A", "1934-10-08"), ("B", "1978"), ("C", "Summer 1981"), ("D", "c1977"), ("E", "")]:
        make_item(conn, title=title, date=date)
    conn.commit()
    import re
    heads = lambda url: re.findall(r'rowgroup" colspan="10">([^<]*)<', client.get(url).get_data(as_text=True))
    assert heads("/?sort=date") == ["1934", "1978", "No date", "Other dates"]
    assert heads("/?sort=-date") == ["1978", "1934", "Other dates", "No date"]  # non-years keep the SQL's text order, blank first or last
    assert heads("/?sort=bogus") == heads("/?sort=date") and heads("/?recent=bogus") == heads("/?sort=date")
    assert "Summ" not in "".join(heads("/?sort=date"))
