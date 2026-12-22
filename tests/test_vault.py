import json
import re

import pytest
import yaml
from conftest import make_item, make_page

from carrel import entities, vault, versions

KW = dict(port=5055, project="sagebrush")
LETTER_KEYS = ["title", "author", "recipient", "source", "date", "people", "organization",
               "locations", "themes", "tags", "item", "carrel", "carrel_id", "added", "transcribed", "processed"]


def frontmatter(text):
    return yaml.safe_load(text.split("---\n")[1])


def letter(conn):
    item_id = make_item(
        conn, title="Letter from Darlington to Wallop", doc_type="letter", creator="Jim Darlington",
        recipient="Mandy Arney", date="1993-02-03",
        archive="American Heritage Center, University of Wyoming",
        collection="Michael Wallop Papers", box="Box 99", folder="Folder Grasslanders",
    )
    make_page(conn, item_id, "/iCloud/Box 99/IMG_8233.jpeg")
    entities.link(conn, item_id, "theme", "grasslands", "tropy", accepted=True)
    entities.suggest(conn, item_id, "place", "Old West")  # pending: must not appear
    versions.add_transcription(
        conn, item_id, "<!-- page 1 -->\n\nDear Mandy:", origin="gemini",
        page_models=["gemini-3.8-flash"], prompt_id=versions.save_prompt(conn, "SECRET PROMPT"),
        pipeline_version="abc1234",
    )
    versions.save_notes(conn, item_id, "Grazing fee numbers for 1990-92.")
    return item_id


def test_render_letter(conn):
    item_id = letter(conn)
    text = vault.render(conn, item_id, **KW)
    fm = frontmatter(text)
    assert list(fm) == LETTER_KEYS
    assert fm["author"] == ["[[Jim Darlington]]"] and fm["recipient"] == ["[[Mandy Arney]]"]
    assert fm["source"] == ("Folder Grasslanders, Box 99, Michael Wallop Papers, "
                            "American Heritage Center, University of Wyoming")
    assert str(fm["date"]) == "1993-02-03"
    assert fm["themes"] == ["[[grasslands]]"] and fm["locations"] is None
    assert fm["tags"] == ["to-do", "source/primary/letter", "project/sagebrush"]
    assert fm["item"] == "/iCloud/Box 99/IMG_8233.jpeg"  # outside home: left as it is
    assert fm["carrel"] == f"[Open in Carrel](http://127.0.0.1:5055/items/{item_id})"
    assert fm["transcribed"] is True and fm["processed"] is False
    body = text.split("---\n", 2)[2]
    assert body.startswith("\n## Notes\n\nGrazing fee numbers for 1990-92.")
    assert body.endswith("## Transcription\n\n<!-- page 1 -->\n\nDear Mandy:\n")
    for leak in ("SECRET PROMPT", "gemini-3.8-flash", "abc1234"):
        assert leak not in text  # provenance stays in Carrel


def test_render_other_templates(conn):
    news = make_item(conn, title="Grazing Fees Rise", doc_type="newspaper", creator="Ed Vogel",
                     publisher="Nevada Appeal", box="347")
    fm = frontmatter(vault.render(conn, news, **KW))
    assert list(fm)[:4] == ["title", "creator", "publication", "source"]
    assert fm["creator"] == ["[[Ed Vogel]]"] and fm["publication"] == "Nevada Appeal"
    assert fm["source"] == "Box 347"
    assert fm["tags"] == ["to-do", "source/primary/newspaper", "project/sagebrush"]
    other = make_item(conn, title="1965 Resolutions", doc_type="newsletter", date="ca. 1965")
    fm = frontmatter(vault.render(conn, other, port=5055, project=""))
    assert fm["tags"] == ["source/archival", "to-do"]
    assert fm["date"] == "ca. 1965" and fm["item"] is None and fm["transcribed"] is False


def test_filename_collisions_and_unsafe_characters(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    a = make_item(conn, title="Letter from Darlington to Wallop", date="1993-02-03")
    b = make_item(conn, title="Letter from Darlington to Wallop", date="1993-01-29")
    c = make_item(conn, title="Letter from Darlington to Wallop", date="1993-01-29")
    d = make_item(conn, title='Re: "Who owns the West?" [draft] #2 / ^notes', date="")
    names = [vault.send(conn, i, vault_dir, **KW).name for i in (a, b, c, d)]
    assert names[:3] == ["Letter from Darlington to Wallop 19930203.md",
                         "Letter from Darlington to Wallop 19930129.md",
                         "Letter from Darlington to Wallop 19930129 (2).md"]
    assert not re.search(r'[\\/:*?"<>|#^\[\]]', names[3])
    assert names[3].startswith("Re- -Who owns the West")
    assert all((vault_dir / n).exists() for n in names)


def test_compact_date():
    assert [vault.compact_date(d) for d in ("1990-02-23", "1968-11-7", "1981-09", "c1977", "Spring 1981", "8/12 [no year]", "", None)] == \
        ["19900223", "19681107", "198109", "1977", "1981", "", "", ""]


def test_summary_under_its_own_heading_above_notes(conn):
    item_id = make_item(conn, title="Hearing", summary="Ranchers object to the fee increase.")
    text = vault.render(conn, item_id, port=5055, project="")
    assert "---\n\n## Summary\n\nRanchers object to the fee increase.\n\n## Notes" in text
    assert "summary" not in frontmatter(text)
    assert "## Summary" not in vault.render(conn, make_item(conn, title="Bare"), port=5055, project="")


def test_send_fixes_the_name_and_sync_rewrites(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    item_id = letter(conn)
    assert vault.sync(conn, item_id, vault_dir, **KW) is None  # never sent: nothing written
    path = vault.send(conn, item_id, vault_dir, **KW)
    conn.execute("UPDATE items SET title='Renamed letter' WHERE id=?", (item_id,))
    conn.commit()
    assert vault.sync(conn, item_id, vault_dir, **KW) == path
    assert frontmatter(path.read_text())["title"] == "Renamed letter"
    assert list(vault_dir.iterdir()) == [path]  # no temp files left behind


def test_conflict_guard(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    item_id = letter(conn)
    path = vault.send(conn, item_id, vault_dir, **KW)
    path.write_text(path.read_text().replace("Grazing fee numbers", "Edited in Obsidian"))
    vault.sync(conn, item_id, vault_dir, **KW)  # Notes are the vault's: no conflict, and kept
    assert "Edited in Obsidian" in path.read_text()
    path.write_text(path.read_text().replace("Dear Mandy:", "Dear Mandy, edited:"))
    with pytest.raises(vault.Conflict):
        vault.sync(conn, item_id, vault_dir, **KW)
    assert vault.sync_safely(conn, item_id, vault_dir, **KW) is False
    assert conn.execute("SELECT vault_conflict FROM items WHERE id=?", (item_id,)).fetchone()[0] == 1
    assert "Dear Mandy, edited:" in path.read_text()  # untouched


def test_resolve_conflict_either_way(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    item_id = letter(conn)
    path = vault.send(conn, item_id, vault_dir, **KW)
    path.write_text(path.read_text().replace("Dear Mandy:", "Dear Mandy, edited:"))
    vault.keep_vault_version(conn, item_id, vault_dir, **KW)
    assert versions.current_transcription(conn, item_id)["text"].endswith("Dear Mandy, edited:")
    assert conn.execute("SELECT vault_conflict FROM items WHERE id=?", (item_id,)).fetchone()[0] == 0
    assert vault.sync(conn, item_id, vault_dir, **KW) == path  # fingerprint matches again
    path.write_text(path.read_text().replace("Dear Mandy, edited:", "scribbled over"))
    vault.sync(conn, item_id, vault_dir, force=True, **KW)
    assert "Dear Mandy, edited:" in path.read_text() and "scribbled" not in path.read_text()


def test_keep_vault_version_keeps_text_after_level_two_headings(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    item_id = letter(conn)
    path = vault.send(conn, item_id, vault_dir, **KW)
    path.write_text(path.read_text().replace("<!-- page 1 -->\n\nDear Mandy:",
                                             "<!-- page 1 -->\n\n## Heading\n\nDear Mandy:"))
    vault.keep_vault_version(conn, item_id, vault_dir, **KW)
    transcription = versions.current_transcription(conn, item_id)["text"]
    assert "## Heading" in transcription and "Dear Mandy:" in transcription


def test_keep_vault_version_unsent_and_deleted_files(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    unsent = letter(conn)
    with pytest.raises(ValueError):
        vault.keep_vault_version(conn, unsent, vault_dir, **KW)
    sent = make_item(conn, title="Sent letter", doc_type="letter")
    path = vault.send(conn, sent, vault_dir, **KW)
    path.unlink()  # deleted in Obsidian
    vault.keep_vault_version(conn, sent, vault_dir, **KW)  # no exception
    assert path.exists()
    assert conn.execute("SELECT vault_conflict FROM items WHERE id=?", (sent,)).fetchone()[0] == 0


def test_keep_vault_with_only_a_title_edit_keeps_the_reviewed_version(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    item_id = letter(conn)
    versions.mark_reviewed(conn, item_id)
    before = versions.current_transcription(conn, item_id)["id"]
    path = vault.send(conn, item_id, vault_dir, **KW)
    path.write_text(path.read_text().replace("title: ", "title: Edited ", 1))
    vault.keep_vault_version(conn, item_id, vault_dir, **KW)
    current = versions.current_transcription(conn, item_id)
    assert current["id"] == before and current["reviewed"] == 1


def test_bare_carriage_return_is_not_a_conflict(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    item_id = make_item(conn, title="CR letter")
    versions.save_notes(conn, item_id, "a\rb")
    vault.send(conn, item_id, vault_dir, **KW)
    vault.sync(conn, item_id, vault_dir, **KW)  # no Conflict


OLD_HIGHLIGHTS = ("> the grasslands bill is dead\n\n[[grasslands]] · p. 1 · [[#^lead-abc123|in context]]\n\n"
                  "Wallop gave up.")


def test_a_highlights_section_carrel_wrote_before_44_stays_as_it_is(conn, tmp_path):
    """Issue #44: Carrel no longer writes ## Highlights. A note it wrote one into, recorded with three section
    hashes (Summary, Highlights, Transcription), keeps that section untouched as Jason's text, with no conflict."""
    item_id = letter(conn)
    versions.edit_transcription(conn, item_id, "<!-- page 1 -->\n\nDear Mandy: the grasslands bill is dead. ^lead-abc123")
    assert "## Highlights" not in vault.render(conn, item_id, **KW)
    vault_dir = tmp_path / "vault"
    path = vault.send(conn, item_id, vault_dir, **KW)
    # The note as the code before #44 left it: Highlights between Notes and Transcription, and its hash recorded.
    path.write_text(path.read_text().replace("## Transcription", f"## Highlights\n\n{OLD_HIGHLIGHTS}\n\n## Transcription"))
    summary, transcription = json.loads(conn.execute(
        "SELECT vault_fingerprint FROM items WHERE id=?", (item_id,)).fetchone()[0][6:])
    conn.execute("UPDATE items SET vault_fingerprint=? WHERE id=?",
                 ("owned:" + json.dumps([summary, vault._hash(OLD_HIGHLIGHTS), transcription]), item_id))
    conn.commit()
    section = f"## Highlights\n\n{OLD_HIGHLIGHTS}\n\n## Transcription"

    versions.edit_transcription(conn, item_id, "<!-- page 1 -->\n\nDear Mandy: the bill is dead. ^lead-abc123")
    conn.execute("UPDATE items SET summary='Wallop drops the bill.' WHERE id=?", (item_id,))
    conn.commit()
    assert vault.sync_safely(conn, item_id, vault_dir, **KW)  # Carrel's sections change around it
    text = path.read_text()
    assert text.count("## Highlights") == 1 and section in text
    assert "## Summary\n\nWallop drops the bill." in text and text.endswith("Dear Mandy: the bill is dead. ^lead-abc123\n")
    assert vault.sync_safely(conn, item_id, vault_dir, **KW)  # nothing new: the note is left byte for byte
    assert path.read_text() == text

    path.write_text(text.replace("Wallop gave up.", "Wallop gave up, then came back."))  # Jason's to edit now
    versions.edit_transcription(conn, item_id, "<!-- page 1 -->\n\nDear Mandy: dead. ^lead-abc123")
    assert vault.sync_safely(conn, item_id, vault_dir, **KW)
    text = path.read_text()
    assert "Wallop gave up, then came back." in text and text.endswith("Dear Mandy: dead. ^lead-abc123\n")
    assert conn.execute("SELECT vault_conflict FROM items WHERE id=?", (item_id,)).fetchone()[0] == 0
    assert not (vault_dir / "Carrel" / "Themes").exists()


HAND_NOTE = """---
title: Memorandum from Callison
creator: "[[Charlie Callison]]"
publication:
source: Folder Sagebrush Rebellion, Box 4
date: 1981-12-02
people:
  - "[[Someone I Added]]"
lat: 41.1
item:
tags:
  - source/archival
  - source/memorandum
added: September 18, 2025
---


## Images
![[IMG_8469.jpeg]]

## Notes
My own reading of it, see [[Sagebrush MOC]].

```base
filters:
  - file.hasLink(this.file)
```

## Initial Observations / Questions
Who got this?

## Transcription
"""


def test_adopting_a_hand_made_note_changes_only_carrels_parts(conn, tmp_path):
    item_id = letter(conn)
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    path = vault_dir / "19811202 Memorandum from Callison.md"
    path.write_text(HAND_NOTE)
    conn.execute("UPDATE items SET vault_filename=? WHERE id=?", (path.name, item_id))
    vault.sync(conn, item_id, vault_dir, **KW)
    text = path.read_text()
    body_before = HAND_NOTE.split("---\n", 2)[2].split("## Transcription")[0]
    assert text.split("---\n", 2)[2].startswith(body_before)  # everything above Transcription, byte for byte
    assert text.endswith("## Transcription\n\n<!-- page 1 -->\n\nDear Mandy:\n")
    fm = frontmatter(text)
    assert fm["title"] == "Letter from Darlington to Wallop" and fm["date"].isoformat() == "1993-02-03"
    assert fm["people"] == ["[[Someone I Added]]"] and fm["lat"] == 41.1  # kept
    assert fm["tags"][:2] == ["source/archival", "source/memorandum"] and "project/sagebrush" in fm["tags"]
    assert fm["themes"] == ["[[grasslands]]"] and fm["author"] == ["[[Jim Darlington]]"]
    assert fm["creator"] == "[[Charlie Callison]]"  # not a field letters get from Carrel: left alone
    assert fm["carrel_id"] == item_id
    assert vault.sync(conn, item_id, vault_dir, **KW) == path and path.read_text() == text  # settled


def test_adopting_a_note_with_its_own_transcription_is_a_conflict(conn, tmp_path):
    item_id = letter(conn)
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    path = vault_dir / "Hand.md"
    path.write_text(HAND_NOTE + "\nMy hand transcription.\n")
    conn.execute("UPDATE items SET vault_filename=? WHERE id=?", (path.name, item_id))
    assert vault.sync_safely(conn, item_id, vault_dir, **KW) is False
    assert path.read_text() == HAND_NOTE + "\nMy hand transcription.\n"
    vault.keep_vault_version(conn, item_id, vault_dir, **KW)
    assert versions.current_transcription(conn, item_id)["text"] == "My hand transcription."


def test_merge_adds_carrels_sections_where_they_belong():
    rendered = "---\ntitle: \"T\"\n---\n\n## Summary\n\nS.\n\n## Notes\n\nN.\n\n## Transcription\n\nX\n"
    merged = vault.merge("---\ntitle: old\nmine: 1\n---\n# Notes\n\nMine.\n", rendered)
    assert merged == "---\ntitle: \"T\"\nmine: 1\n---\n## Summary\n\nS.\n\n# Notes\n\nMine.\n\n## Transcription\n\nX\n"
    assert vault.merge("No frontmatter.", rendered).endswith("No frontmatter.\n\n## Summary\n\nS.\n\n## Transcription\n\nX\n")


def test_frontmatter_lists_keep_their_indentation():
    merged = vault.merge_frontmatter("tags:\n- source/archival\npeople:\n  - \"[[A]]\"", "tags:\n  - to-do\npeople:\n  - \"[[B]]\"")
    assert merged == "tags:\n- source/archival\n- to-do\npeople:\n  - \"[[A]]\"\n  - \"[[B]]\""


def test_a_hand_transcription_carrel_never_wrote_is_never_overwritten(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    item_id = make_item(conn, title="Memorandum from Callison")
    path = vault_dir / "Hand.md"
    path.write_text(HAND_NOTE + "\nMy hand transcription.\n")
    conn.execute("UPDATE items SET vault_filename=? WHERE id=?", (path.name, item_id))
    vault.sync(conn, item_id, vault_dir, **KW)  # Carrel has no transcription: the note's stays
    versions.add_transcription(conn, item_id, "Gemini's text.", origin="gemini")
    with pytest.raises(vault.Conflict):
        vault.sync(conn, item_id, vault_dir, **KW)
    assert "My hand transcription." in path.read_text()


def test_adopting_brings_the_hand_transcription_into_carrel(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    item_id = make_item(conn, title="Memorandum from Callison")
    path = vault_dir / "Hand.md"
    path.write_text(HAND_NOTE + "\nMy hand transcription.\n")
    assert vault.adopt(conn, path, item_id, vault_dir, **KW)
    current = versions.current_transcription(conn, item_id)
    assert current["text"] == "My hand transcription." and current["origin"] == "user"
    assert path.read_text().endswith("## Transcription\n\nMy hand transcription.\n")
    versions.add_transcription(conn, item_id, "Gemini's text.", origin="gemini")
    vault.sync(conn, item_id, vault_dir, **KW)  # Carrel wrote that text: a newer version replaces it
    assert path.read_text().endswith("Gemini's text.\n")


def test_notes_adopted_by_the_first_merging_version_are_read_right(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    ours, hand = make_item(conn, title="Ours"), make_item(conn, title="Hand")
    versions.add_transcription(conn, ours, "Carrel's old text.", origin="gemini")
    for item_id, text in ((ours, "Carrel's old text."), (hand, "My hand transcription.")):
        (vault_dir / f"{item_id}.md").write_text(HAND_NOTE + f"\n{text}\n")
        conn.execute("UPDATE items SET vault_filename=?, vault_fingerprint='owned:abc' WHERE id=?", (f"{item_id}.md", item_id))
    for item_id in (ours, hand):
        versions.add_transcription(conn, item_id, "Newer text.", origin="gemini")
    vault.sync(conn, ours, vault_dir, **KW)  # Carrel has the vault's text in its history: replaced
    assert (vault_dir / f"{ours}.md").read_text().endswith("Newer text.\n")
    with pytest.raises(vault.Conflict):  # never Carrel's: kept
        vault.sync(conn, hand, vault_dir, **KW)


def test_a_reviewed_pick_wins_over_a_sure_match_for_the_same_item(conn, tmp_path):
    item_id = make_item(conn, title="Too many demand", date="1980-01-02")
    found = [{"note": tmp_path / name, "title": "Too many demand", "date": "1980-01-02", "how": "same title and date",
              "ids": [item_id], "source": ""} for name in ("Too many demand.md", "Too many demand 1.md")]
    sure, review = vault.plan_adoption(conn, found)
    assert sure == [] and len(review) == 2  # two sure notes for one item: both for review
    sure, review = vault.plan_adoption(conn, found, {"Too many demand 1.md": item_id})
    assert sure == [(tmp_path / "Too many demand 1.md", item_id)] and review[0]["note"].name == "Too many demand.md"
    sure, review = vault.plan_adoption(conn, found, {"Too many demand.md": None, "Too many demand 1.md": None})
    assert sure == [] and {r["reason"] for r in review} == {"left blank in the review sheet"}


def test_an_untitled_clipping_is_named_for_its_paper(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    clip = make_item(conn, title="Untitled", doc_type="newspaper", publisher="The Forum", date="1980-01-25")
    bare = make_item(conn, title="Untitled", doc_type="letter", date="1980-01-25")
    assert vault.send(conn, clip, vault_dir, **KW).name == "The Forum clipping 19800125.md"
    assert vault.send(conn, bare, vault_dir, **KW).name == "Untitled 19800125.md"


def test_item_path_is_portable(monkeypatch, tmp_path):
    monkeypatch.setattr(vault, "HOME", tmp_path)
    icloud = tmp_path / "Library/Mobile Documents/com~apple~CloudDocs"
    assert vault.portable(str(icloud / "30. Research/10.03 Sagebrush/a.jpg")) == "30. Research/10.03 Sagebrush/a.jpg"
    assert vault.portable(str(tmp_path / "work/shortgrass/b.pdf")) == "~/work/shortgrass/b.pdf"
    assert vault.portable("/Volumes/Archive/c.jpg") == "/Volumes/Archive/c.jpg"


def test_portable_item_changes_only_carrels_own_item_line(monkeypatch, tmp_path):
    monkeypatch.setattr(vault, "HOME", tmp_path)
    old = str(tmp_path / "Library/Mobile Documents/com~apple~CloudDocs/30. Research/Jason's/a.jpg")
    note = f"---\ntitle: X\nitem: '{old.replace(chr(39), chr(39) * 2)}'\nprocessed: true\n---\n\nitem: body text\n"
    assert vault.portable_item(note, old) == (
        "---\ntitle: X\nitem: \"30. Research/Jason's/a.jpg\"\nprocessed: true\n---\n\nitem: body text\n")
    assert vault.portable_item("---\nitem: /somewhere/else.jpg\n---\n", old) is None  # Jason's value: kept
    assert vault.portable_item(vault.portable_item(note, old), old) is None  # already done


def test_obsidian_edits_to_frontmatter_win_and_carrels_changes_still_flow(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    item_id = letter(conn)
    path = vault.send(conn, item_id, vault_dir, **KW)
    # In Obsidian: processed set, the to-do tag and a theme removed, date requoted, a field of Jason's added.
    text = (path.read_text().replace("processed: false", "processed: true").replace("  - to-do\n", "")
            .replace('  - "[[grasslands]]"\n', "").replace("date: 1993-02-03", "date: '1993-02-03'")
            .replace("---\n\n## Notes", "rating: 3\n---\n\n## Notes"))
    path.write_text(text)
    # In Carrel: a new title, a person and a theme, and the removed theme's link kept.
    conn.execute("UPDATE items SET title='Renamed letter', date='1993-02-04' WHERE id=?", (item_id,))
    entities.link(conn, item_id, "person", "Malcolm Wallop", "user", accepted=True)
    entities.link(conn, item_id, "theme", "grazing fees", "user", accepted=True)
    conn.commit()
    vault.sync(conn, item_id, vault_dir, **KW)
    fm = frontmatter(path.read_text())
    assert fm["processed"] is True and fm["rating"] == 3  # Obsidian's
    assert "to-do" not in fm["tags"] and fm["themes"] == ["[[grazing fees]]"]  # removed stays removed
    assert fm["people"] == ["[[Malcolm Wallop]]"]  # new in Carrel: added
    assert fm["title"] == "Renamed letter" and str(fm["date"]) == "1993-02-04"  # untouched in Obsidian: Carrel's
    path.write_text(path.read_text().replace("title: \"Renamed letter\"", "title: Jason's title"))
    conn.execute("UPDATE items SET title='Renamed again' WHERE id=?", (item_id,))
    conn.commit()
    vault.sync(conn, item_id, vault_dir, **KW)
    assert frontmatter(path.read_text())["title"] == "Jason's title"


def test_notes_sent_before_the_record_keep_their_frontmatter(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    item_id = letter(conn)
    path = vault.send(conn, item_id, vault_dir, **KW)
    conn.execute("UPDATE items SET vault_fields=NULL WHERE id=?", (item_id,))  # as after the migration
    path.write_text(path.read_text().replace("processed: false", "processed: true").replace("  - to-do\n", ""))
    conn.execute("UPDATE items SET title='Renamed letter' WHERE id=?", (item_id,))
    versions.add_transcription(conn, item_id, "<!-- page 1 -->\n\nDear Mandy, again:", origin="user")
    conn.commit()
    before = path.read_text().split("---\n")[1]
    vault.sync(conn, item_id, vault_dir, **KW)
    assert path.read_text().split("---\n")[1] == before  # frontmatter as it was
    assert "Dear Mandy, again:" in path.read_text()  # Carrel's sections still sync
    conn.execute("UPDATE items SET title='Renamed again' WHERE id=?", (item_id,))
    conn.commit()
    vault.sync(conn, item_id, vault_dir, **KW)  # the record starts at the last sync: the title still differs
    assert frontmatter(path.read_text())["title"] == "Letter from Darlington to Wallop"


def test_a_section_deleted_in_obsidian_stays_deleted(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    item_id = letter(conn)
    conn.execute("UPDATE items SET summary='A letter about fees.' WHERE id=?", (item_id,))
    conn.commit()
    path = vault.send(conn, item_id, vault_dir, **KW)
    path.write_text(path.read_text().replace("## Summary\n\nA letter about fees.\n\n", ""))
    conn.execute("UPDATE items SET summary='A letter about grazing fees.' WHERE id=?", (item_id,))
    conn.commit()
    vault.sync(conn, item_id, vault_dir, **KW)
    assert "## Summary" not in path.read_text()


def test_free_ocr_stays_out_of_the_note_until_a_transcription(conn, tmp_path):
    vault_dir = tmp_path / "vault"
    item_id = make_item(conn, title="Audubon to Tracy")
    versions.add_transcription(conn, item_id, "Dear Ms. Tracy: OCR text", origin="ocr")
    path = vault.send(conn, item_id, vault_dir, **KW)  # a note when work starts: no transcription yet
    assert "OCR text" not in path.read_text() and path.read_text().endswith("## Transcription\n\n\n")
    versions.add_transcription(conn, item_id, "Dear Ms. Tracy: the real text", origin="gemini")
    vault.sync(conn, item_id, vault_dir, **KW)  # what a finished run does
    assert "the real text" in path.read_text()
