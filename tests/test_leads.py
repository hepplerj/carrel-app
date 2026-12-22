"""Analysis notes read from a folder and embedded with the transcriptions (for the MCP's similar)."""

import re
import zlib

import pytest

from conftest import make_highlight, make_item

from carrel import entities, leads, versions

GRAZING = "grazing fees permits cattle range forage allotment rancher " * 6
WETLANDS = "wetlands easements potholes ducks acquisition waterfowl drainage " * 6


def fake_embed(texts, task):
    """Bag of words hashed into 64 dims: texts sharing words point the same way."""
    out = []
    for t in texts:
        v = [0.0] * 64
        for w in re.findall(r"[a-z]+", t.lower()):
            v[zlib.crc32(w.encode()) % 64] += 1
        out.append(leads._unit(v))
    return out


def notes_folder(tmp_path):
    d = tmp_path / "03 Analysis"
    d.mkdir()
    (d / "grazing fees.md").write_text("---\ntags:\n  - bridge\n---\n# Grazing fees\nFights over grazing fees, permits, cattle on the range, forage and allotments.\n"
                                       "```dataview\nTABLE date FROM [[]]\n```\n")
    (d / "Northern Plains Conservation Easements.md").write_text(f"Working question: wetlands easements on potholes. {WETLANDS}")
    (d / "agrarian mythology.md").write_text("---\ntags:\n  - bridge\n---\n![[Ruckelshaus speech#^8e17e8]]\n")
    (d / "Untitled.md").write_text("")
    return d


def test_note_text_and_sync(tmp_path, conn):
    assert leads.note_text("---\na: 1\n---\nSee [[Leopold Report|the report]] and ![[agency competition#^x]].\n```dataview\nX\n```") == \
        "See the report and agency competition."
    d = notes_folder(tmp_path)
    assert leads.sync_notes(conn, d) == (3, 0, 0)  # Untitled skipped
    (d / "grazing fees.md").write_text("Grazing fee politics.")
    (d / "agrarian mythology.md").unlink()
    assert leads.sync_notes(conn, d) == (0, 1, 1)


def test_collector_notes_match_through_their_sources(tmp_path, conn):
    """A near-empty collector note borrows meaning from items already given its theme."""
    d = notes_folder(tmp_path)
    tagged, similar = make_item(conn), make_item(conn)
    for item in (tagged, similar):
        versions.add_transcription(conn, item, "cowboy frontier yeoman heritage tradition independence " * 6, origin="gemini")
    entities.link(conn, tagged, "theme", "agrarian mythology", "user", accepted=True)
    leads.refresh(conn, d, fake_embed)
    vec = lambda sql, arg: leads._vec(conn.execute(sql, (arg,)).fetchone()[0])
    passage = vec("SELECT embedding FROM passage_vectors WHERE item_id=?", similar)
    note = lambda title: leads._dot(passage, vec("SELECT vector FROM analysis_notes WHERE title=?", title))
    assert note("agrarian mythology") > note("grazing fees")


def test_gemini_embedder_paces_and_retries(monkeypatch):
    from types import SimpleNamespace
    from google import genai
    made, sent, slept = {}, [], []

    class FakeClient:
        def __init__(self, api_key, http_options):
            made["retries"] = http_options.retry_options
            self.models = SimpleNamespace(embed_content=lambda model, contents, config: (
                sent.append(len(contents)) or SimpleNamespace(embeddings=[SimpleNamespace(values=[3.0, 4.0])] * len(contents))))

    monkeypatch.setattr(genai, "Client", FakeClient)
    monkeypatch.setattr(leads.time, "sleep", slept.append)
    vectors = leads.gemini_embedder("not-a-real-key")(["a"] * 250, "RETRIEVAL_DOCUMENT")
    assert sent == [100, 100, 50] and len(vectors) == 250 and list(vectors[0]) == pytest.approx([0.6, 0.8])
    assert made["retries"].attempts == 5  # 429s are retried with backoff
    assert slept[0] == pytest.approx(100 * 60 / leads.TEXTS_PER_MINUTE, abs=0.1)  # 2.4 s per 100 texts


TEXT = ("<!-- page 1 -->\n\nDear Senator,\n\nThe grazing fees on these permits will ruin every cattle rancher on the range "
        "and the forage allotments besides.\n\nWe ask your help with the wetlands easements on our potholes, which the "
        "ducks and the waterfowl drainage program claim.\n\nSincerely yours,\nA. Rancher\n")


def test_runs_are_recorded_for_the_transcription_page(tmp_path, conn, client, cfg):
    d = notes_folder(tmp_path)
    versions.add_transcription(conn, make_item(conn), f"<!-- page 1 -->\n\n{GRAZING}", origin="gemini")
    cost = leads.refresh(conn, d, fake_embed)["estimated_cost"]
    leads.refresh(conn, d, fake_embed)  # nothing new: no row
    runs = conn.execute("SELECT items_embedded, estimated_cost FROM embedding_runs WHERE NOT backfill").fetchall()
    assert [tuple(r) for r in runs] == [(1, cost)]
    assert "Embeddings for the MCP" in client.get("/activity").get_data(as_text=True)


def test_renaming_merging_and_deleting_a_theme_carries_its_highlights(conn, client, cfg):
    item = make_item(conn, title="Rancher letter")
    versions.add_transcription(conn, item, TEXT, origin="gemini", page_models=["flash"])
    themes = lambda: sorted(t for (t,) in conn.execute("SELECT theme FROM highlights WHERE item_id=?", (item,)))
    make_highlight(conn, item, "grazing fees", "will ruin every cattle rancher")
    make_highlight(conn, item, "Fee Fight", "will ruin every cattle rancher")  # same passage, another code
    make_highlight(conn, item, "fee fight", "the forage allotments")  # case differs: the same code
    make_highlight(conn, item, "wetlands", "the wetlands easements")
    ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM entities WHERE kind='theme'")}

    client.post(f"/entities/{ids['Fee Fight']}/rename", data={"name": "fee war"})
    assert themes() == ["fee war", "fee war", "grazing fees", "wetlands"]

    client.post(f"/entities/{ids['Fee Fight']}/merge", data={"target": "grazing fees"})
    assert themes() == ["grazing fees", "grazing fees", "wetlands"]

    backups = len(list(cfg.backup_dir.glob("*")))
    client.post(f"/entities/{ids['wetlands']}/delete", data={})
    assert themes() == ["grazing fees", "grazing fees"]
    assert len(list(cfg.backup_dir.glob("*"))) > backups
    assert not (cfg.vault_dir / "Carrel" / "Themes").exists()  # no theme files any more (issue #44)

