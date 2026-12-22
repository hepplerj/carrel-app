import json

from conftest import make_item

from carrel import versions


def gemini_version(conn, item_id, text="<!-- page 1 -->\n\nDear Mandy:"):
    return versions.add_transcription(
        conn, item_id, text, origin="gemini", page_models=["gemini-3.8-flash"],
        prompt_id=versions.save_prompt(conn, "TRANSCRIBE"), metadata_model="gemini-3.8-flash",
        metadata_prompt_id=versions.save_prompt(conn, "METADATA"), input_tokens=100,
        output_tokens=40, cost=0.004, pipeline_version="abc1234",
    )


def test_save_prompt_dedupes(conn):
    assert versions.save_prompt(conn, "same") == versions.save_prompt(conn, "same")
    assert versions.save_prompt(conn, "other") != versions.save_prompt(conn, "same")
    assert conn.execute("SELECT count(*) FROM prompts").fetchone()[0] == 2


def test_add_sets_transcribed_and_search(conn):
    item_id = make_item(conn)
    gemini_version(conn, item_id)
    assert conn.execute("SELECT transcribed FROM items WHERE id=?", (item_id,)).fetchone()[0] == 1
    assert conn.execute("SELECT rowid FROM search WHERE search MATCH 'mandy'").fetchone()[0] == item_id


def test_edit_is_a_user_version_with_predecessor_provenance(conn):
    item_id = make_item(conn)
    gemini_version(conn, item_id)
    versions.edit_transcription(conn, item_id, "<!-- page 1 -->\r\n\r\nDear Mandy,")
    current = versions.current_transcription(conn, item_id)
    assert current["origin"] == "user"
    assert current["text"] == "<!-- page 1 -->\n\nDear Mandy,"  # textarea CRLF normalised
    assert json.loads(current["page_models"]) == ["gemini-3.8-flash"]
    assert current["pipeline_version"] == "abc1234" and current["cost"] == 0.004
    history = versions.transcription_history(conn, item_id)
    assert [h["origin"] for h in history] == ["user", "gemini"]
    assert history[1]["prompt_text"] == "TRANSCRIBE"
    assert history[1]["metadata_prompt_text"] == "METADATA"


def test_mark_reviewed_sets_the_flag_and_leaves_text_alone(conn):
    item_id = make_item(conn)
    gemini_version(conn, item_id)
    versions.mark_reviewed(conn, item_id)
    current = versions.current_transcription(conn, item_id)
    assert current["reviewed"] == 1 and current["origin"] == "gemini"
    assert current["text"] == versions.transcription_history(conn, item_id)[-1]["text"]  # no ids added


def test_notes_versions_and_restore(conn):
    item_id = make_item(conn)
    first = versions.save_notes(conn, item_id, "First thought.")
    assert versions.save_notes(conn, item_id, versions.current_notes(conn, item_id)) is None
    versions.save_notes(conn, item_id, "Second thought.")
    versions.restore_notes(conn, first)
    assert versions.current_notes(conn, item_id) == "First thought."
    assert len(versions.notes_history(conn, item_id)) == 3


def test_restore_transcription(conn):
    item_id = make_item(conn)
    original = gemini_version(conn, item_id)
    versions.edit_transcription(conn, item_id, "changed")
    versions.restore_transcription(conn, original)
    current = versions.current_transcription(conn, item_id)
    assert current["text"] == "<!-- page 1 -->\n\nDear Mandy:" and current["origin"] == "user"
    assert len(versions.transcription_history(conn, item_id)) == 3


def test_edit_that_changes_nothing_saves_nothing(conn):
    item_id = make_item(conn)
    assert versions.edit_transcription(conn, item_id, "   ") is None
    assert conn.execute("SELECT transcribed FROM items WHERE id=?", (item_id,)).fetchone()[0] == 0
    versions.add_transcription(conn, item_id, "Dear Mandy:\n", origin="gemini", reviewed=True)
    assert versions.edit_transcription(conn, item_id, "Dear Mandy:") is None
    assert len(versions.transcription_history(conn, item_id)) == 1


def test_unreview_adds_an_unreviewed_version_with_the_same_text(conn, client):
    item_id = make_item(conn)
    versions.add_transcription(conn, item_id, "Dear Senator,", origin="gemini", page_models=["gemini-3.8-flash"])
    assert client.post(f"/items/{item_id}/unreview").status_code == 400  # not reviewed yet
    client.post(f"/items/{item_id}/review")
    assert "Mark not reviewed" in client.get(f"/items/{item_id}").get_data(as_text=True)
    assert client.post(f"/items/{item_id}/unreview").status_code == 303
    history = conn.execute("SELECT * FROM transcriptions WHERE item_id=? ORDER BY id DESC", (item_id,)).fetchall()
    assert [(v["reviewed"], v["origin"], v["text"]) for v in history] == [
        (0, "gemini", "Dear Senator,"), (1, "gemini", "Dear Senator,"), (0, "gemini", "Dear Senator,")]
    assert "Mark reviewed" in client.get(f"/items/{item_id}").get_data(as_text=True)
