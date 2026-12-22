import json
import sys

from conftest import make_image

from carrel import cli


def test_backup_and_import(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("CARREL_HOME", str(home))
    assert cli.main(["backup"]) == 0
    assert list((home / "backups").glob("carrel-*.db"))
    image = make_image(tmp_path / "scans" / "IMG_1.png")
    export = tmp_path / "export.json"
    export.write_text(json.dumps({"@graph": [
        {"@type": "Item", "title": "Letter", "photo": [
            {"path": str(image), "checksum": "c1", "mimetype": "image/png", "page": 0,
             "width": 400, "height": 300, "angle": 0}]},
        {"@type": "Item", "title": "No photos", "photo": []},
    ]}))
    assert cli.main(["import", str(export)]) == 0
    out = capsys.readouterr().out
    assert "added 1, already present 0, skipped 1, re-linked 0 photos, 0 items with missing files" in out
    assert "skipped No photos: no photos" in out


def test_relink_command(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "root"
    (home / "config.toml").write_text(f'photo_roots = ["{root}"]\n')
    monkeypatch.setenv("CARREL_HOME", str(home))
    export = tmp_path / "export.json"
    export.write_text(json.dumps({"@graph": [
        {"@type": "Item", "title": "Moved", "photo": [
            {"path": str(tmp_path / "old" / "a.png"), "checksum": "c1", "mimetype": "image/png"}]}]}))
    assert cli.main(["import", str(export)]) == 0
    out = capsys.readouterr().out
    assert "1 items with missing files" in out and "Moved" in out
    make_image(root / "a.png")
    assert cli.main(["relink"]) == 0
    assert "Re-linked 1 files; 0 still missing." in capsys.readouterr().out


def test_status_command(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("CARREL_HOME", str(home))
    monkeypatch.setenv("GEMINI_API_KEY", "sekrit-value-123")
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert f"database: {home / 'carrel.db'}" in out and "newest backup: none" in out
    assert "items: 0" in out and "sent to vault: 0" in out and "vault conflicts: 0" in out
    assert "jobs queued: 0, running: 0, failed: 0" in out and "GEMINI_API_KEY: set" in out
    assert "sekrit-value-123" not in out and "photo root:" in out
    monkeypatch.delenv("GEMINI_API_KEY")
    cli.main(["backup"])
    capsys.readouterr()
    cli.main(["status"])
    out = capsys.readouterr().out
    assert "GEMINI_API_KEY: not set" in out and "newest backup: 20" in out


def test_relink_warns_when_a_photo_folder_is_unreadable(tmp_path, monkeypatch, capsys):
    home, root = tmp_path / "home", tmp_path / "root"
    home.mkdir()
    root.mkdir()
    (home / "config.toml").write_text(f'photo_roots = ["{root}"]\n')
    monkeypatch.setenv("CARREL_HOME", str(home))
    monkeypatch.setattr(cli.files, "readable_root", lambda r: False)  # as macOS privacy blocking does
    assert cli.main(["relink"]) == 0
    assert "WARNING: can't read photos in" in capsys.readouterr().out


def test_kwic_command(conn, tmp_path, monkeypatch, capsys):
    from conftest import make_item
    from carrel import versions
    monkeypatch.setenv("CARREL_HOME", str(tmp_path))
    a = make_item(conn, title="Barrett to Krug", date="1947-05-02")
    versions.add_transcription(conn, a, "The so-called land grab is a myth. Another land\ngrab follows.", origin="user")
    b = make_item(conn, title="Howls", date="1946-01-01")
    versions.add_transcription(conn, b, "Howls of land grab greet them.", origin="user")
    conn.commit()
    assert cli.main(["kwic", "land grab"]) == 0
    rows = [line.split("\t") for line in capsys.readouterr().out.splitlines()]
    assert rows[0] == ["id", "date", "title", "before", "match", "after"]
    assert [(r[0], r[3], r[4]) for r in rows[1:]] == [
        (str(b), "Howls of", "land grab"), (str(a), "The so-called", "land grab"), (str(a), "The so-called land grab is a myth. Another", "land grab")]
    assert cli.main(["kwic", "land grab", "--from", "1947"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 3
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    cli.main(["kwic", "land grab"])
    assert "3 uses in 2 transcribed documents" in capsys.readouterr().out
