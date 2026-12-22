---
name: historical-query
description: Answer a research question from Jason's Carrel archive with verified, cited quotes. Use for questions about the sources, such as a chronology, who was involved, or where the sources disagree.
---

# Historical query

Answer the question from the Carrel archive alone, through the `carrel` MCP tools. Every claim rests on a
quote that `verify()` has passed, cited so Jason can open the page and check it. What you remember about the
subject is not a source.

## The steps, in order

1. **Orient.** `overview()` once. Then find how the archive names what the question is about: `entity()` for a
   person, place or organization, `named()` for who appears across a topic. Use the archive's spellings.
2. **Gather.** `search()` for words; add `by_meaning=True` for an idea that may be worded many ways.
   `search(order="date")` for anything across time. `together()` for sources naming several people.
   `keyword_in_context()` for how a phrase is used and when.
3. **Read before quoting.** `read()` each source you mean to use. A snippet or a summary is a lead, not the text.
4. **Verify every quote.** `verify()` each one. If it fails, quote what `closest` shows is there and verify that, or drop
   the claim. Never quote a summary, a note, or a snippet you have not verified.
5. **Answer.** Each claim is followed by its quote, the item, and the page link `verify()` returned:
   > "Farmers call Garrison a boondoggle." — [#812, p. 2](http://127.0.0.1:5055/items/812?page=2), unreviewed

   Write "unreviewed" wherever `verify()` says the transcription is an LLM's and not yet checked, and
   "unreviewed OCR" where it says the text is raw OCR, which is rougher still.
6. **Say what is missing.** What you looked for and did not find, how many sources matched against how many you
   read, and what a word search could have missed (misspellings, OCR, period phrasing).

## Kinds of question

**A chronology** ("a chronology of debates over Garrison"). Search for the fullest name as a quoted phrase
(`"Garrison Diversion"`): search ignores capitals, so one word also finds its everyday uses (a fort's garrison).
`search(order="date")` and read `by_year` first: it shows when the debate was thick. Search each thick stretch again with `start_year` and `end_year`. Give dated
entries, earliest first, one verified quote each. Say how many sources matched and how many the chronology uses.

**A disagreement** ("where is there disagreement over the purpose of the rebellion"). `search()` with
`by_meaning=True` for each position you can name, then for its opposite. Read both sides. For each point of
disagreement give who says what, with a verified quote from each side and their dates. If you find one side
only, say so; do not supply the other.

**Key players** ("who are the key players in the legislation in North Dakota"). `named()` over a query for the
topic, once with `kind="person"` and once with `kind="organization"` (with no kind, places crowd the list), then
`entity()` for the leading names and `together()` for pairs. Counts and tags only say who is
mentioned. Before calling anyone a key player, read sources and give a verified quote showing what they did.

## Rules

- One quote, one `verify()`. For a quote with an ellipsis, verify each side on its own.
- Keep the source's spelling and capitals in a quote; `verify()` fails otherwise.
- Cite by item id and page link. Never cite a source you have not read.
- If the tools return nothing, say so. Do not answer from memory.
