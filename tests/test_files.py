import hashlib
import subprocess
from pathlib import Path

from carrel import files


def test_status(tmp_path):
    ok = tmp_path / "a.png"
    ok.write_bytes(b"x")
    assert files.status(ok) == "ok"
    (tmp_path / ".b.png.icloud").write_bytes(b"")
    assert files.status(tmp_path / "b.png") == "icloud"
    assert files.status(tmp_path / "c.png") == "missing"


def test_relink_prefers_longest_suffix(tmp_path):
    root = tmp_path / "root"
    (root / "Coll" / "sub").mkdir(parents=True)
    (root / "Coll" / "sub" / "x.png").write_bytes(b"1")
    (root / "x.png").write_bytes(b"2")
    stale = tmp_path / "old" / "Coll" / "sub" / "x.png"
    assert files.relink(stale, [root]) == root / "Coll" / "sub" / "x.png"
    assert files.relink(tmp_path / "old" / "zzz" / "x.png", [root]) == root / "x.png"
    assert files.relink(tmp_path / "old" / "nope.png", [root]) is None
    (root / "dir").mkdir()
    assert files.relink(tmp_path / "old" / "dir", [root]) is None


def test_request_download_once_per_path_and_survives_oserror(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(files, "_requested", set())
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append(a[0]))
    files.request_download(tmp_path / "a.png")
    files.request_download(tmp_path / "a.png")
    assert calls == [["brctl", "download", str(tmp_path / "a.png")]]

    def boom(*a, **k):
        raise FileNotFoundError("brctl")
    monkeypatch.setattr(subprocess, "Popen", boom)
    files.request_download(tmp_path / "b.png")


def test_relink_cannot_escape_the_root_with_dotdot(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "Other").mkdir()
    (tmp_path / "Other" / "a.png").write_bytes(b"x")
    assert files.relink(Path("/x/../../Other/a.png"), [root]) is None
    assert files.relink(Path("/x") / ".." / ".." / "Other" / "a.png", [root]) is None


def md5(data):
    return hashlib.md5(data).hexdigest()


def test_find_by_name_uses_checksum_among_same_name_files(tmp_path):
    root = tmp_path / "root"
    for d, data in [("a", b"AAAA"), ("b", b"BBBB"), ("c", b"CCCC")]:
        (root / d).mkdir(parents=True)
        (root / d / "IMG.jpeg").write_bytes(data)
    (root / ".hidden.jpeg").write_bytes(b"x")
    index = files.build_index([root])
    assert ".hidden.jpeg" not in index and len(index["img.jpeg"]) == 3
    # same size, different content, and the right one among them
    found = files.find_by_name(Path("/old/img.JPEG"), md5(b"CCCC"), 4, index, {})
    assert found == root / "c" / "IMG.jpeg"
    assert files.find_by_name(Path("/old/IMG.jpeg"), md5(b"nope"), 4, index, {}) is None


def test_find_by_name_without_checksum_needs_a_unique_name(tmp_path):
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir()
    (root / "a" / "one.pdf").write_bytes(b"1")
    (root / "a" / "two.pdf").write_bytes(b"22")
    (root / "b" / "two.pdf").write_bytes(b"33")
    index = files.build_index([root])
    assert files.find_by_name(Path("one.pdf"), "", None, index, {}) == root / "a" / "one.pdf"
    assert files.find_by_name(Path("one.pdf"), "", 1, index, {}) == root / "a" / "one.pdf"
    assert files.find_by_name(Path("one.pdf"), "", 9, index, {}) is None
    assert files.find_by_name(Path("two.pdf"), "", None, index, {}) is None


def test_find_by_name_never_reads_a_candidate_of_the_wrong_size(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir()
    (root / "a" / "x.png").write_bytes(b"12345")
    (root / "b" / "x.png").write_bytes(b"abc")
    index = files.build_index([root])
    opened = []
    real_open = Path.open
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: (opened.append(self), real_open(self, *a, **k))[1])
    found = files.find_by_name(Path("x.png"), md5(b"abc"), 3, index, {})
    assert found == root / "b" / "x.png" and opened == [root / "b" / "x.png"]


def test_index_skips_symlinks_so_nothing_outside_the_roots_is_returned(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"out")
    (root / "outside.png").symlink_to(outside)
    (root / "broken.png").symlink_to(tmp_path / "nowhere")
    index = files.build_index([root])
    assert index == {}
    assert files.find_by_name(Path("outside.png"), md5(b"out"), 3, index, {}) is None


def test_find_by_name_compares_checksums_case_insensitively(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.png").write_bytes(b"abc")
    index = files.build_index([root])
    assert files.find_by_name(Path("a.png"), md5(b"abc").upper(), 3, index, {}) == root / "a.png"


def test_find_by_name_strips_start_end_suffix_only_with_a_matching_checksum(tmp_path):
    root = tmp_path / "root"
    real = root / "Box 290" / "IMG_0285.jpeg"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"page image")
    good = hashlib.md5(b"page image").hexdigest()
    index = files.build_index([root])
    stale = tmp_path / "old" / "IMG_0285--start.jpeg"
    assert files.find_by_name(stale, good, len(b"page image"), index, {}) == real
    assert files.find_by_name(tmp_path / "IMG_0285--END.jpeg", good, None, index, {}) == real
    # Without a checksum, or with a different one, the stripped name is never trusted.
    assert files.find_by_name(stale, "", None, index, {}) is None
    assert files.find_by_name(stale, hashlib.md5(b"other").hexdigest(), None, index, {}) is None
