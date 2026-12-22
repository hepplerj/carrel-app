"""Importing a collection catalogued only in Obsidian source notes."""

import json

import pymupdf
from conftest import make_image, make_item, make_page

from carrel import entities, files, obsidian, versions

SOURCE = "Folder 4 Department of Ag: Livestock - Cattle Prices - Correspondence, Box 5, Frank Barrett Papers, American Heritage Center, University of Wyoming"


def note(d, stem, scan, extra="", body=""):
    (d / f"{stem}.md").write_text(f"""---
title: Letter from Fuller to Barrett
author:
  - "[[D. E. Fuller]]"
recipient:
  - "[[Frank Barrett 1]]"
source: "{SOURCE}"
date: 1953-09-03
people:
themes:
  - "[[grazing permits]]"
tags:
  - to-do
  - source/primary/letter
  - project/sagebrush
{extra}---

## Images

![[{scan}]]
## Notes
{body}

## Connections


## Initial Observations / Questions


## Transcription

""")


def two_page_pdf(path):
    with pymupdf.open() as doc:
        doc.new_page(width=612, height=792)
        doc.new_page(width=612, height=792)
        doc.save(path)
    return path


def setup(tmp_path):
    vault, photos = tmp_path / "05 Sources", tmp_path / "photos" / "Frank Barrett Papers"
    vault.mkdir()
    photos.mkdir(parents=True)
    (vault / "Carrel").mkdir()  # Carrel's own notes live here and are ignored
    two_page_pdf(photos / "IMG_9593.pdf")
    note(vault, "Letter from Fuller to Barrett 1953-09-03", "IMG_9593.pdf", body="Fuller wants higher cattle prices.")
    note(vault, "Letter from Fuller to Barrett 1953-09-03 1", "IMG_9593.pdf")  # Obsidian duplicate
    note(vault, "Letter lost", "IMG_0000.pdf")
    (vault / "Unrelated.md").write_text("---\nsource: \"Box 1, Some Other Papers\"\n---\n![[x.pdf]]\n")
    return vault, files.build_index([tmp_path / "photos"])


def test_dry_run_then_apply_then_rerun(tmp_path, conn):
    vault, index = setup(tmp_path)
    found = obsidian.plan(conn, vault, "Frank Barrett Papers", index)
    assert {s.note.stem: s.status for s in found} == {
        "Letter from Fuller to Barrett 1953-09-03": "new", "Letter from Fuller to Barrett 1953-09-03 1": "duplicate",
        "Letter lost": "missing files"}
    text = obsidian.report(found, "Frank Barrett Papers")
    assert "1 new" in text and "1 duplicate" in text and "not found: Letter lost: IMG_0000.pdf" in text

    item_id = obsidian.add(conn, next(s for s in found if s.status == "new"))
    item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    assert (item["title"], item["creator"], item["recipient"], item["date"], item["doc_type"]) == (
        "Letter from Fuller to Barrett", "D. E. Fuller", "Frank Barrett", "1953-09-03", "letter")
    assert (item["box"], item["collection"], item["archive"]) == ("5", "Frank Barrett Papers",
                                                                   "American Heritage Center, University of Wyoming")
    assert item["folder"] == "Folder 4 Department of Ag: Livestock - Cattle Prices - Correspondence"
    assert json.loads(item["extra"]) == {"obsidian_note": "Letter from Fuller to Barrett 1953-09-03.md"}
    assert [r["pdf_page"] for r in conn.execute("SELECT pdf_page FROM pages WHERE item_id=? ORDER BY position", (item_id,))] == [0, 1]
    assert entities.accepted_names(conn, item_id)["theme"] == ["grazing permits"]
    assert versions.current_notes(conn, item_id) == "### Content\nFuller wants higher cattle prices."
    assert versions.current_transcription(conn, item_id) is None  # empty Transcription section: none
    again = obsidian.plan(conn, vault, "Frank Barrett Papers", index)
    assert [s.status for s in again if s.note.stem.endswith("09-03")] == ["present"]


def test_scans_already_in_carrel_are_not_imported_again(tmp_path, conn):
    vault, index = setup(tmp_path)
    existing = make_item(conn, title="From Tropy")
    make_page(conn, existing, (tmp_path / "photos" / "Frank Barrett Papers" / "IMG_9593.pdf").resolve(), mimetype="application/pdf")
    found = obsidian.plan(conn, vault, "Frank Barrett Papers", index)
    assert next(s for s in found if s.note.stem.endswith("09-03")).status == "present"


def test_hand_transcription_and_split_source():
    assert obsidian.split_source("Folder 7 Forest Bill, Frank Barrett Papers, American Heritage Center", "Frank Barrett Papers") == \
        {"folder": "Folder 7 Forest Bill", "box": "", "archive": "American Heritage Center"}
    assert obsidian.name("[[Lloyd Krause 1]]") == "Lloyd Krause" and obsidian.name("Frank Barrett") == "Frank Barrett"


def test_a_hand_transcription_comes_along(tmp_path, conn):
    vault, index = setup(tmp_path)
    path = vault / "Letter from Fuller to Barrett 1953-09-03.md"
    path.write_text(path.read_text().replace("## Transcription\n", "## Transcription\nDear Senator Barrett:\n"))
    s = next(s for s in obsidian.plan(conn, vault, "Frank Barrett Papers", index) if s.status == "new")
    item_id = obsidian.add(conn, s)
    v = versions.current_transcription(conn, item_id)
    assert (v["text"].strip(), v["origin"]) == ("Dear Senator Barrett:", "user")


def test_a_mistyped_collection_gets_suggestions(tmp_path):
    vault, _ = setup(tmp_path)
    assert obsidian.close_names(vault, "Frank Barret Papers") == ["Frank Barrett Papers"]


def test_later_template_source_cleanup_and_filing_under_another_name(tmp_path, conn):
    vault, index = setup(tmp_path)
    (vault / "A Cattlemans Future.md").write_text("""---
title: A Cattlemans Future in the Welfare State
creator:
  - "[[Jim Riley]]"
publication:
  - "[[The Cattleman]]"
source: Folder National Grasslands, 1980, Box 315, National Cattlemen's Association records, 1898-1990, Collection Number 01713, American Heritage Center, University of Wyoming
date: 1980-06-10
organization:
  - "[[North Dakota Stockmens Association]]"
tags:
  - source/archival
---
## Images

![[IMG_9593.pdf]]
## Notes

## Supporting Evidence
Riley's welfare-state framing.

## Related Concepts

""")
    [s] = obsidian.plan(conn, vault, "National Cattlemen's Association records", index,
                        store_as="National Cattlemen's Association Records")
    f = s.fields
    assert (f["creator"], f["publisher"], f["collection"]) == ("Jim Riley", "The Cattleman", "National Cattlemen's Association Records")
    assert (f["folder"], f["box"], f["archive"]) == ("Folder National Grasslands, 1980", "315",
                                                    "American Heritage Center, University of Wyoming")
    assert s.notes == "### Supporting Evidence\nRiley's welfare-state framing."
    assert s.entities["organization"] == ["North Dakota Stockmens Association"]


def test_same_title_and_date_counts_as_already_in_carrel(tmp_path, conn):
    vault, index = setup(tmp_path)
    make_item(conn, title="Letter from Fuller to Barrett", date="1953-09-03")  # e.g. the Tropy copy
    found = obsidian.plan(conn, vault, "Frank Barrett Papers", index)
    assert next(s for s in found if s.note.stem.endswith("09-03")).status == "present"


def test_undated_note_with_a_known_title_is_probably_present(tmp_path, conn):
    vault, index = setup(tmp_path)
    path = vault / "Letter from Fuller to Barrett 1953-09-03.md"
    path.write_text(path.read_text().replace("date: 1953-09-03\n", "date:\n"))
    make_item(conn, title="Letter from Fuller to Barrett", date="")
    found = obsidian.plan(conn, vault, "Frank Barrett Papers", index)
    s = next(s for s in found if s.note.stem.endswith("09-03"))
    assert s.status == "probably present"
    assert "probably in Carrel: Letter from Fuller to Barrett 1953-09-03" in obsidian.report(found, "Frank Barrett Papers")


def test_only_scans_count_as_embeds(tmp_path, conn):
    vault, index = setup(tmp_path)
    path = vault / "Letter from Fuller to Barrett 1953-09-03.md"
    path.write_text(path.read_text().replace("![[IMG_9593.pdf]]", "![[Sagebrush Notecards.base]]\n![[IMG_9593.pdf]]"))
    s = next(s for s in obsidian.plan(conn, vault, "Frank Barrett Papers", index) if s.note.stem.endswith("09-03"))
    assert s.embeds == ["IMG_9593.pdf"] and s.status == "new"
