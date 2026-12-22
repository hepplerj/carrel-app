import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from conftest import make_item

from carrel import config, db

TABLES = {"items", "pages", "prompts", "transcriptions", "notes", "entities",
          "item_entities", "tags", "jobs", "schema_version", "search"}


def test_migrate_creates_schema_once(conn):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names
    db.migrate(conn)
    assert conn.execute("SELECT count(*) FROM schema_version").fetchone()[0] == len(db.MIGRATIONS)


def test_wal_and_foreign_keys(conn):
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_reindex_makes_item_searchable(conn):
    item_id = make_item(conn, title="ANCA -- 75 Years Old",
                        collection="National Cattlemen's Association Records")
    db.reindex(conn, item_id)
    hits = [r[0] for r in conn.execute("SELECT rowid FROM search WHERE search MATCH ?", ('"cattlemen"',))]
    assert hits == [item_id]
    conn.execute("UPDATE items SET title='Renamed' WHERE id=?", (item_id,))
    db.reindex(conn, item_id)
    assert conn.execute("SELECT count(*) FROM search WHERE search MATCH 'renamed'").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM search").fetchone()[0] == 1


def test_backup_keeps_today_and_one_per_earlier_day(conn, tmp_path):
    make_item(conn)
    start = datetime(2026, 9, 1, 9)
    for day in range(40):  # three backups a day for 40 days
        for hour in (0, 4, 8):
            db.backup(conn, tmp_path / "b", now=start + timedelta(days=day, hours=hour))
    names = sorted(p.name for p in (tmp_path / "b").glob("carrel-*.db"))
    assert names[-3:] == ["carrel-2026-10-10-090000.db", "carrel-2026-10-10-130000.db", "carrel-2026-10-10-170000.db"]
    assert len(names) == 3 + 3 and names[0] == "carrel-2026-10-07-170000.db"  # last of each earlier day
    for _ in range(40):  # a burst of merges on one day stops at KEEP_TODAY, and never pushes out old days
        db.backup(conn, tmp_path / "b", now=datetime(2026, 10, 10, 18))
    names = sorted(p.name for p in (tmp_path / "b").glob("carrel-*.db"))
    assert len(names) == 3 + 3 and names[0] == "carrel-2026-10-07-170000.db"
    restored = sqlite3.connect(tmp_path / "b" / names[-1])
    assert restored.execute("SELECT count(*) FROM items").fetchone()[0] == 1


def test_backup_before_pending_migration(tmp_path):
    raw = sqlite3.connect(tmp_path / "old.db")
    raw.executescript(db.SCHEMA_V1)
    raw.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    raw.execute("INSERT INTO schema_version VALUES (1)")
    raw.commit()
    raw.close()
    db.connect(tmp_path / "old.db", backup_dir=tmp_path / "b").close()
    [saved] = (tmp_path / "b").glob("carrel-*.db")
    assert sqlite3.connect(saved).execute("SELECT max(version) FROM schema_version").fetchone()[0] == 1
    db.connect(tmp_path / "old.db", backup_dir=tmp_path / "b").close()  # up to date: no new backup
    db.connect(tmp_path / "new.db", backup_dir=tmp_path / "b").close()  # brand new: nothing to save
    assert len(list((tmp_path / "b").glob("carrel-*.db"))) == 1


def test_backup_if_due(conn, tmp_path):
    now = datetime(2026, 10, 15, 9)
    assert db.backup_if_due(conn, tmp_path / "b", now=now) is not None
    assert db.backup_if_due(conn, tmp_path / "b", now=now + timedelta(hours=23)) is None
    assert db.backup_if_due(conn, tmp_path / "b", now=now + timedelta(hours=25)) is not None


def test_config_defaults_overrides_and_synced_guard(tmp_path):
    cfg = config.load(tmp_path)
    assert cfg.db_path == tmp_path / "carrel.db"
    assert cfg.port == 5055 and cfg.backup_dir == tmp_path / "backups"
    assert cfg.vault_dir == tmp_path / "vault" and cfg.notes_dir == tmp_path / "notes"
    assert (cfg.photo_roots, cfg.offsite_dir, cfg.project) == ((), None, "")  # nothing outside the data folder unless asked
    (tmp_path / "config.toml").write_text('vault_dir = "/tmp/vault"\nport = 6000\n')
    cfg = config.load(tmp_path)
    assert cfg.vault_dir == Path("/tmp/vault") and cfg.port == 6000
    with pytest.raises(ValueError, match="synced"):
        config.load(tmp_path / "Library/Mobile Documents/Carrel")


def test_stray_files_in_the_backup_dir_are_ignored(conn, tmp_path):
    backups = tmp_path / "b"
    backups.mkdir()
    stray = backups / "carrel-old.db"
    stray.write_text("not a backup")
    now = datetime(2026, 10, 15, 9)
    assert db.backup_if_due(conn, backups, now=now) is not None
    db.backup(conn, backups, now=now + timedelta(days=40))
    assert stray.exists()


def test_v1_database_migrates_to_v2(tmp_path):
    raw = sqlite3.connect(tmp_path / "old.db")
    raw.executescript(db.SCHEMA_V1)
    raw.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    raw.execute("INSERT INTO schema_version VALUES (1)")
    raw.commit()
    raw.close()
    conn = db.connect(tmp_path / "old.db")
    assert "missing" in [r[1] for r in conn.execute("PRAGMA table_info(pages)")]
    assert conn.execute("SELECT max(version) FROM schema_version").fetchone()[0] == len(db.MIGRATIONS)
    conn.close()


def test_photo_roots_string_is_one_root(tmp_path):
    (tmp_path / "config.toml").write_text('photo_roots = "~/Photos"\n')
    assert config.load(tmp_path).photo_roots == (Path("~/Photos").expanduser(),)


def test_v2_database_migrates_to_latest(tmp_path):
    raw = sqlite3.connect(tmp_path / "old.db")
    raw.executescript(db.SCHEMA_V1 + db.SCHEMA_V2)
    raw.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    raw.executemany("INSERT INTO schema_version VALUES (?)", [(1,), (2,)])
    raw.commit()
    raw.close()
    conn = db.connect(tmp_path / "old.db")
    cols = {r[1]: r for r in conn.execute("PRAGMA table_info(pages)")}
    assert cols["checksum"][4] == "''" and cols["size"][3] == 0
    assert conn.execute("SELECT max(version) FROM schema_version").fetchone()[0] == len(db.MIGRATIONS)
    assert "page" in {r[1] for r in conn.execute("PRAGMA table_info(items)")}  # v4
    conn.close()


def test_copy_offsite_daily_and_pruned(conn, tmp_path):
    local, offsite = tmp_path / "b", tmp_path / "cloud"
    assert db.copy_offsite(local, offsite) is None  # no backups yet
    start = datetime(2026, 10, 1, 9)
    for hour in range(0, 24 * 40, 6):  # four backups a day for 40 days, offered offsite each time
        now = start + timedelta(hours=hour)
        db.backup(conn, local, now=now)
        db.copy_offsite(local, offsite, now=now)
    names = sorted(p.name for p in offsite.iterdir())
    assert len(names) == 30 and not any(n.endswith(".partial") for n in names)  # one a day, 30 days
    assert names[-1] == "carrel-2026-11-09-090000.db"


def test_refuses_to_start_fresh_while_data_is_in_the_old_place(tmp_path, monkeypatch):
    monkeypatch.delenv("CARREL_HOME", raising=False)
    monkeypatch.setattr(config, "DEFAULT_DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "OLD_DATA_DIR", tmp_path / "old")
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "carrel.db").write_text("")
    with pytest.raises(ValueError, match="move-data"):
        config.load()
    assert not (tmp_path / "data").exists()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "carrel.db").write_text("")
    assert config.load().offsite_dir is None
    (tmp_path / "data" / "config.toml").write_text('offsite_dir = "/tmp/offsite"\n')
    assert config.load().offsite_dir == Path("/tmp/offsite")


def test_lead_anchors_become_highlights(tmp_path):
    raw = sqlite3.connect(tmp_path / "old.db")
    raw.executescript("".join(db.MIGRATIONS[:15]))
    raw.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    raw.executemany("INSERT INTO schema_version VALUES (?)", [(v,) for v in range(1, 16)])
    raw.execute("INSERT INTO items (id, title) VALUES (7, 'Letter')")
    raw.execute("INSERT INTO lead_anchors (item_id, title, block_id) VALUES (7, 'grazing fees', 'lead-abc123')")
    raw.commit()
    raw.close()
    conn = db.connect(tmp_path / "old.db")
    row = conn.execute("SELECT item_id, theme, block_id, quote, note FROM highlights").fetchone()
    assert tuple(row) == (7, "grazing fees", "lead-abc123", "", "")
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='lead_anchors'").fetchone() is None
    conn.close()


def test_backup_if_due_takes_a_max_age(conn, tmp_path):
    now = datetime(2026, 11, 2, 20, 0, 0)
    assert db.backup_if_due(conn, tmp_path / "b", now=now, max_age=timedelta(minutes=15))
    assert db.backup_if_due(conn, tmp_path / "b", now=now + timedelta(minutes=5), max_age=timedelta(minutes=15)) is None
    assert db.backup_if_due(conn, tmp_path / "b", now=now + timedelta(minutes=20), max_age=timedelta(minutes=15))
