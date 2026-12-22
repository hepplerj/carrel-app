"""The Library as a spreadsheet, in Rachel Grace Newman's logging layout ("I have saved dozens of
PDFs of historical newspaper sources…", rachelgnewman.com, 16 Oct 2026): one row per source, in
three colour-coded groups — Citation, Processing, Research Path."""

import io
from datetime import date
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from carrel import entities, library, versions

FONT = "Arial"
GROUPS = {"Citation": ("1F4E79", "DDEBF7"), "Processing": ("375623", "E2EFDA"), "Research Path": ("833C0B", "FCE4D6")}
WRAP = {"Title", "Summary (LLM)", "Content", "Analytic use", "Questions", "Images", "Other notes", "Themes"}


def _columns(conn, port: int, first_file: dict):
    def section(name):
        return lambda r, s: s[name]

    def file_name(r, s):
        name = Path(first_file.get(r["id"], "")).name
        return name + (f" (+{r['npages'] - 1} pages)" if r["npages"] and r["npages"] > 1 else "")

    return [  # (group, header, width, value from the row r and its note sections s)
        ("Citation", "Creator", 22, lambda r, s: r["creator"]),
        ("Citation", "Recipient", 20, lambda r, s: r["recipient"]),
        ("Citation", "Title", 40, lambda r, s: library.display_title(r)),
        ("Citation", "Publication", 22, lambda r, s: r["publisher"]),
        ("Citation", "Date", 12, lambda r, s: r["date"]),
        ("Citation", "Page", 7, lambda r, s: r["page"]),
        ("Citation", "Archive", 26, lambda r, s: r["archive"]),
        ("Citation", "Collection", 26, lambda r, s: r["collection"]),
        ("Citation", "Box", 7, lambda r, s: r["box"]),
        ("Citation", "Folder", 20, lambda r, s: r["folder"]),
        ("Processing", "Type", 13, lambda r, s: r["doc_type"]),
        ("Processing", "Themes", 24, lambda r, s: "; ".join(entities.accepted_names(conn, r["id"]).get("theme", []))),
        ("Processing", "Summary (LLM)", 45, lambda r, s: r["summary"]),
        ("Processing", "Content", 40, section("Content")),
        ("Processing", "Analytic use", 36, section("Analytic use")),
        ("Processing", "Questions", 36, section("Questions")),
        ("Processing", "Images", 24, section("Images")),
        ("Processing", "Other notes", 30, section("Other")),
        ("Research Path", "Found via", 24,
         lambda r, s: "Newspapers.com" if r["collection"] == "Newspapers.com" else r["archive"]),
        ("Research Path", "File", 30, file_name),
        ("Research Path", "Carrel", 9, lambda r, s: f"http://127.0.0.1:{port}/items/{r['id']}"),
        ("Research Path", "Status", 13, lambda r, s: library.status_label(r)),
        ("Research Path", "Date logged", 12, lambda r, s: (r["created_at"] or "")[:10]),
    ]


def workbook(conn, rows, port: int = 5055, described: str = "") -> bytes:
    """An .xlsx of these Library rows (as query_items returns them), in their order."""
    ids = [r["id"] for r in rows]
    marks = ",".join("?" * len(ids)) or "NULL"
    first_file = {r[0]: r[1] for r in conn.execute(
        f"SELECT item_id, path FROM pages p WHERE item_id IN ({marks})"
        " AND position = (SELECT min(position) FROM pages WHERE item_id = p.item_id)", ids)}
    columns = _columns(conn, port, first_file)
    wb = Workbook()
    ws = wb.active
    ws.title = "Sources"
    col = 1
    for group, (dark, _) in GROUPS.items():
        span = sum(1 for c in columns if c[0] == group)
        ws.merge_cells(start_row=1, start_column=col, end_row=1, end_column=col + span - 1)
        for i in range(span):
            ws.cell(1, col + i).fill = PatternFill("solid", fgColor=dark)
        cell = ws.cell(1, col, group)
        cell.font = Font(name=FONT, bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center")
        col += span
    for c, (group, header, width, _) in enumerate(columns, 1):
        cell = ws.cell(2, c, header)
        cell.font = Font(name=FONT, bold=True, size=10)
        cell.fill = PatternFill("solid", fgColor=GROUPS[group][1])
        cell.alignment = Alignment(wrap_text=True, vertical="bottom")
        cell.border = Border(bottom=Side(style="medium", color="808080"))
        ws.column_dimensions[get_column_letter(c)].width = width
    line = Border(bottom=Side(style="thin", color="BFBFBF"))
    for n, r in enumerate(rows, 3):
        sections = versions.note_sections(versions.current_notes(conn, r["id"]))
        for c, (_, header, _, get) in enumerate(columns, 1):
            value = get(r, sections) or None
            cell = ws.cell(n, c, value)
            link = header == "Carrel"
            cell.font = Font(name=FONT, size=10, italic=header == "Publication",
                             color="0563C1" if link else None, underline="single" if link else None)
            cell.alignment = Alignment(vertical="top", wrap_text=header in WRAP)
            cell.border = line
            if link:
                cell.hyperlink, cell.value = value, f"#{r['id']}"
    ws.freeze_panes = "D3"
    ws.auto_filter.ref = f"A2:{get_column_letter(len(columns))}{len(rows) + 2}"

    about = wb.create_sheet("About")
    lines = [
        ("About this workbook", True),
        (f"{len(rows):,} sources from Carrel{f' ({described})' if described else ''}, exported {date.today()}, in the Library's order.", False),
        ("Layout after Rachel Grace Newman, “I have saved dozens of PDFs of historical newspaper sources…” (rachelgnewman.com, 16 Oct 2026).", False),
        ("Citation (blue): each part of a citation in its own column, in order; Publication is italic.", False),
        ("Processing (green): Type and Themes from Carrel; Summary is LLM-written. Content, Analytic use, Questions and Images "
         "are the matching ### sections of my notes in Carrel; anything else in the notes is under Other notes.", False),
        ("Research Path (orange): where it came from, its first file, a link to it in Carrel (while Carrel runs), its status and the date logged.", False),
        ("A snapshot: edits here don't flow back into Carrel.", False),
    ]
    for i, (text, bold) in enumerate(lines, 1):
        cell = about.cell(i, 1, text)
        cell.font = Font(name=FONT, size=12 if bold else 10, bold=bold)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    about.column_dimensions["A"].width = 110
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
