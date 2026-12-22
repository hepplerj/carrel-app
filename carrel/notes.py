"""Paragraph ids (^abc123) that Obsidian adds for transclusion, and links to them.

Carrel never adds ids itself: Obsidian makes them when you link a block, so they can't collide.
"""

import re
from pathlib import Path

# An id is "^" + word at the very end of a block, after a space or on its own line.
TRAILING_ID = re.compile(r"(?:^|\s)\^([a-z0-9-]+)[ \t]*$")
ANY_ID = re.compile(r"(?:^|\s)\^([a-z0-9-]+)[ \t]*$", re.MULTILINE)
ID_ONLY = re.compile(r"\^[a-z0-9-]+")


def _blocks(text: str) -> list[str]:
    stripped = text.strip("\n")
    blocks = []
    for block in re.split(r"\n[ \t]*\n", stripped) if stripped else []:
        if blocks and ID_ONLY.fullmatch(block.strip()):  # a table's id paragraph
            blocks[-1] += f"\n\n{block.strip()}"
        else:
            blocks.append(block)
    return blocks


def ids_in(text: str) -> set[str]:
    return set(ANY_ID.findall(text))


def paragraphs_with_ids(text: str) -> list[tuple[str, str]]:
    pairs = []
    for block in _blocks(text):
        m = TRAILING_ID.search(block)
        if m:
            preview = block[: m.start()].strip()
            pairs.append((m.group(1), preview[:80]))
    return pairs


def link(vault_filename: str, block_id: str) -> str:
    return f"![[{Path(vault_filename).stem}#^{block_id}]]"
