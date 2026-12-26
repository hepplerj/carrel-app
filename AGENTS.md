# Carrel, for contributors and coding agents

A local workbench for archival sources: catalog, page-by-page transcription (Gemini or Claude), review,
tagging, analysis, and a mirror in an Obsidian vault. Flask + Jinja + htmx and SQLite, no build step. Single
user, on 127.0.0.1. Setup and settings are in [README.md](README.md).

## Commands

- `just` lists everything. `just setup` installs, `just test` runs the tests, `just serve` runs the app on :5055.
- Try changes on a copy, never on someone's real data: `just scratch-copy`, then `just scratch` (:5066, with
  no API keys, so it can't transcribe or spend money). `just scratch-reset` deletes the copy.
- `just try`, `just leads` and transcription cost money. Don't run them unasked.
- Commands with an `-apply` twin (`newspapers`, `obsidian`, `places`, `ocr`, `producer`) are dry runs without it.
- `just docker` builds and runs the container (`Dockerfile`, `compose.yaml`; README, Docker). Its database stays in
  a volume, never a folder shared with macOS, and its port stays published to 127.0.0.1 only: there is no login.
- Restart the server after editing Python or a template: both are read once.

## Where things live

All in `carrel/`:

- `web.py`: every route. `templates/` and `static/` are the front end; `cli.py` is the command line.
- `db.py`: schema, migrations, backups. `config.py`: settings from `data/config.toml`.
- `library.py`: Library queries, filters, sorting, search, status badges. `versions.py`: append-only
  transcriptions and notes.
- `gemini.py`: the shared prompts and the Gemini pipeline. `claude.py`: the same pipeline on Anthropic's API.
  `jobs.py`: the queue, the worker and `TRANSCRIBERS`, the models a run can pick.
- `importer.py` (Tropy, relinking), `inbox.py` (folders of scans), `newspapers.py`, `obsidian.py`, `archive.py`:
  ways in.
- `vault.py`: writes source notes to Obsidian. `leads.py` and `seealso.py`: embeddings. `ocr.py`: local OCR.
- `entities.py`, `variants.py`, `places.py`, `analysis.py`, `topics.py`: names, places and the Analytics pages.
- `pages.py`, `files.py`: rendering, thumbnails and finding files. `cer.py`: transcription accuracy.
- `agent.py`: the read-only MCP server. The steps it serves are `.claude/skills/historical-query/SKILL.md`.

## Rules

- **Never print, log or commit API keys**, or commit anything from `data/`.
- **Never write to a user's scans, Tropy files or analysis notes.** They are read only.
- **Schema changes** go in a new `SCHEMA_Vn` appended to `db.MIGRATIONS`. Never edit an old one.
- **History is append-only.** Edits, restores and splits add versions; never update or delete an old one. Every
  machine version records its model per page, prompt hash, tokens, cost and pipeline version.
- **In the vault, the user's edits win.** Carrel writes only its own frontmatter fields and sections. A value the
  user changed or deleted stays that way, and an edited transcription is a conflict to resolve, not overwrite.
- **Routes that change data** keep the Host and cross-site check, answer 409 while a job is queued or running for
  the item, and back up before bulk or destructive changes.
- **Prompt changes** in `gemini.py` affect both providers and what later versions record; say so in the change.
  A model added to `TRANSCRIBERS` needs its prices in that processor's `MODEL_COSTS`.
- **`library.status_label` and `library.LABEL`** are one rule in Python and in SQL. Change them together.
- **The MCP server never writes.** Keep its connection on `query_only`.
- **No paths or names of one person's setup in the code.** They are settings, with defaults inside `data/`.

## Traps

- htmx reads `hx-select`, `hx-swap` and `hx-select-oob` from the requesting element when the answer arrives. Don't
  replace a node with a request in flight, or a button between its press and its release.
- Library rows use per-item subqueries that depend on indexes (`test_row_subqueries_use_indexes`). Search reads
  every hit's score in one pass; don't query the index once per row. Measure before calling something slow.
- In tests, `conn.commit()` after writing through the fixture and before the next `client` call, or the app waits
  30 s for the lock.

## Style

- Small, plain changes in the existing style. No new dependency or abstraction without need, and a test for logic.
- Front-end libraries are saved in `static/`, never loaded from a CDN. List a new one in `THIRD_PARTY_NOTICES.md`.
- The look is Pico with Carbon-style overrides (`carrel.css`) and the marsh palette (`marsh.css`). Check changes in
  light and dark.
