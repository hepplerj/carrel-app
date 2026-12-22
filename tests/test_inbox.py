import json
from pathlib import Path

import pymupdf
import pytest
from conftest import make_image, make_item, make_page

from carrel import inbox, newspapers, web


def test_within_refuses_outside_and_traversal(tmp_path):
    root = tmp_path / "photos"
    make_image(root / "A/x.png")
    (tmp_path / "secret.png").write_bytes(b"x")
    assert inbox.within(root / "A/x.png", [root]) == (root / "A/x.png").resolve()
    assert inbox.within(root / "A/../../secret.png", [root]) is None
    assert inbox.within(tmp_path / "secret.png", [root]) is None


def test_subfolders_lists_one_level_without_files(tmp_path):
    root = tmp_path / "photos"
    make_image(root / "AHC/Box 10/IMG_1.jpeg")
    make_image(root / "AHC/Box 9/IMG_1.jpeg")
    (root / "AHC/.hidden").mkdir()
    make_image(root / "AHC/IMG_2.jpeg")
    assert inbox.subfolders([root], "AHC") == ["Box 9", "Box 10"]
    assert inbox.subfolders([root], "") == ["AHC"]
    assert inbox.subfolders([root], "../..") == []


def test_listing_is_one_folder_by_path_only(conn, tmp_path, monkeypatch):
    root = tmp_path / "photos"
    folder = root / "AHC/Barrett/Box 5/Folder 4"
    known = make_image(folder / "IMG_1.jpeg", color="red")
    make_image(folder / "IMG_10.jpeg", color="green")
    make_image(folder / "IMG_2.jpeg", color="blue")
    (folder / ".IMG_4.jpeg.icloud").write_bytes(b"")
    (folder / "IMG_5.heic").write_bytes(b"")
    (folder / "notes.txt").write_text("x")
    make_image(folder / "Sub/IMG_3.jpeg")
    make_page(conn, make_item(conn), known.resolve())
    monkeypatch.setattr(newspapers, "md5", lambda p: pytest.fail("listing read a file"))
    got = inbox.listing(conn, [root], "AHC/Barrett/Box 5/Folder 4")
    assert [f.path.name for f in got] == ["IMG_2.jpeg", "IMG_4.jpeg", "IMG_5.heic", "IMG_10.jpeg"]
    assert [f.icloud for f in got] == [False, True, False, False] and got[2].heic
    assert got[0].rel == "AHC/Barrett/Box 5/Folder 4/IMG_2.jpeg"
    assert got[0].guess["box"] == "5"


def test_relative_folder_from_a_pasted_path(tmp_path):
    root = tmp_path / "photos"
    make_image(root / "A/C/IMG_1.jpeg")
    assert inbox.relative(f"{root}/A/C/", [root]) == "A/C"
    assert inbox.relative(f"'{root}/A/C'", [root]) == "A/C"  # Finder's copied path, quoted
    assert inbox.relative(str(root), [root]) == ""
    assert inbox.relative(str(tmp_path), [root]) is None
    assert inbox.relative(f"{root}/A/C/IMG_1.jpeg", [root]) is None


def test_recent_groups_inbox_imports_by_folder(conn, tmp_path):
    root = tmp_path / "photos"
    a = make_image(root / "A/C/Box 1/IMG_1.jpeg", color="red")
    b = make_image(root / "A/C/Box 1/IMG_2.jpeg", color="blue")
    c = make_image(root / "A/D/IMG_3.jpeg", color="green")
    make_page(conn, make_item(conn, archive="Tropy era"), root / "A/X/IMG_9.jpeg")
    fields = {"archive": "A", "collection": "C"}
    inbox.add(conn, [root], [{"path": str(a), "angle": 0, "fields": fields},
                             {"path": str(b), "angle": 0, "fields": fields}], one_item=False, fields=web.EDITABLE)
    inbox.add(conn, [root], [{"path": str(c), "angle": 0, "fields": {"archive": "A", "collection": "D"}}],
              one_item=True, fields=web.EDITABLE)
    got = inbox.recent(conn, [root])
    assert sorted((r["folder"], r["archive"], r["collection"], r["count"]) for r in got) == [
        ("A/C/Box 1", "A", "C", 2), ("A/D", "A", "D", 1)]


def test_guess_uses_library_names_and_its_prefix_habit(conn, tmp_path):
    root = tmp_path / "photos"
    old = make_item(conn, archive="American Heritage Center, University of Wyoming",
                    collection="Brock Evans Papers", box="Box 36", folder="Folder 13 Subject Files")
    make_page(conn, old, root / "American Heritage Center/Brock Evans Papers/Box 36/Folder 13 Subject Files/IMG_9413.jpeg")
    assert inbox.guess(conn, ["American Heritage Center", "Brock Evans Papers", "Box 40", "Folder 2 Grazing"]) == {
        "archive": "American Heritage Center, University of Wyoming", "collection": "Brock Evans Papers",
        "box": "Box 40", "folder": "Folder 2 Grazing"}
    assert inbox.guess(conn, ["Montana State University", "Marlenee Papers", "Box 91", "Folder 10"]) == {
        "archive": "Montana State University", "collection": "Marlenee Papers", "box": "91", "folder": "Folder 10"}
    assert inbox.guess(conn, ["Odd"]) == {"archive": "Odd", "collection": "", "box": "", "folder": ""}


def test_guess_drops_prefixes_when_the_collection_does(conn, tmp_path):
    old = make_item(conn, archive="Montana State University Library", collection="Ron Marlenee Congressional Papers",
                    box="91", folder="10")
    make_page(conn, old, tmp_path / "Montana State University/Ron Marlenee Congressional Papers/Box 91/Folder 10/IMG_7010.jpeg")
    assert inbox.guess(conn, ["Montana State University", "Ron Marlenee Congressional Papers", "Box 92", "Folder 3"]) == {
        "archive": "Montana State University Library", "collection": "Ron Marlenee Congressional Papers",
        "box": "92", "folder": "3"}


def test_add_one_item_keeps_order_angle_and_fields(conn, tmp_path):
    root = tmp_path / "photos"
    a = make_image(root / "A/C/IMG_1.jpeg", color="red")
    b = make_image(root / "A/C/IMG_2.jpeg", color="blue")
    rows = [{"path": str(a), "angle": 90, "fields": {"archive": "A", "collection": "C", "date": "1979-03-01",
                                                       "creator": "Hatch;  Wallop", "bogus": "x"}},
            {"path": str(b), "angle": -90, "fields": {"archive": "A", "collection": "C"}}]
    [item_id] = inbox.add(conn, [root], rows, one_item=True, fields=web.EDITABLE)
    item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    assert (item["archive"], item["date"], item["creator"]) == ("A", "1979-03-01", "Hatch; Wallop")
    assert item["import_key"].startswith("inbox:")
    pages = conn.execute("SELECT path, angle, checksum FROM pages WHERE item_id=? ORDER BY position", (item_id,)).fetchall()
    assert [(Path(p).name, ang) for p, ang, _ in pages] == [("IMG_1.jpeg", 90), ("IMG_2.jpeg", 270)]
    assert all(c for _, _, c in pages)


def test_add_each_keeps_a_pdfs_pages_together(conn, tmp_path):
    root = tmp_path / "photos"
    pdf = root / "A/C/report.pdf"
    pdf.parent.mkdir(parents=True)
    with pymupdf.open() as doc:
        doc.new_page()
        doc.new_page()
        doc.new_page()
        doc.save(pdf)
    img = make_image(root / "A/C/IMG_1.jpeg")
    fields = {"archive": "A", "collection": "C"}
    ids = inbox.add(conn, [root], [{"path": str(pdf), "angle": 0, "fields": fields},
                                   {"path": str(img), "angle": 0, "fields": fields}],
                    one_item=False, fields=web.EDITABLE)
    assert [conn.execute("SELECT count(*) FROM pages WHERE item_id=?", (i,)).fetchone()[0] for i in ids] == [3, 1]


@pytest.mark.parametrize("case", ["outside", "missing", "icloud", "heic", "known", "renamed", "deleted", "twice",
                                  "no_collection"])
def test_add_refuses_and_writes_nothing(conn, tmp_path, case):
    root = tmp_path / "photos"
    ok = make_image(root / "A/C/IMG_1.jpeg")
    path = {"outside": make_image(tmp_path / "x.png"), "missing": root / "A/C/gone.jpeg",
            "icloud": root / "A/C/IMG_9.jpeg", "heic": root / "A/C/IMG_8.heic"}.get(case, ok)
    if case == "icloud":
        (root / "A/C/.IMG_9.jpeg.icloud").write_bytes(b"")
    if case == "heic":
        path.write_bytes(b"")
    if case == "known":
        make_page(conn, make_item(conn), ok.resolve())
    if case == "renamed":
        make_page(conn, make_item(conn), "/elsewhere/IMG_0001.jpeg", checksum=newspapers.md5(ok))
    if case == "deleted":
        conn.execute("INSERT INTO deleted_items (checksums) VALUES (?)", (json.dumps([newspapers.md5(ok)]),))
    rows = [{"path": str(path), "angle": 0,
             "fields": {"archive": "A", "collection": "" if case == "no_collection" else "C"}}]
    if case == "twice":
        rows = rows * 2
    before = conn.execute("SELECT count(*) FROM items").fetchone()[0]
    with pytest.raises(inbox.Refused):
        inbox.add(conn, [root], rows, one_item=True, fields=web.EDITABLE)
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == before


def test_known_paths_match_across_unicode_normalisation(conn, tmp_path):
    import unicodedata
    root = tmp_path / "photos"
    on_disk = make_image(root / unicodedata.normalize("NFD", "Doña Ana/C/IMG_1.jpeg"))
    make_page(conn, make_item(conn), unicodedata.normalize("NFC", str(on_disk.resolve())))
    assert inbox.listing(conn, [root], unicodedata.normalize("NFD", "Doña Ana/C")) == []
    with pytest.raises(inbox.Refused):
        inbox.add(conn, [root], [{"path": str(on_disk), "angle": 0, "fields": {"archive": "A", "collection": "C"}}],
                  one_item=True, fields=web.EDITABLE)


def test_one_item_refuses_mixed_provenance(conn, tmp_path):
    root = tmp_path / "photos"
    a = make_image(root / "A/C/Box 1/IMG_1.jpeg", color="red")
    b = make_image(root / "A/C/Box 2/IMG_2.jpeg", color="blue")
    rows = [{"path": str(a), "angle": 0, "fields": {"archive": "A", "collection": "C", "box": "1"}},
            {"path": str(b), "angle": 0, "fields": {"archive": "A", "collection": "C", "box": "2"}}]
    with pytest.raises(inbox.Refused, match="box"):
        inbox.add(conn, [root], rows, one_item=True, fields=web.EDITABLE)
    assert len(inbox.add(conn, [root], rows, one_item=False, fields=web.EDITABLE)) == 2


def test_before_write_runs_only_after_checks_pass(conn, tmp_path):
    root = tmp_path / "photos"
    img = make_image(root / "A/C/IMG_1.jpeg")
    calls = []
    with pytest.raises(inbox.Refused):
        inbox.add(conn, [root], [{"path": str(img), "angle": 0, "fields": {"archive": "A", "collection": ""}}],
                  one_item=True, fields=web.EDITABLE, before_write=lambda: calls.append(1))
    assert calls == []
    inbox.add(conn, [root], [{"path": str(img), "angle": 0, "fields": {"archive": "A", "collection": "C"}}],
              one_item=True, fields=web.EDITABLE, before_write=lambda: calls.append(1))
    assert calls == [1]


def test_a_root_reached_through_a_symlink_matches_pages_stored_either_way(conn, tmp_path):
    real = tmp_path / "real"
    make_image(real / "A/C/IMG_1.jpeg", color="red")
    make_image(real / "A/C/IMG_2.jpeg", color="blue")
    link = tmp_path / "link"
    link.symlink_to(real)
    make_page(conn, make_item(conn, import_key="inbox:x", archive="A", collection="C"), link / "A/C/IMG_1.jpeg")
    assert [f.path.name for f in inbox.listing(conn, [link], "A/C")] == ["IMG_2.jpeg"]
    assert [r["folder"] for r in inbox.recent(conn, [link])] == ["A/C"]


def test_walks_skip_app_packages_like_devonthink(conn, tmp_path):
    from carrel import files
    root = tmp_path / "photos"
    make_image(root / "A/Box 1/IMG_1.jpeg")
    make_image(root / "Sagebrush.dtBase2/Files.noindex/jpeg/0/IMG_2.jpeg")  # DEVONthink's own store
    assert inbox.subfolders([root], "") == ["A"]
    assert [r["folder"] for r in inbox.backlog(conn, [root])["folders"]] == ["A/Box 1"]
    assert list(files.build_index([root])) == ["img_1.jpeg"]


def test_an_offloaded_file_that_wont_read_asks_icloud_for_it(conn, tmp_path, monkeypatch):
    # Newer macOS offloads in place (no .icloud placeholder); reading such a "dataless" file can
    # fail with EDEADLK instead of downloading it.
    import errno
    root = tmp_path / "photos"
    img = make_image(root / "A/C/IMG_1.jpeg")
    def dataless(path):
        raise OSError(errno.EDEADLK, "Resource deadlock avoided")
    asked = []
    monkeypatch.setattr(newspapers, "_page_rows", dataless)
    monkeypatch.setattr(inbox.files, "request_download", asked.append)
    with pytest.raises(inbox.Refused, match="downloading from iCloud"):
        inbox.add(conn, [root], [{"path": str(img), "angle": 0, "fields": {"archive": "A", "collection": "C"}}],
                  one_item=True, fields=web.EDITABLE)
    assert len(asked) == 1
