import pymupdf
from conftest import make_image

from carrel import jobs, library, newspapers


def folder_with(tmp_path, *names):
    folder = tmp_path / "import-newspaper"
    folder.mkdir()
    for n, name in enumerate(names):
        if name.endswith(".pdf"):
            with pymupdf.open() as doc:
                doc.new_page(width=300, height=500)
                doc.new_page(width=300, height=500)
                doc.save(folder / name)
        elif name.endswith(".txt"):
            (folder / name).write_text("not a clipping")
        else:
            make_image(folder / name, color=(n * 20, 0, 0))  # distinct files, distinct checksums
    return folder


def test_names_parse_and_numbered_parts_join_one_item_in_order(conn, tmp_path):
    folder = folder_with(tmp_path, "The_Forum_1983_03_13_40-10.jpg", "The_Forum_1983_03_13_40.jpg",
                         "The_Forum_1983_03_13_40-2.jpg", "Grand_Forks_Herald_1985_04_05_5.jpg",
                         "notes.txt", "Clipping.jpg")
    plan = newspapers.plan(conn, folder)
    forum = next(c for c in plan.clippings if c.paper == "The Forum")
    assert (forum.date, forum.page) == ("1983-03-13", "40")
    assert [f.name for f in forum.files] == ["The_Forum_1983_03_13_40.jpg", "The_Forum_1983_03_13_40-2.jpg",
                                             "The_Forum_1983_03_13_40-10.jpg"]
    assert len(plan.clippings) == 2 and {p.name for p in plan.unparsed} == {"notes.txt", "Clipping.jpg"}


def test_page_prefix_names_and_numeric_page_order(conn, tmp_path):
    folder = folder_with(tmp_path, "Argus_Leader_1958_03_16_Page_19.jpg", "Argus_Leader_1958_03_16_Page_19-2.jpg",
                         "Argus_Leader_1958_03_16_Page_9.jpg")
    plan = newspapers.plan(conn, folder)
    assert [(c.paper, c.page, len(c.files)) for c in plan.clippings] == [("Argus Leader", "9", 1), ("Argus Leader", "19", 2)]
    assert "pages 9, 19" in newspapers.report(plan)
    assert newspapers.page_order("A2") < newspapers.page_order("A10") < newspapers.page_order("B1")


def test_browser_copy_suffix_is_another_clipping_of_the_page(conn, tmp_path):
    folder = folder_with(tmp_path, "Rapid_City_Journal_1982_04_16_2.jpg", "Rapid_City_Journal_1982_04_16_2 (1).jpg",
                         "Rapid_City_Journal_1982_04_16_2 (2).jpg")
    plan = newspapers.plan(conn, folder)
    assert [(c.page, [f.name for f in c.files]) for c in plan.clippings] == [
        ("2", ["Rapid_City_Journal_1982_04_16_2.jpg"]), ("2", ["Rapid_City_Journal_1982_04_16_2 (1).jpg"]),
        ("2", ["Rapid_City_Journal_1982_04_16_2 (2).jpg"])]
    assert not plan.unparsed and not plan.continuations()


def test_finder_copy_suffix_is_another_clipping_too(conn, tmp_path):
    folder = folder_with(tmp_path, "The_Forum_1979_07_15_7.jpg", "The_Forum_1979_07_15_7 copy.jpg",
                         "The_Forum_1979_07_15_7 copy 2.jpg", "The_Forum_1979_07_15_7 (1).jpg", "The_Forum_1979_07_15_1-2 copy.jpg",
                         "The_Forum_1979_07_15_7 2.jpg", "Argus_Leader_1980_01_18_Page_33 2.jpg")
    plan = newspapers.plan(conn, folder)
    assert not plan.unparsed
    assert sorted(f.name for c in plan.clippings for f in c.files if c.page == "7") == [
        "The_Forum_1979_07_15_7 (1).jpg", "The_Forum_1979_07_15_7 2.jpg", "The_Forum_1979_07_15_7 copy 2.jpg",
        "The_Forum_1979_07_15_7 copy.jpg", "The_Forum_1979_07_15_7.jpg"]
    assert len([c for c in plan.clippings if c.page == "7"]) == 5  # five articles, not one
    assert [c.page for c in plan.clippings if c.paper == "Argus Leader"] == ["33"]


def test_same_issue_other_pages_are_flagged_not_merged(conn, tmp_path):
    folder = folder_with(tmp_path, "The_Forum_1983_03_13_1.jpg", "The_Forum_1983_03_13_8.jpg",
                         "The_Forum_1983_03_14_1.jpg")
    plan = newspapers.plan(conn, folder)
    assert len(plan.clippings) == 3
    [group] = plan.continuations()
    assert [c.page for c in group] == ["1", "8"]
    assert "possible continuation: The Forum 1983-03-13, pages 1, 8" in newspapers.report(plan)


def test_add_creates_untitled_newspaper_items_and_skips_them_next_time(conn, tmp_path):
    folder = folder_with(tmp_path, "The_Jamestown_Sun_1983_04_02_4.jpg", "The_Jamestown_Sun_1983_04_02_4-2.jpg",
                         "Grand_Forks_Herald_1985_04_05_5.pdf")
    plan = newspapers.plan(conn, folder)
    ids = [newspapers.add(conn, c, "Newspapers.com") for c in plan.clippings]
    herald, sun = (library.item_row(conn, i) for i in ids)
    assert (sun["title"], sun["doc_type"], sun["date"], sun["publisher"], sun["collection"], sun["page"]) == \
        ("", "newspaper", "1983-04-02", "The Jamestown Sun", "Newspapers.com", "4")
    pages = conn.execute("SELECT position, path, pdf_page FROM pages WHERE item_id=? ORDER BY position",
                         (herald["id"],)).fetchall()
    assert [(p["position"], p["pdf_page"]) for p in pages] == [(1, 0), (2, 1)]  # each PDF page is a page
    assert conn.execute("SELECT count(*) FROM pages WHERE item_id=?", (sun["id"],)).fetchone()[0] == 2
    assert all(c.status == "present" for c in newspapers.plan(conn, folder).clippings)

    # Gemini fills the empty title (and byline) from the transcription.
    jobs.merge_result(conn, sun["id"], "<!-- page 1 -->\n\nFWS wetland acreage", {"title": "FWS wetland acreage isn't as much as described", "author": "John Sidle"})
    sun = library.item_row(conn, sun["id"])
    assert (sun["title"], sun["creator"]) == ("FWS wetland acreage isn't as much as described", "John Sidle")
