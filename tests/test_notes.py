from carrel import notes


def test_paragraphs_with_ids_and_link():
    text = "Alpha beta. ^abc123\n\nNo id here."
    assert notes.paragraphs_with_ids(text) == [("abc123", "Alpha beta.")]
    assert notes.ids_in(text) == {"abc123"} and notes.ids_in("") == set()
    assert notes.link("Letter from Darlington to Wallop.md", "abc123") == \
        "![[Letter from Darlington to Wallop#^abc123]]"


def test_table_id_paragraph_belongs_to_the_table():
    """Obsidian puts a table's id on its own line after the table."""
    (block_id, preview), = notes.paragraphs_with_ids("| a | b |\n| 1 | 2 |\n\n^tbl1\n")
    assert block_id == "tbl1" and preview.startswith("| a | b |")
