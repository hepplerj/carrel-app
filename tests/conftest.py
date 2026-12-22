import uuid
from pathlib import Path

import pytest
from PIL import Image

from carrel import db


@pytest.fixture(autouse=True)
def ocr_calls(monkeypatch):
    """Imports read new items with Vision in a thread; tests record the call instead (test_ocr runs it)."""
    from carrel import ocr
    calls = []
    monkeypatch.setattr(ocr, "read_later", lambda db_path, bin_dir, ids: calls.append(ids))
    return calls


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "carrel.db")
    yield c
    c.close()


def make_item(conn, **fields) -> int:
    """Insert an item with sensible defaults; returns its id."""
    values = {"title": "Letter from Darlington to Wallop", "doc_type": "letter",
              "import_key": uuid.uuid4().hex, **fields}
    cols = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    item_id = conn.execute(f"INSERT INTO items ({cols}) VALUES ({marks})", list(values.values())).lastrowid
    conn.commit()
    return item_id


def make_page(conn, item_id: int, path, **fields) -> int:
    position = conn.execute("SELECT count(*) FROM pages WHERE item_id=?", (item_id,)).fetchone()[0] + 1
    values = {"item_id": item_id, "position": position, "path": str(path),
              "mimetype": "image/png", "pdf_page": 0, "width": 400, "height": 300, "angle": 0, **fields}
    cols = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    page_id = conn.execute(f"INSERT INTO pages ({cols}) VALUES ({marks})", list(values.values())).lastrowid
    conn.commit()
    return page_id


def make_highlight(conn, item_id: int, theme: str, quote: str, page=None) -> str:
    """A row as the retired Highlights feature (issue #29) filed one: the quote's paragraph gets a ^block id,
    the theme goes on the item. Such rows stay in the data and still follow their text and theme."""
    from carrel import entities, notes, versions
    text = versions.current_transcription(conn, item_id)["text"]
    block = next(b for b in notes._blocks(text) if quote in b)
    if existing := notes.TRAILING_ID.search(block):
        block_id = existing.group(1)
    else:
        block_id = f"lead-{len(text):x}{text.index(block):x}"
        versions.edit_transcription(conn, item_id, text.replace(block.rstrip(), f"{block.rstrip()} ^{block_id}"))
    entities.link(conn, item_id, "theme", theme, "user", accepted=True)
    conn.execute("INSERT INTO highlights (item_id, theme, block_id, quote, page) VALUES (?, ?, ?, ?, ?)",
                 (item_id, entities.find(conn, "theme", theme)["name"], block_id, quote, page))
    conn.commit()
    return block_id


def make_image(path: Path, size=(400, 300), color="white") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


@pytest.fixture
def cfg(tmp_path):
    from carrel import config
    return config.Config(data_dir=tmp_path, vault_dir=tmp_path / "vault",
                         backup_dir=tmp_path / "backups")


@pytest.fixture
def client(cfg, conn):
    from carrel import web
    app = web.create_app(cfg)
    app.config["TESTING"] = True
    return app.test_client()
