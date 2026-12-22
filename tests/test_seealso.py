import sqlite3
from array import array

from conftest import make_item

from carrel import agent, seealso


def test_see_also_embeds_notes_and_finds_neighbours(conn, tmp_path):
    sources, notes = tmp_path / "05 Sources", tmp_path / "03 Analysis"
    sources.mkdir(), notes.mkdir()
    a, b = make_item(conn, title="Letter A"), make_item(conn, title="Letter B")
    conn.commit()
    (sources / "A.md").write_text(f"---\ncarrel_id: {a}\n---\nThe stockmen call it a [[Land grab rhetoric|land grab]].\n")
    (sources / "B.md").write_text(f"---\ncarrel_id: {b}\n---\nHowls of land grab greet the proposal.\n")
    (sources / "Mine.md").write_text("A note of Jason's own, with no carrel_id, is left out.\n")
    (notes / "Land grab rhetoric.md").write_text("How the phrase moves around the West.\n")
    rows = dict(seealso.passages(sources, notes))
    assert set(rows) == {f"{a}:0", f"{b}:0", "note:Land grab rhetoric:0"}
    assert "land grab" in rows[f"{a}:0"] and "[[" not in rows[f"{a}:0"] and rows[f"{a}:0"].startswith(seealso.PREFIX)

    # What `llm embed-multi` leaves behind, plus a passage of a note that has since gone away.
    db = tmp_path / "seealso.db"
    vec = {f"{a}:0": (1, 0), f"{b}:0": (0.8, 0.6), "note:Land grab rhetoric:0": (0.6, 0.8), "999:0": (1, 0.1)}
    def run(cmd, check):
        assert cmd[:2] == ["llm", "embed-multi"] and check
        e = sqlite3.connect(db)
        e.execute("CREATE TABLE collections (id INTEGER PRIMARY KEY, name TEXT, model TEXT)")
        e.execute("CREATE TABLE embeddings (collection_id INTEGER, id TEXT, embedding BLOB, content TEXT)")
        e.execute("INSERT INTO collections VALUES (1, 'notes', ?)", (seealso.MODEL,))
        e.executemany("INSERT INTO embeddings VALUES (1, ?, ?, ?)",
                      [(i, array("f", v).tobytes(), rows.get(i, "gone")) for i, v in vec.items()])
        e.commit()
    assert seealso.refresh(sources, notes, db, run=run) == 3
    assert {r[0] for r in sqlite3.connect(db).execute("SELECT id FROM embeddings")} == set(rows)  # 999 dropped

    c = agent.connect(tmp_path / "carrel.db")
    found = agent.see_also(c, item_id=a, db_path=db)["results"]
    assert [r.get("id") or r["note"] for r in found] == [b, "Land grab rhetoric"]
    assert found[0]["passage"].startswith("Howls")
    assert agent.see_also(c, note="land grab RHETORIC", db_path=db)["results"][0]["id"] == b
    assert "error" in agent.see_also(c, item_id=12345, db_path=db)
    assert "just see-also" in agent.see_also(c, item_id=a, db_path=tmp_path / "none.db")["error"]


def test_item_page_panel_and_cli(conn, client, cfg, capsys, monkeypatch):
    from carrel import cli
    a, b = make_item(conn, title="Letter A"), make_item(conn, title="Letter B")
    conn.commit()
    e = sqlite3.connect(cfg.data_dir / "seealso.db")
    e.execute("CREATE TABLE collections (id INTEGER PRIMARY KEY, name TEXT, model TEXT)")
    e.execute("CREATE TABLE embeddings (collection_id INTEGER, id TEXT, embedding BLOB, content TEXT)")
    e.execute("INSERT INTO collections VALUES (1, 'notes', '')")
    e.executemany("INSERT INTO embeddings VALUES (1, ?, ?, ?)", [
        (f"{a}:0", array("f", (1, 0)).tobytes(), seealso.PREFIX + "about fees"),
        (f"{b}:0", array("f", (0.9, 0.1)).tobytes(), seealso.PREFIX + "fees again"),
        ("note:Grazing fees:0", array("f", (0.5, 0.5)).tobytes(), seealso.PREFIX + "my note")])
    e.commit()
    assert "See also" in client.get(f"/items/{a}").get_data(as_text=True)
    html = client.get(f"/items/{a}/see-also").get_data(as_text=True)
    assert f'href="/items/{b}"' in html and "Grazing fees" in html and "fees again" in html
    monkeypatch.setenv("CARREL_HOME", str(cfg.data_dir))
    assert cli.main(["see-also", str(a)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert f"#{b}" in out[0] and "Letter B" in out[0] and "Grazing fees" in out[1]
