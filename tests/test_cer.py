from conftest import make_item

from carrel import cer


def test_error_rate_and_normalize():
    assert cer.error_rate("abc", "abc") == 0
    assert cer.error_rate("the cat", "the bat") == 1 / 7
    assert cer.error_rate("ab", "") == 1
    assert cer.error_rate("a b c d".split(), "a x c d".split()) == 0.25
    assert cer.normalize("Missouri [handwritten: 63]116 [handwritten: wbc [6/9?]] ok") == "Missouri 116 ok"
    assert cer.normalize("[stamp: RECEIVED JUN 12 1972] the ~~old~~ <u>new</u> [photo] plan") == "the old new plan"
    assert cer.normalize('---\ntitle: "x"\n---\n\n<!-- page 1 -->\n\nHello\n\n  world') == "Hello world"
    assert cer.meaningful("The Bureau's plan, (1972)!") == "the bureaus plan 1972"


def test_score_refs_against_latest_gemini_version(conn, tmp_path):
    item_id = make_item(conn)
    conn.execute("INSERT INTO transcriptions (item_id, text, origin, page_models)"
                 " VALUES (?, 'old reading', 'gemini', '[\"flash\"]')", (item_id,))
    conn.execute("INSERT INTO transcriptions (item_id, text, origin, page_models)"
                 " VALUES (?, '<!-- page 1 -->\nDear Sir, the plan.', 'gemini', '[\"flash\"]')", (item_id,))
    conn.execute("INSERT INTO transcriptions (item_id, text, origin) VALUES (?, 'hand edit', 'user')", (item_id,))
    conn.commit()
    (tmp_path / f"{item_id}-letter.md").write_text("Dear sir: the plan.")
    (tmp_path / "unnumbered.md").write_text("x")
    (tmp_path / "99999-gone.md").write_text("x")
    lines = cer.score_refs(conn, tmp_path)
    letter = next(l for l in lines if l.startswith(f"{item_id}-letter"))
    assert letter.split()[3:6] == ["0.00%", "0.00%", "flash"]  # meaningful scores ignore case/punctuation
    assert any("no Gemini transcription" in l for l in lines) and any("no item id" in l for l in lines)


def test_score_reviewed_compares_against_gemini_before_the_review(conn):
    from carrel import versions
    edited = make_item(conn, title="Edited letter")
    untouched = make_item(conn, title="Untouched letter")
    never = make_item(conn, title="Not reviewed")
    for item_id in (edited, untouched, never):
        versions.add_transcription(conn, item_id, "Dear sir the plan", origin="gemini", page_models=["flash"])
    versions.edit_transcription(conn, edited, "Dear sir, the plans")
    versions.mark_reviewed(conn, edited)
    versions.mark_reviewed(conn, untouched)
    versions.add_transcription(conn, untouched, "a later re-transcription", origin="gemini", page_models=["pro"])
    lines = cer.score_reviewed(conn)
    assert len(lines) == 3 and not any("Not reviewed" in l for l in lines)
    edited_line = next(l for l in lines if "Edited letter" in l)
    untouched_line = next(l for l in lines if "Untouched letter" in l)
    assert edited_line.split()[-5:] == ["10.53%", "50.00%", "5.56%", "25.00%", "flash"]
    assert untouched_line.split()[-5:] == ["0.00%", "0.00%", "0.00%", "0.00%", "flash"]
