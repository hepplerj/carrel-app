"""Where a page's file is and whether it is usable."""

import hashlib
import os
import re
import subprocess
from pathlib import Path

_requested: set[Path] = set()

# Folders macOS shows as one file: an app's own store (DEVONthink, Photos), never scans to catalogue.
# Walking into one can stall for many minutes while iCloud brings its insides down.
PACKAGES = (".dtbase2", ".dtsparse", ".photoslibrary", ".app", ".bundle", ".pages", ".numbers", ".key",
            ".scriv", ".logicx", ".fcpbundle", ".band")


def skipped_dir(name: str) -> bool:
    """A folder no walk goes into: hidden ones (.dropbox.cache, trash) and app packages."""
    return name.startswith(".") or name.lower().endswith(PACKAGES)


def status(path) -> str:
    """"ok", "icloud" (offloaded; a .name.icloud placeholder exists) or "missing"."""
    path = Path(path)
    if path.is_file():
        return "ok"
    if path.name and (path.parent / f".{path.name}.icloud").exists():
        return "icloud"
    return "missing"


SF_DATALESS = 0x40000000  # macOS: the file's contents are in iCloud only (stat.SF_DATALESS from Python 3.13)


def dataless(path) -> bool:
    """True when iCloud has offloaded the file. Newer macOS leaves the file in place with no data rather than a
    .name.icloud placeholder, so `status` calls it "ok": reading it downloads it, and that can fail."""
    try:
        return bool(getattr(os.stat(path), "st_flags", 0) & SF_DATALESS)  # Linux has no st_flags
    except OSError:
        return False


def readable_file(path) -> bool:
    """False when the file exists but this process may not read it (macOS privacy permissions).
    Only opens the file: macOS refuses at open(), and reading even a byte of an online-only
    Dropbox/iCloud file would download all of it."""
    try:
        with open(path, "rb"):
            pass
        return True
    except PermissionError:
        return False
    except OSError:
        return True  # missing or another problem: not a permissions issue


def readable_root(root) -> bool:
    """Whether this process can list the folder and read the first file found in it. macOS asks
    per app (Terminal, iTerm…) before letting it read Dropbox or iCloud folders."""
    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=_raise):
            dirnames[:] = [d for d in dirnames if not skipped_dir(d)]
            for name in filenames:
                if not name.startswith("."):
                    return readable_file(os.path.join(dirpath, name))
        return True
    except PermissionError:
        return False
    except OSError:
        return True  # e.g. the folder vanished mid-walk: not a permissions problem


def _raise(error):
    raise error


def relink(path, roots) -> Path | None:
    """The file under one of `roots` that matches the longest suffix of `path`."""
    parts = [p for p in Path(path).parts if p not in ("/", "..", ".")]
    for i in range(len(parts)):
        for root in roots:
            candidate = Path(root).joinpath(*parts[i:])
            if candidate.is_file() and candidate.resolve().is_relative_to(Path(root).resolve()):
                return candidate
    return None


def build_index(roots) -> dict[str, list[Path]]:
    """Every non-hidden file under `roots`, keyed by lower-cased file name."""
    index: dict[str, list[Path]] = {}
    for root in roots:
        for dirpath, dirnames, names in os.walk(root):
            dirnames[:] = [d for d in dirnames if not skipped_dir(d)]
            for name in names:
                if not name.startswith(".") and not os.path.islink(os.path.join(dirpath, name)):
                    index.setdefault(name.lower(), []).append(Path(dirpath) / name)
    return index


def _md5(path: Path, cache: dict) -> str:
    if path not in cache:
        with path.open("rb") as f:
            cache[path] = hashlib.file_digest(f, "md5").hexdigest()
    return cache[path]


# Some Tropy photos carry a "--start"/"--end" suffix the file on disk no longer has
# (IMG_0285--start.jpeg vs IMG_0285.jpeg). Those names are trusted only with a checksum match.
WORKFLOW_SUFFIX = re.compile(r"--(start|end)(?=\.[^.]+$)", re.IGNORECASE)


def find_by_name(path, checksum, size, index, _md5_cache) -> Path | None:
    """A same-named file from `index` that is the photo: matching checksum (hashing only files of
    the right size, since reading may download them), or, without one, the only candidate.
    With a checksum, a name stripped of a "--start"/"--end" suffix is tried as well."""
    name = Path(path).name
    found = _find_named(name, checksum, size, index, _md5_cache)
    stripped = WORKFLOW_SUFFIX.sub("", name)
    if found is None and checksum and stripped != name:
        found = _find_named(stripped, checksum, size, index, _md5_cache)
    return found


def _find_named(name, checksum, size, index, _md5_cache) -> Path | None:
    candidates = []
    for c in index.get(name.lower(), []):
        if size is not None:
            try:
                if c.stat().st_size != size:
                    continue
            except OSError:
                continue
        candidates.append(c)
    if not checksum:
        return candidates[0] if len(candidates) == 1 and len(index[name.lower()]) == 1 else None
    for c in candidates:
        try:
            if _md5(c, _md5_cache) == checksum.lower():
                return c
        except OSError:
            pass
    return None


def request_download(path) -> None:
    """Ask iCloud to fetch the file; once per path per process."""
    path = Path(path)
    # ponytail: brctl children are never waited on (one short-lived process per iCloud path per
    # server run); upgrade to a small download queue if that ever matters.
    if path in _requested:
        return
    _requested.add(path)
    try:
        subprocess.Popen(["brctl", "download", str(path)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass
