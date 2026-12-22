import hashlib
import json

import pytest
from conftest import make_image
from pypdf import PdfWriter

from carrel import entities, files, importer, versions


def photo(path, checksum, **fields):
    return {"@type": "Photo", "path": str(path), "checksum": checksum, "mimetype": "image/png",
            "page": 0, "width": 400, "height": 300, "angle": 0, **fields}


def selection(x, y, w, h):
    return {"@type": "Selection", "x": x, "y": y, "width": w, "height": h, "angle": 0}


@pytest.fixture
def export(tmp_path):
    page = make_image(tmp_path / "scans" / "IMG_4242.png")
    letter = make_image(tmp_path / "scans" / "IMG_8233.png")
    pdf = tmp_path / "scans" / "scan.pdf"
    w = PdfWriter()
    w.add_blank_page(612, 792)
    w.add_blank_page(612, 792)
    w.write(pdf)
    graph = [
        {"@type": "Item", "title": "Letter from Darlington to Wallop", "type": "Correspondence",
         "creator": "Jim Darlington", "date": "1993-02-03", "coverage": "Wyoming",
         "source": "American Heritage Center, University of Wyoming",
         "collection": "Michael Wallop Papers", "box": "Box 99", "folder": "Folder Grasslanders",
         "tag": ["to-obsidian", "person/Mandy Arney", "gov/Forest Service", "theme/grasslands",
                 "legislation/Taylor Grazing Act"],
         "photo": [photo(letter, "letter", note=[
             {"@type": "Note", "markdown": {"@value": "Pencil note in margin."}},
             {"@type": "Note", "markdown": {"@value": "**TRANSCRIPTION**\n\nDear Mandy:"}},
         ])]},
        {"@type": "Item", "title": "For the Record", "type": "newspaper",
         "photo": [photo(page, "shared", selection=[selection(72, 702, 1029, 2717)])]},
        {"@type": "Item", "title": "Former Colo. Speaker Endorsed as BLM Head",
         "photo": [photo(page, "shared", selection=[selection(1115, 340, 922, 1156),
                                                    selection(10, 10, 2, 1)])]},
        {"@type": "Item", "title": "A Name Change",
         "photo": [photo(page, "shared", selection=[selection(2068, 1228, 997, 2786)])]},
        {"@type": "Item", "title": "Grazing Fees Rise", "type": "newspaper",
         "photo": [photo(pdf, "pdf", mimetype="application/pdf", page=0, width=1224, height=1584),
                   photo(pdf, "pdf", mimetype="application/pdf", page=1, width=1224, height=1584)]},
        {"@type": "Item", "title": "Offloaded by iCloud",
         "photo": [photo(tmp_path / "scans" / "gone.png", "gone")]},
        {"@type": "Item", "title": "No photos", "photo": []},
    ]
    path = tmp_path / "export.json"
    path.write_text(json.dumps({"@context": {}, "@graph": graph, "version": "1.17.3"}))
    return path


def item(conn, title):
    return conn.execute("SELECT * FROM items WHERE title=?", (title,)).fetchone()


def pages(conn, item_id):
    return conn.execute("SELECT * FROM pages WHERE item_id=? ORDER BY position", (item_id,)).fetchall()


def test_report_counts_and_skips(conn, export):
    report = importer.import_export(conn, export)
    assert report.added == 6 and report.present == 0
    assert dict(report.skipped) == {"No photos": "no photos"}
    assert [t for t, _ in report.missing] == ["Offloaded by iCloud"]
    assert report.missing[0][1].endswith("gone.png")
    page = pages(conn, item(conn, "Offloaded by iCloud")["id"])[0]
    assert page["missing"] == 1 and page["path"].endswith("gone.png")
    assert pages(conn, item(conn, "For the Record")["id"])[0]["missing"] == 0


def test_letter_fields_tags_notes_and_transcription(conn, export):
    importer.import_export(conn, export)
    letter = item(conn, "Letter from Darlington to Wallop")
    assert (letter["doc_type"], letter["creator"], letter["date"]) == ("letter", "Jim Darlington", "1993-02-03")
    assert letter["archive"] == "American Heritage Center, University of Wyoming"
    assert (letter["box"], letter["folder"]) == ("Box 99", "Folder Grasslanders")
    assert json.loads(letter["extra"]) == {"coverage": "Wyoming"}
    names = entities.accepted_names(conn, letter["id"])
    assert names["person"] == ["Mandy Arney"] and names["organization"] == ["Forest Service"]
    assert names["theme"] == ["grasslands"]
    tags = {r[0] for r in conn.execute("SELECT tag FROM tags WHERE item_id=?", (letter["id"],))}
    assert tags == {"to-obsidian", "legislation/Taylor Grazing Act"}
    assert versions.current_notes(conn, letter["id"]).startswith("Pencil note in margin.")
    transcription = versions.current_transcription(conn, letter["id"])
    assert (transcription["origin"], transcription["text"]) == ("tropy", "<!-- page 1 -->\n\nDear Mandy:")
    assert letter["transcribed"] == 1


def test_selections_become_cropped_pages_and_distinct_items(conn, export):
    importer.import_export(conn, export)
    crops = {}
    for title in ("For the Record", "Former Colo. Speaker Endorsed as BLM Head", "A Name Change"):
        [page] = pages(conn, item(conn, title)["id"])  # the 2x1 stray selection is dropped
        crops[title] = (page["crop_x"], page["crop_y"], page["crop_w"], page["crop_h"])
    assert crops["Former Colo. Speaker Endorsed as BLM Head"] == (1115, 340, 922, 1156)
    assert len(set(crops.values())) == 3


def test_pdf_pages_and_types(conn, export):
    importer.import_export(conn, export)
    pdf_item = item(conn, "Grazing Fees Rise")
    assert pdf_item["doc_type"] == "newspaper"
    assert [(p["pdf_page"], p["mimetype"]) for p in pages(conn, pdf_item["id"])] == \
        [(0, "application/pdf"), (1, "application/pdf")]
    assert item(conn, "A Name Change")["doc_type"] == ""


def test_reimport_adds_nothing_and_items_are_searchable(conn, export):
    importer.import_export(conn, export)
    again = importer.import_export(conn, export)
    assert (again.added, again.present) == (0, 6)
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 6
    hit = conn.execute("SELECT rowid FROM search WHERE search MATCH 'grasslanders'").fetchone()[0]
    assert hit == item(conn, "Letter from Darlington to Wallop")["id"]


def test_import_key_distinguishes_pdf_pages_and_crops():
    a = [{"checksum": "pdf", "page": 0, "path": "x"}]
    b = [{"checksum": "pdf", "page": 1, "path": "x"}]
    c = [{"checksum": "pdf", "page": 0, "path": "x", "selection": [selection(0, 0, 100, 100)]}]
    assert len({importer.import_key(p, "T") for p in (a, b, c)}) == 3


def test_items_sharing_an_uncropped_photo_are_all_imported(conn, tmp_path):
    scan = make_image(tmp_path / "scans" / "shared.png")
    graph = [{"@type": "Item", "title": title, "photo": [photo(scan, "shared")]}
             for title in ("A Mandate for Changes", "Always Right and Ready to Fight")]
    export = tmp_path / "shared.json"
    export.write_text(json.dumps({"@context": {}, "@graph": graph}))
    report = importer.import_export(conn, export)
    assert report.added == 2
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 2
    again = importer.import_export(conn, export)
    assert (again.added, again.present) == (0, 2)


def test_failed_item_is_rolled_back_and_retried(conn, export, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(versions, "save_notes", boom)  # only the letter has a note
    report = importer.import_export(conn, export)
    reasons = dict(report.skipped)
    assert report.added == 5
    assert reasons["Letter from Darlington to Wallop"].startswith("import failed:")
    assert item(conn, "Letter from Darlington to Wallop") is None
    assert conn.execute("SELECT count(*) FROM pages WHERE path LIKE '%IMG_8233%'").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 5

    monkeypatch.undo()
    retry = importer.import_export(conn, export)
    assert (retry.added, retry.present) == (1, 5)
    assert item(conn, "Letter from Darlington to Wallop") is not None


def test_failure_after_plain_items_keeps_them(conn, tmp_path, monkeypatch):
    def plain(title, name, tags=()):
        return {"@type": "Item", "title": title, "tag": list(tags),
                "photo": [photo(make_image(tmp_path / "scans" / name), name)]}

    graph = [plain("Plain one", "a.png"), plain("Plain two", "b.png"),
             plain("Tagged failure", "c.png", tags=["person/Boom"])]
    export = tmp_path / "plain.json"
    export.write_text(json.dumps({"@context": {}, "@graph": graph}))

    real_link = entities.link

    def link_or_fail(conn, item_id, kind, name, origin, accepted):
        if name == "Boom":
            raise RuntimeError("entity store locked")
        return real_link(conn, item_id, kind, name, origin, accepted)

    monkeypatch.setattr(entities, "link", link_or_fail)
    report = importer.import_export(conn, export)
    assert report.added == 2
    assert item(conn, "Plain one") is not None and item(conn, "Plain two") is not None
    assert dict(report.skipped)["Tagged failure"].startswith("import failed:")

    monkeypatch.undo()
    retry = importer.import_export(conn, export)
    assert (retry.added, retry.present) == (1, 2)


def test_photo_without_path_is_imported_as_missing(conn, tmp_path):
    scan = make_image(tmp_path / "scans" / "ok.png")
    graph = [{"@type": "Item", "title": "No path", "photo": [{"checksum": "x"}]},
             {"@type": "Item", "title": "Fine", "photo": [photo(scan, "ok")]}]
    export = tmp_path / "nopath.json"
    export.write_text(json.dumps({"@context": {}, "@graph": graph}))
    report = importer.import_export(conn, export)
    assert report.added == 2 and not report.skipped
    assert report.missing == [("No path", "(no path)")]
    page = pages(conn, item(conn, "No path")["id"])[0]
    assert page["path"] == "" and page["missing"] == 1


def stale_export(tmp_path, name="gone.png"):
    graph = [{"@type": "Item", "title": "Moved", "photo": [
        photo(tmp_path / "old" / "Coll" / name, "moved")]}]
    export = tmp_path / "stale.json"
    export.write_text(json.dumps({"@context": {}, "@graph": graph}))
    return export


def test_stale_path_is_relinked_under_a_root(conn, tmp_path):
    root = tmp_path / "root"
    moved = make_image(root / "Coll" / "gone.png")
    report = importer.import_export(conn, stale_export(tmp_path), photo_roots=[root])
    assert report.added == 1 and report.relinked == 1 and report.missing == []
    page = pages(conn, item(conn, "Moved")["id"])[0]
    assert page["path"] == str(moved) and page["missing"] == 0
    again = importer.import_export(conn, stale_export(tmp_path), photo_roots=[root])
    assert (again.added, again.present, again.relinked) == (0, 1, 0)


def test_relink_all_fixes_pages_once_the_file_appears(conn, tmp_path):
    root = tmp_path / "root"
    importer.import_export(conn, stale_export(tmp_path), photo_roots=[root])
    assert importer.relink_all(conn, [root]) == (0, 1)
    moved = make_image(root / "Coll" / "gone.png")
    assert importer.relink_all(conn, [root]) == (1, 0)
    page = pages(conn, item(conn, "Moved")["id"])[0]
    assert page["path"] == str(moved) and page["missing"] == 0


def moved_export(tmp_path, data, size=None, checksum=None):
    graph = [{"@type": "Item", "title": "Moved far", "photo": [
        photo(tmp_path / "old" / "gone.png", checksum or hashlib.md5(data).hexdigest(),
              size=len(data) if size is None else size)]}]
    export = tmp_path / "far.json"
    export.write_text(json.dumps({"@context": {}, "@graph": graph}))
    return export


def test_import_relinks_a_file_moved_to_an_unrelated_folder(conn, tmp_path):
    root = tmp_path / "root"
    (root / "Elsewhere").mkdir(parents=True)
    (root / "Elsewhere" / "gone.png").write_bytes(b"real")
    (root / "Other").mkdir()
    (root / "Other" / "gone.png").write_bytes(b"imposter")
    report = importer.import_export(conn, moved_export(tmp_path, b"real"), photo_roots=[root])
    assert report.added == 1 and report.relinked == 1 and report.missing == []
    page = pages(conn, item(conn, "Moved far")["id"])[0]
    assert page["path"] == str(root / "Elsewhere" / "gone.png") and page["missing"] == 0
    assert page["checksum"] == hashlib.md5(b"real").hexdigest() and page["size"] == 4


def test_empty_md5_is_stored_as_no_checksum(conn, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    importer.import_export(conn, moved_export(tmp_path, b"", checksum="d41d8cd98f00b204e9800998ecf8427e"),
                           photo_roots=[root])
    assert pages(conn, item(conn, "Moved far")["id"])[0]["checksum"] == ""


def test_relink_all_finds_a_moved_file_by_stored_checksum(conn, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    importer.import_export(conn, moved_export(tmp_path, b"real"), photo_roots=[root])
    assert importer.relink_all(conn, [root]) == (0, 1)
    (root / "x").mkdir()
    (root / "x" / "gone.png").write_bytes(b"real")
    assert importer.relink_all(conn, [root]) == (1, 0)


def test_index_is_built_once_per_run_and_only_when_needed(conn, tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    calls = []
    real = files.build_index
    monkeypatch.setattr(files, "build_index", lambda roots: (calls.append(1), real(roots))[1])
    graph = [{"@type": "Item", "title": f"M{i}", "photo": [photo(tmp_path / "old" / f"g{i}.png", f"c{i}")]}
             for i in range(3)]
    export = tmp_path / "many.json"
    export.write_text(json.dumps({"@context": {}, "@graph": graph}))
    importer.import_export(conn, export, photo_roots=[root])
    assert len(calls) == 1
    importer.relink_all(conn, [root])
    assert len(calls) == 2
    calls.clear()
    importer.import_export(conn, export, photo_roots=[root])  # all present
    assert calls == []


def test_relink_all_moves_pages_outside_the_roots_to_the_twin_inside(conn, tmp_path):
    from conftest import make_item, make_page
    old, root = tmp_path / "Dropbox" / "Sagebrush", tmp_path / "iCloud" / "Sagebrush"
    stale = make_image(old / "Cannon Papers" / "a.png")
    twin = make_image(root / "Cannon Papers" / "a.png")
    other = make_image(old / "Cannon Papers" / "b.png", size=(50, 50))
    make_image(root / "Cannon Papers" / "b.png", size=(400, 300))  # different file, same name
    inside = make_image(root / "Watt Papers" / "c.png")
    item = make_item(conn)
    p1 = make_page(conn, item, stale)
    p2 = make_page(conn, item, other)
    p3 = make_page(conn, item, inside)
    relinked, still = importer.relink_all(conn, (root,))
    paths = {r["id"]: r["path"] for r in conn.execute("SELECT id, path FROM pages")}
    assert paths[p1] == str(twin)          # moved to the identical file in the root
    assert paths[p2] == str(other)         # sizes differ: left alone
    assert paths[p3] == str(inside)        # already inside: untouched
    assert (relinked, still) == (1, 0)
    assert importer.relink_all(conn, (root,)) == (0, 0)  # idempotent


def test_deleted_items_are_not_reimported(conn, client, export, tmp_path):
    importer.import_export(conn, export, [tmp_path / "scans"])
    letter = item(conn, "Letter from Darlington to Wallop")
    client.post(f"/items/{letter['id']}/delete")
    report = importer.import_export(conn, export, [tmp_path / "scans"])
    assert report.added == 0 and item(conn, "Letter from Darlington to Wallop") is None
