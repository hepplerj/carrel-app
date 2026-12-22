import pymupdf

from carrel import archive, versions

ID = "sim_american-beef-producer_1954-06_36_1"


def test_titles_parse_with_and_without_volume():
    i = archive.parse({"identifier": ID, "title": "American Cattle Producer 1954-06: Vol 36 Iss 1"})
    assert (i.name, i.date, i.volume, i.number) == ("American Cattle Producer", "1954-06", "36", "1")
    assert i.title == "American Cattle Producer, June 1954 (vol. 36, no. 1)"
    assert archive.parse({"identifier": "x", "title": "The Producer 1925-03"}).title == "The Producer, March 1925"
    assert archive.parse({"identifier": "x", "title": "Not an issue"}) is None


def test_plan_and_add_an_issue_with_its_ocr(conn, tmp_path, monkeypatch):
    with pymupdf.open() as doc:
        for words in ("Range report", "", "Screwworms"):
            doc.new_page(width=300, height=500).insert_text((50, 50), words)
        doc.save(tmp_path / f"{ID}.pdf")
    listed = lambda *a: [archive.parse({"identifier": ID, "title": "American Cattle Producer 1954-06: Vol 36 Iss 1"}),
                         archive.parse({"identifier": "later", "title": "American Cattle Producer 1954-07: Vol 36 Iss 2"})]
    monkeypatch.setattr(archive, "issues", listed)

    found = archive.plan(conn, "c", tmp_path, 1940, 1961)
    assert [i.status for i in found] == ["new", "missing"]
    item_id = archive.add(conn, found[0], "American Cattle Producer")

    item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    assert (item["date"], item["publisher"], item["archive"]) == ("1954-06", "American Cattle Producer", "Internet Archive")
    assert conn.execute("SELECT count(*) FROM pages WHERE item_id=?", (item_id,)).fetchone()[0] == 3
    t = versions.current_transcription(conn, item_id)
    assert t["origin"] == "ocr" and not t["reviewed"]
    assert t["text"].startswith("<!-- page 1 -->\n\nRange report") and "<!-- page 3 -->\n\nScrewworms" in t["text"]
    assert archive.plan(conn, "c", tmp_path, 1940, 1961)[0].status == "present"


def test_a_failed_download_is_reported_and_the_run_goes_on(tmp_path, monkeypatch, capsys):
    from carrel import cli
    import httpx
    monkeypatch.setenv("CARREL_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(archive, "issues", lambda *a: [
        archive.parse({"identifier": "bad", "title": "American Cattle Producer 1943-01: Vol 24 Iss 8"}),
        archive.parse({"identifier": "good", "title": "American Cattle Producer 1943-02: Vol 24 Iss 9"})])

    def download(issue, folder):
        if issue.identifier == "bad":
            raise httpx.HTTPStatusError("500 Internal Server Error", request=None, response=None)
        return folder / "good.pdf"
    monkeypatch.setattr(archive, "download", download)

    assert cli.main(["producer", str(tmp_path / "pdfs"), "--download"]) == 0
    out = capsys.readouterr().out
    assert "failed: 500 Internal Server Error" in out and "downloading 2/2 good" in out
    assert "1 new, 1 not downloaded yet" in out


def test_an_unreadable_pdf_is_skipped_and_the_rest_imported(tmp_path, monkeypatch, capsys):
    from carrel import cli
    monkeypatch.setenv("CARREL_HOME", str(tmp_path / "home"))
    pdfs = tmp_path / "pdfs"
    pdfs.mkdir()
    for name in ("slow", "fine"):
        with pymupdf.open() as doc:
            doc.new_page().insert_text((50, 50), name)
            doc.save(pdfs / f"{name}.pdf")
    monkeypatch.setattr(archive, "issues", lambda *a: [
        archive.parse({"identifier": "slow", "title": "American Cattle Producer 1940-02: Vol 21 Iss 9"}),
        archive.parse({"identifier": "fine", "title": "American Cattle Producer 1940-03: Vol 21 Iss 10"})])
    real = archive._page_rows

    def page_rows(path):
        if path.stem == "slow":
            raise TimeoutError(60, "Operation timed out")
        return real(path)
    monkeypatch.setattr(archive, "_page_rows", page_rows)

    assert cli.main(["producer", str(pdfs), "--apply"]) == 0
    out = capsys.readouterr().out
    assert "couldn't read slow.pdf" in out and "imported 1 issues" in out and "1 couldn't be read" in out
    assert cli.main(["producer", str(pdfs)]) == 0
    assert "1 new, 0 not downloaded yet, 1 already in Carrel" in capsys.readouterr().out
