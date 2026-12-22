"""Import whole issues of a periodical from the Internet Archive, with IA's own OCR as the first text.

Issues are listed from an IA collection (e.g. pub_american-beef-producer, The Producer / American
Cattle Producer) and their PDFs downloaded into a folder, named by identifier
(sim_american-beef-producer_1954-06_36_1.pdf). Each issue becomes one item, its pages the PDF's
pages; the PDF's text layer (IA's OCR) becomes an unreviewed transcription with origin 'ocr', page by
page, so Gemini need only be run on the issues that matter. Files are linked where they are.
"""

import calendar
import re
from dataclasses import dataclass
from pathlib import Path

import httpx
import pymupdf

from carrel import versions
from carrel.jobs import join_sections
from carrel.newspapers import _page_rows, insert_pages

SEARCH = "https://archive.org/advancedsearch.php"
DOWNLOAD = "https://archive.org/download/{id}/{id}.pdf"
# "American Cattle Producer 1954-06: Vol 36 Iss 1"; IA leaves out the volume or issue now and then.
TITLE = re.compile(r"^(?P<name>.+?) (?P<y>\d{4})-(?P<m>\d{2})\b.*?(?:Vol (?P<vol>\w+))?(?: Iss (?P<iss>\w+))?$")


@dataclass
class Issue:
    identifier: str
    name: str  # the periodical's name on this issue: it changed from The Producer to American Cattle Producer
    date: str  # YYYY-MM
    volume: str = ""
    number: str = ""
    path: Path | None = None
    status: str = "new"  # new | present (already in Carrel) | deleted (deleted in Carrel) | missing (no PDF yet)

    @property
    def import_key(self) -> str:
        return f"ia:{self.identifier}"

    @property
    def title(self) -> str:
        y, m = self.date.split("-")
        vol = ", ".join(p for p in (self.volume and f"vol. {self.volume}", self.number and f"no. {self.number}") if p)
        return f"{self.name}, {calendar.month_name[int(m)]} {y}" + (f" ({vol})" if vol else "")


def parse(doc: dict) -> Issue | None:
    m = TITLE.match(doc.get("title", ""))
    if not m:
        return None
    return Issue(doc["identifier"], m["name"].removesuffix(" May-June"), f'{m["y"]}-{m["m"]}', m["vol"] or "", m["iss"] or "")


def issues(collection: str, first: int, last: int) -> list[Issue]:
    q = f"collection:{collection} AND date:[{first}-01-01 TO {last}-12-31]"
    r = httpx.get(SEARCH, params={"q": q, "fl[]": ["identifier", "title"], "rows": 10000, "output": "json"}, timeout=60)
    r.raise_for_status()
    found = [i for d in r.json()["response"]["docs"] if (i := parse(d))]
    return sorted(found, key=lambda i: (i.date, i.identifier))


def plan(conn, collection: str, folder: Path, first: int, last: int) -> list[Issue]:
    known = {k for (k,) in conn.execute("SELECT import_key FROM items WHERE import_key LIKE 'ia:%'")}
    deleted = {k for (k,) in conn.execute("SELECT import_key FROM deleted_items WHERE import_key LIKE 'ia:%'")}
    found = issues(collection, first, last)
    for i in found:
        path = Path(folder) / f"{i.identifier}.pdf"
        i.path = path if path.exists() else None
        i.status = ("present" if i.import_key in known else "deleted" if i.import_key in deleted
                    else "new" if i.path else "missing")
    return found


def download(issue: Issue, folder: Path) -> Path:
    """Fetch the issue's PDF (about 16 MB) into folder, via a .part file so a broken download never looks done."""
    path = Path(folder) / f"{issue.identifier}.pdf"
    part = path.with_suffix(".pdf.part")
    with httpx.stream("GET", DOWNLOAD.format(id=issue.identifier), follow_redirects=True, timeout=120) as r:
        r.raise_for_status()
        with open(part, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
    part.rename(path)
    return path


def add(conn, issue: Issue, collection: str) -> int:
    rows = _page_rows(issue.path)
    item_id = conn.execute(
        "INSERT INTO items (title, doc_type, date, publisher, archive, collection, import_key)"
        " VALUES (?, 'newspaper', ?, ?, 'Internet Archive', ?, ?)",
        (issue.title, issue.date, issue.name, collection, issue.import_key),
    ).lastrowid
    insert_pages(conn, item_id, rows)
    with pymupdf.open(issue.path) as doc:
        text = join_sections({n: page.get_text().strip() for n, page in enumerate(doc, 1)})
    versions.add_transcription(conn, item_id, text, origin="ocr")  # reindexes and commits
    return item_id


def report(found: list[Issue]) -> str:
    lines = [f"{'date':7} {'title':58} status"]
    for i in found:
        lines.append(f"{i.date:7} {i.title[:58]:58} {i.status}")
    counts = {s: sum(i.status == s for i in found) for s in ("new", "missing", "present", "deleted")}
    lines.append(f"{counts['new']} new, {counts['missing']} not downloaded yet, {counts['present']} already in Carrel,"
                 f" {counts['deleted']} deleted in Carrel (skipped)")
    return "\n".join(lines)
