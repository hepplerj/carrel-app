# Carrel

A local workbench for archival primary sources: import from Tropy or a folder of scans, transcribe with
Gemini or Claude, review, tag, take notes, and mirror finished sources into Obsidian. Flask, htmx and
SQLite; one user, on your own computer.

I built it for my own research, so it fits one historian's habits. Before you start:

- **It is made for a Mac.** Reading scans for search (Apple Vision), the Finder folder picker and
  downloading files from iCloud need macOS.
- **Transcribing sends your page images to Google or Anthropic, and costs money** on your own API key.
  Carrel shows what each run cost. Check that an archive's rules allow it first.
- **The transcription prompt describes my collection** (American environmental and land-use politics,
  1960s to 1990s). Change that sentence of `TRANSCRIBE_PROMPT` in `carrel/gemini.py` to describe yours.

## Setup

You need [uv](https://docs.astral.sh/uv/), and [just](https://github.com/casey/just) for the shortcuts.

```bash
git clone <this repository> carrel
cd carrel
uv sync
touch .env      # your API keys go here; see below
```

Put `GEMINI_API_KEY=...` in `.env` to transcribe with Gemini, and `ANTHROPIC_API_KEY=...` for Claude.
The file is git-ignored. Everything but transcribing and searching by meaning works without a key.

## Settings

Carrel's data (database, backups, thumbnails) lives in the git-ignored `data/` folder, or in the folder
`CARREL_HOME` names. Keep it out of iCloud, Dropbox and other synced folders, which can corrupt a live
database; Carrel refuses the ones it recognizes.

Settings go in `data/config.toml`. All are optional, but the Inbox and relinking need `photo_roots`. Until you set the
others, Carrel writes nothing outside `data/`.

```toml
# Folders your scans live in: what the Inbox lists, and where moved photos are looked for. Default: none.
photo_roots = ["~/Pictures/Archives"]
# The folder in your Obsidian vault for source notes. Default: data/vault
vault_dir = "~/Obsidian/Research/Sources"
# Your own analysis notes, which Carrel reads and never writes. Default: data/notes
notes_dir = "~/Obsidian/Research/Analysis"
# Where the newest backup is copied once a day. A synced folder is fine here. Default: no copy
offsite_dir = "~/Library/Mobile Documents/com~apple~CloudDocs/Carrel backups"
# Tags vault notes "project/dissertation". Default: no tag
project = "dissertation"
# Default: 5055. Links in the MCP server's answers always use 5055.
port = 5055
```

Restart Carrel after a change. `uv run carrel status` shows the folders in use.

## Use

```bash
uv run carrel import export.json                            # Tropy: File > Export > JSON-LD
uv run --env-file .env carrel serve                         # http://127.0.0.1:5055
uv run carrel relink                                        # re-find moved photos for already-imported pages (also refreshes the missing-files flags; `serve` does this at startup)
uv run carrel backup
```

Import never skips an item for a missing file: it re-links photos under `photo_roots`, and
imports the rest as "missing files" (transcription is refused until `relink` finds them or
iCloud finishes downloading them). Relinking also finds files moved to other folders under
`photo_roots`, matched by name and checksum.

New scans come in through the Inbox page, which groups a folder's files into items and leaves the files
where they are.

Each transcription run picks its model from a menu beside the transcribe
buttons: Gemini Flash (the default) or Claude Haiku, Sonnet or Opus 5.5. Partial items
can fill just their declined pages with any model. The prompts live in `carrel/gemini.py` and are
shared by `carrel/claude.py`. Re-importing an export adds only
new items. Backups (`data/backups/`) are made on every start, before any schema migration, before
bulk or destructive changes, and daily. Carrel keeps the newest 3 from today and the last one of each of
the 3 days before; `offsite_dir`, if set, keeps one a day for 30 days.

A page Gemini refuses (its recitation filter, mostly published text) becomes a visible
`[not transcribed: …]` line and the item shows as **partial**; the item fails only when every
page is refused.

## Docker

Carrel also runs in a container, on a Mac or on Linux, without uv or Python installed. On a Mac, running it
directly (above) does more. A container has no Apple Vision, so new scans aren't read for search; no Finder
folder picker, so paste the folder's path in the Inbox; and no way to ask iCloud for a file, so keep your scans
downloaded.

Add your folders to `.env`, beside the API keys, as full paths without quotes. The scans are mounted read-only.

```bash
CARREL_SCANS=/Users/you/Pictures/Archives
CARREL_VAULT=/Users/you/Obsidian/Research/Sources
CARREL_BACKUPS=/Users/you/Documents/Carrel backups
TZ=America/Chicago
# Optional: your analysis notes (read-only), the vault notes' project tag, and another port
CARREL_NOTES=/Users/you/Obsidian/Research/Analysis
CARREL_PROJECT=dissertation
CARREL_PORT=5055
```

These take the place of `config.toml`. The three folders must exist. On Linux, if `id -u` isn't 1000, add it as
`CARREL_UID`, so Carrel can write to your folders.

```bash
just docker                                      # build and start; run it again after an update
docker compose logs -f                           # what it is doing
docker compose exec carrel carrel status         # any carrel command, inside
docker compose down                              # stop; the data stays
```

The database lives in a Docker volume, and `docker compose down -v` deletes it. The newest backup is copied to
`CARREL_BACKUPS` once a day.

To bring in a database you already have, stop Carrel, run `just backup`, and before the first `just docker`:

```bash
docker compose build
docker compose run --rm -v "$PWD/data/backups:/from:ro" carrel cp /from/carrel-<date>.db /data/carrel.db
```

From then on use one or the other: the two databases don't sync. Don't replace the volume with your `data/`
folder. SQLite can't safely share a live database between macOS and Docker's Linux, and the MCP server opens it
too. For the same reason, an agent reaches the container's database through the container:
`docker compose exec -T carrel carrel mcp`.

## Everyday commands

With [just](https://github.com/casey/just) (`just` lists them all):

```bash
just setup              # uv sync
just serve              # run Carrel (reads GEMINI_API_KEY from .env)
just open               # open it in the browser
just status             # paths, counts, queue, last backup, whether GEMINI_API_KEY is set
just import export.json # import a Tropy export
just newspapers [folder] # preview a Newspapers.com import (default: import-newspaper/); newspapers-apply imports
just ocr                 # count items with no text; ocr-apply reads them on this Mac for search, free
just leads               # embed new text with Gemini for the MCP's `similar` (costs a little)
just see-also            # embed your vault and analysis notes on this Mac, free (needs `llm`; see the justfile)
just relink | backup | backups | vault | test
just try ITEM [MODEL]    # transcribe one item, print text, cost and scores; saves nothing (costs money)
just score [--reviewed]  # accuracy: refs/<item id>-name.md (or your reviews) against Gemini's text
just scratch-copy && just scratch                 # throwaway copy of the real data; just scratch-reset deletes it
just scratch-import export.json && just scratch   # throwaway copy from an export
```

`uv run carrel status` prints the same overview without `just`.

## For agents (MCP)

`carrel mcp` is a read-only [MCP](https://modelcontextprotocol.io) server over the database, so an
agent can search, read and compare sources (for patterns and themes, or to check a claim). Its tools:

- `overview`: sizes, years, types, collections, how much is reviewed
- `search`: full text, with filters for years, collection, type and reviewed only; each result has a snippet.
  `order="date"` gives the best of every year, in date order, for a chronology
- `similar`: by meaning, using the embeddings `just leads` makes. Takes free text (embedded with Gemini), one of
  your analysis notes by title, or another source's id
- `see_also`: what your own notes put near a source or an analysis note (needs `just see-also`)
- `read`: one source whole (metadata, notes, tags, transcription)
- `verify`: whether a quote is in a source's transcription word for word, with the page and a link to it
- `keyword_in_context`: how a phrase is used, year by year
- `entity`: a person, place or organization, the sources that name them, and who appears alongside them
- `named`: who and what is named most across the sources a query matches
- `together`: the sources that name several people, and the pages where they meet
- `analysis_notes`: your Obsidian analysis notes

It never writes: the connection uses SQLite's `query_only`. Results cite item ids with their links,
and say whether a transcription is reviewed or still the LLM's.

`/historical-query` (a Claude Code skill, and the server's `historical_query` prompt for other agents;
one file, `.claude/skills/historical-query/SKILL.md`) asks a research question the careful way: the
agent orients, gathers, reads before quoting, runs `verify` on every quote, and cites each to its page.

Claude Code sessions started in this folder pick it up from `.mcp.json` (approve it once). It needs the
`.env` file to exist, even if empty. To use it from a git worktree or another folder, set `CARREL_DIR` to
this folder's full path before starting Claude Code. For Claude desktop, add this to
`~/Library/Application Support/Claude/claude_desktop_config.json`, with the full path to your copy:

```json
{"mcpServers": {"carrel": {"command": "uv", "args": ["run", "--directory", "/path/to/carrel",
  "--env-file", ".env", "--extra", "mcp", "carrel", "mcp"]}}}
```

## Tests

```bash
uv run pytest
```

## Newspapers.com downloads

`just newspapers` reads the paper, date and newspaper page from file names like
`The_Jamestown_Sun_1983_04_02_4.jpg`. Files ending `-2`, `-3`... are further clippings of the
same article and become later pages of one item; other files from the same issue are only
flagged as possible continuations. Titles stay empty for Gemini to fill from the headline.
Files are linked, not copied, so import them from the folder they will live in.

## Contributing

[AGENTS.md](AGENTS.md) says how the code is laid out and which rules changes keep to, for people and
coding agents alike. Comments that cite an issue number mean an earlier, private tracker.

## License

Carrel's own code is under the [MIT License](LICENSE). It relies on work under other terms:

- **PyMuPDF**, which reads PDFs, is licensed under the GNU AGPL 3.0 or a commercial license from Artifex.
  It isn't included here; `uv sync` installs it. If you distribute Carrel together with PyMuPDF, or run a
  modified version for others over a network, the AGPL's terms may apply to the whole.
- The front-end libraries, map, icons and fonts in this repository keep their own licenses, listed in
  [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- Place names come from [GeoNames](https://www.geonames.org) (CC BY 4.0), which `just geonames` downloads.
