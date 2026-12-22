"""Settings from <data dir>/config.toml, with defaults. The README's Settings section describes each."""

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

# Data lives in the repo's git-ignored data/ folder (local disk, not synced).
DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
OLD_DATA_DIR = Path.home() / "Library/Application Support/Carrel"  # before Oct 2026
# The database must never live in a synced folder; that is how Tropy projects got lost.
SYNCED_MARKERS = ("Library/Mobile Documents", "Library/CloudStorage", "Dropbox")


@dataclass(frozen=True)
class Config:
    data_dir: Path
    vault_dir: Path
    backup_dir: Path
    port: int = 5055
    project: str = ""  # tags vault notes project/<name>; "" for no tag
    photo_roots: tuple[Path, ...] = ()  # where photos live; stale paths are re-linked to files in here
    offsite_dir: Path | None = None  # the newest backup is copied here once a day; None: no copy
    notes_dir: Path = DEFAULT_DATA_DIR / "notes"  # your own analysis notes: read, never written

    @property
    def db_path(self) -> Path:
        return self.data_dir / "carrel.db"


def load(data_dir: Path | None = None) -> Config:
    data_dir = Path(data_dir or os.environ.get("CARREL_HOME") or DEFAULT_DATA_DIR)
    if any(marker in str(data_dir) for marker in SYNCED_MARKERS):
        raise ValueError(f"refusing to keep the database in a synced folder: {data_dir}")
    if (data_dir == DEFAULT_DATA_DIR and not (data_dir / "carrel.db").exists()
            and (OLD_DATA_DIR / "carrel.db").exists()):  # don't start a new, empty database
        raise ValueError(f"Carrel's data is still in {OLD_DATA_DIR}; stop Carrel and run `just move-data`")
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "config.toml"
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    roots = raw.get("photo_roots", [])
    return Config(
        data_dir=data_dir,
        vault_dir=Path(raw.get("vault_dir", data_dir / "vault")).expanduser(),
        backup_dir=Path(raw.get("backup_dir", data_dir / "backups")).expanduser(),
        port=int(raw.get("port", 5055)),
        project=raw.get("project", ""),
        photo_roots=tuple(Path(p).expanduser() for p in ([roots] if isinstance(roots, str) else roots)),
        offsite_dir=Path(raw["offsite_dir"]).expanduser() if raw.get("offsite_dir") else None,
        notes_dir=Path(raw.get("notes_dir", data_dir / "notes")).expanduser(),
    )
