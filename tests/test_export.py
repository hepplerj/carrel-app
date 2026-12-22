"""Notes template sections and the Newman-style Library export."""

import io

from openpyxl import load_workbook
from conftest import make_item

from carrel import versions


def test_note_sections_and_the_bare_template(conn, client):
    item = make_item(conn)
    page = client.get(f"/items/{item}").get_data(as_text=True)
    assert "### Content" in page and "### Questions" in page and "### Images" not in page  # the template
    assert versions.save_notes(conn, item, versions.NOTES_TEMPLATE) is None  # headings alone aren't notes
    text = ("A stray line.\n\n### Content\nCasement scolds the Association.\n\n### Questions\nWho was Collins?\n\n"
            "### Analytic use\nRanchers' self-image.\n\n### Something else\nmisc")
    versions.save_notes(conn, item, text)
    s = versions.note_sections(versions.current_notes(conn, item))
    assert s["Content"] == "Casement scolds the Association." and s["Questions"] == "Who was Collins?"
    assert s["Analytic use"] == "Ranchers' self-image." and s["Images"] == ""
    assert s["Other"] == "A stray line.\n\n### Something else\nmisc"


def test_export_follows_the_library_view(conn, client):
    kept = make_item(conn, title="Letter of Dan C. Casement", collection="NCA", date="1934-10-08", publisher="")
    make_item(conn, title="Elsewhere", collection="Other", date="1930-01-01")
    versions.save_notes(conn, kept, "### Content\nCasement scolds.\n\n### Questions\nWho was Collins?")
    r = client.get("/export.xlsx?collection=NCA")
    assert r.status_code == 200 and "spreadsheetml" in r.headers["Content-Type"]
    wb = load_workbook(io.BytesIO(r.data))
    ws = wb["Sources"]
    headers = [c.value for c in ws[2]]
    row = dict(zip(headers, [c.value for c in ws[3]]))
    assert ws.max_row == 3  # the header rows and the one item in this view
    assert row["Title"] == "Letter of Dan C. Casement" and row["Content"] == "Casement scolds."
    assert row["Questions"] == "Who was Collins?" and row["Analytic use"] is None
    assert row["Carrel"] == f"#{kept}" and ws.cell(3, headers.index("Carrel") + 1).hyperlink.target.endswith(f"/items/{kept}")
    assert [ws.cell(1, c).value for c in (1, 11, 19)] == ["Citation", "Processing", "Research Path"]
    assert "collection NCA" in wb["About"]["A2"].value
    assert 'href="/export.xlsx?' in client.get("/?collection=NCA").get_data(as_text=True)
