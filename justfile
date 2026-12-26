# Carrel tasks. Run `just` to list them.

set shell := ["bash", "-cu"]

# File holding GEMINI_API_KEY (git-ignored).
env_file := ".env"
# Throwaway Carrel home for experiments (`just scratch-import`, `just scratch`).
scratch_home := env("CARREL_SCRATCH_HOME", "/tmp/carrel-scratch")

# List the recipes
default:
    @just --list --unsorted

# Install or update dependencies
setup:
    uv sync

# Run Carrel (http://127.0.0.1:5055); transcription needs GEMINI_API_KEY in the env file
serve:
    if [ -f "{{env_file}}" ]; then uv run --env-file "{{env_file}}" carrel serve; \
    else echo "No env file at {{env_file}}; transcription will pause until GEMINI_API_KEY is set."; uv run carrel serve; fi

# Build and start Carrel in Docker, in the background (set its folders in .env first; see the README)
docker:
    CARREL_VERSION="$(git rev-parse --short HEAD)" docker compose up --build --detach

# Open Carrel in the browser (start it first with `just serve`)
open:
    open "http://127.0.0.1:$(uv run -q python -c 'from carrel import config; print(config.load().port)')"

# Paths, counts, queue and last backup at a glance
status:
    if [ -f "{{env_file}}" ]; then uv run -q --env-file "{{env_file}}" carrel status; else uv run -q carrel status; fi

# Import a Tropy JSON-LD export (in Tropy: select items, File › Export › JSON-LD)
import file:
    uv run carrel import "{{file}}"

# Preview importing Newspapers.com downloads (default folder: import-newspaper/)
newspapers folder="import-newspaper":
    uv run carrel newspapers "{{folder}}"

# Preview importing a collection catalogued only in Obsidian notes (e.g. just obsidian "Frank Barrett Papers");
# a second argument files it under an existing Carrel collection name
obsidian collection as="":
    uv run carrel obsidian "{{collection}}" {{ if as != "" { '--as "' + as + '"' } else { "" } }}

# Dry run: how many items have no text yet for free OCR to read (PDF text layer, else Apple Vision)
ocr *args:
    uv run carrel ocr {{args}}

# Read them for search, free and on this Mac, as unreviewed 'ocr' versions (backs up first; reads iCloud)
ocr-apply *args:
    uv run carrel ocr --apply {{args}}

# Download GeoNames (US places, world towns, states, countries; about 320 MB) into data/geonames
geonames:
    mkdir -p data/geonames
    cd data/geonames && for f in US.zip cities15000.zip admin1CodesASCII.txt countryInfo.txt; do curl -sSfLO "https://download.geonames.org/export/dump/$f"; done
    cd data/geonames && unzip -oq US.zip US.txt && unzip -oq cities15000.zip && rm US.zip cities15000.zip

# Dry run: how many place names GeoNames resolves (add `--csv FILE` for every match); saves nothing
places *args:
    uv run carrel places {{args}}

# Store the confident place matches for the map (backs up first)
places-apply *args:
    uv run carrel places --apply {{args}}

# Import that Obsidian collection for real (backs up first)
obsidian-apply collection as="":
    uv run carrel obsidian "{{collection}}" --apply {{ if as != "" { '--as "' + as + '"' } else { "" } }}

# Preview importing The Producer / American Cattle Producer issues from the Internet Archive, 1940-1961
# (`just producer FOLDER --download` fetches the PDFs first, about 4 GB in all)
producer folder *args:
    uv run carrel producer "{{folder}}" {{args}}

# Import those issues for real, with IA's OCR as unreviewed text (backs up first)
producer-apply folder:
    uv run carrel producer "{{folder}}" --apply

# Import Newspapers.com downloads for real (backs up first)
newspapers-apply folder="import-newspaper":
    uv run carrel newspapers "{{folder}}" --apply

# Score hand-made references (<item id>-name.md, default folder: refs/) against Gemini's transcriptions;
# `just score --reviewed` scores your reviews instead
score *args:
    uv run -q carrel score {{args}}

# Transcribe one item with a model and print it, cost and scores; saves nothing (e.g. just try 478 claude-sonnet-5-5)
try item model="":
    uv run -q --env-file "{{env_file}}" carrel try {{item}} --model "{{model}}"

# Read the Obsidian analysis notes and embed new transcriptions for the MCP's similar (a few cents at most)
leads:
    uv run -q --env-file "{{env_file}}" carrel leads

# Embed the vault's source and analysis notes on this Mac for the MCP's see_also (free; needs
# `uv tool install llm --with llm-sentence-transformers`; the first run takes about 90 minutes)
see-also:
    uv run -q carrel see-also

# Fit and store a nested topic model run (Analytics → Topics); takes about a minute
topics scales="4,12,40" seed="1":
    uv run -q --extra analysis carrel topics --scales "{{scales}}" --seed {{seed}}

# Score one reference file against one transcript file
cer ref hyp:
    uv run -q python -m carrel.cer "{{ref}}" "{{hyp}}"

# Find moved photos for pages whose files are missing
relink:
    uv run carrel relink

# Back up the database now
backup:
    uv run carrel backup

# Open the backups folder in Finder
backups:
    open "$(uv run -q python -c 'from carrel import config; print(config.load().backup_dir)')"

# Open the vault folder Carrel writes to
vault:
    open "$(uv run -q python -c 'from carrel import config; print(config.load().vault_dir)')"

# Run the tests (extra args go to pytest, e.g. `just test -k vault`)
test *args:
    uv run pytest -q {{args}}

# Build a throwaway copy from an export, separate from your real database and vault
scratch-import file:
    mkdir -p "{{scratch_home}}"
    [ -f "{{scratch_home}}/config.toml" ] || printf 'vault_dir = "{{scratch_home}}/vault"\nport = 5066\noffsite_dir = ""\n' > "{{scratch_home}}/config.toml"
    CARREL_HOME="{{scratch_home}}" uv run carrel import "{{file}}"

# Copy your real database into the throwaway home, to try changes on real data safely
scratch-copy:
    mkdir -p "{{scratch_home}}"
    [ -f "{{scratch_home}}/config.toml" ] || printf 'vault_dir = "{{scratch_home}}/vault"\nport = 5066\noffsite_dir = ""\n' > "{{scratch_home}}/config.toml"
    grep -q '^photo_roots' "{{scratch_home}}/config.toml" || uv run -q python -c 'import json; from carrel import config; print("photo_roots =", json.dumps([str(p) for p in config.load().photo_roots]))' >> "{{scratch_home}}/config.toml"
    rm -rf "{{scratch_home}}/thumbs"
    sqlite3 "$(uv run -q python -c 'from carrel import config; print(config.load().db_path)')" ".backup '{{scratch_home}}/carrel.db'"
    rm -f "{{scratch_home}}/carrel.db-wal" "{{scratch_home}}/carrel.db-shm"

# Run the throwaway copy on http://127.0.0.1:5066 (no API key, so it never transcribes)
scratch:
    CARREL_HOME="{{scratch_home}}" GEMINI_API_KEY= ANTHROPIC_API_KEY= uv run carrel serve

# One-time: move Carrel's data from ~/Library/Application Support/Carrel into data/ (stop Carrel first)
move-data:
    #!/usr/bin/env bash
    set -euo pipefail
    old="$HOME/Library/Application Support/Carrel"
    if lsof -nP -iTCP:5055 -sTCP:LISTEN >/dev/null 2>&1; then echo "Carrel is running; stop it first."; exit 1; fi
    if [ -e data/carrel.db ]; then echo "data/carrel.db already exists; nothing moved."; exit 1; fi
    [ -f "$old/carrel.db" ] || { echo "No database at $old"; exit 1; }
    mkdir -p "$old/backups" data
    sqlite3 "$old/carrel.db" ".backup '$old/backups/carrel-$(date +%Y-%m-%d-%H%M%S).db'"
    mv "$old"/* data/
    rmdir "$old" 2>/dev/null || true
    echo "Moved to $(pwd)/data:"; ls data

# Delete the throwaway copy
scratch-reset:
    rm -rf "{{scratch_home}}"
