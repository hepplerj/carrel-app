"""carrel serve | import EXPORT | newspapers FOLDER | relink | backup | status | score [REFS] | try ITEM | topics | leads | see-also [ITEM | NOTE] | obsidian COLLECTION | vault-adopt | vault-resync | producer FOLDER | places | mcp | kwic TERM"""

import argparse
import csv
import os
import subprocess
import sys
import threading
import time
import traceback
from collections import Counter
from datetime import datetime
from pathlib import Path

import httpx

from carrel import cer, config, db, files, importer, jobs, library, newspapers, pages, vault, web


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="carrel", description="Local workbench for primary sources")
    sub = parser.add_subparsers(dest="command", required=True)
    srv = sub.add_parser("serve", help="run the web app on 127.0.0.1")
    srv.add_argument("--host", default="127.0.0.1",
                     help="address to listen on; only for a container, whose port is published to 127.0.0.1")
    imp = sub.add_parser("import", help="import a Tropy JSON-LD export")
    imp.add_argument("export", type=Path)
    news = sub.add_parser("newspapers", help="import Newspapers.com downloads by file name (dry run unless --apply)")
    news.add_argument("folder", type=Path)
    news.add_argument("--collection", default="Newspapers.com")
    news.add_argument("--apply", action="store_true", help="import; without it, only show what would happen")
    sub.add_parser("relink", help="find moved photos for pages whose files are missing")
    sub.add_parser("backup", help="back up the database now")
    sub.add_parser("status", help="paths, counts, queue and last backup at a glance")
    tr = sub.add_parser("try", help="transcribe one item with a model and print it; saves nothing")
    tr.add_argument("item", type=int)
    tr.add_argument("--model", default="", help=f"one of: {', '.join(jobs.TRANSCRIBERS)}")
    ob = sub.add_parser("obsidian", help="import a collection catalogued only in Obsidian notes (dry run unless --apply)")
    ob.add_argument("collection", help="as named in the notes' source line, e.g. 'Frank Barrett Papers'")
    ob.add_argument("--apply", action="store_true", help="import; without it, only show what would happen")
    ob.add_argument("--as", dest="store_as", default="", help="file under this collection name in Carrel (e.g. one it already has)")
    ia = sub.add_parser("producer", help="import whole issues of an Internet Archive periodical (dry run unless --apply)")
    ia.add_argument("folder", type=Path, help="where the issues' PDFs are, or go with --download")
    ia.add_argument("--ia-collection", default="pub_american-beef-producer")
    ia.add_argument("--collection", default="American Cattle Producer", help="Carrel collection to file them under")
    ia.add_argument("--from", dest="first", type=int, default=1940)
    ia.add_argument("--to", dest="last", type=int, default=1961)
    ia.add_argument("--download", action="store_true", help="fetch the PDFs not in the folder yet (about 16 MB each)")
    ia.add_argument("--apply", action="store_true", help="import; without it, only show what would happen")
    pl = sub.add_parser("places", help="geocode place names against a local GeoNames download (dry run unless --apply)")
    pl.add_argument("--csv", type=Path, help="also write every name and its match to this file")
    pl.add_argument("--apply", action="store_true", help="store the confident matches (backs up first)")
    pl.add_argument("--all", action="store_true", help="also redo names that already have coordinates")
    kw = sub.add_parser("kwic", help="keyword in context: every use of a word or phrase, earliest first (read-only)")
    kw.add_argument("term")
    kw.add_argument("--from", dest="start", type=int)
    kw.add_argument("--to", dest="end", type=int)
    kw.add_argument("--width", type=int, default=50, help="characters either side (default 50)")
    sub.add_parser("mcp", help="a read-only MCP server over the database, on stdio, for agents (needs the mcp extra)")
    sa = sub.add_parser("see-also", help="what your notes put near an item or analysis note; with no argument, embed the"
                                         " vault's source and analysis notes on this Mac first (llm, free; #43)")
    sa.add_argument("near", nargs="?", help="an item id, or an analysis note's title")
    sa.add_argument("--limit", type=int, default=15)
    sub.add_parser("leads", help="read the analysis notes and embed new text for the MCP's similar (costs a little)")
    va = sub.add_parser("vault-adopt", help="match the vault's own source notes to items and adopt them (dry run unless --apply)")
    va.add_argument("--sheet", type=Path, help="write the matches that need a look to this CSV")
    va.add_argument("--reviewed", type=Path, help="a filled-in sheet: adopt each note's adopt_id too")
    va.add_argument("--apply", action="store_true")
    vr = sub.add_parser("vault-resync", help="rewrite Carrel's parts of every sent item's note (dry run unless --apply)")
    vr.add_argument("--apply", action="store_true")
    vr.add_argument("--item-only", action="store_true",
                    help="change only each note's item line, from Carrel's absolute path to a portable one (#41)")
    oc = sub.add_parser("ocr", help="free local text for search (PDF text layer, else Apple Vision) on items with none (dry run unless --apply)")
    oc.add_argument("--apply", action="store_true")
    oc.add_argument("--limit", type=int, help="stop after this many items")
    tp = sub.add_parser("topics", help="fit and store a nested topic model run (needs the analysis extra)")
    tp.add_argument("--scales", default="4,12,40", help="topics per level, coarse to fine")
    tp.add_argument("--seed", type=int, default=1)
    sc = sub.add_parser("score", help="score hand-made references (<item id>-name.md) against Gemini's transcriptions")
    sc.add_argument("refs", type=Path, nargs="?", help="folder of references (default: refs/ in the repo)")
    sc.add_argument("--reviewed", action="store_true", help="score your reviews instead: Gemini's text against what you reviewed")
    args = parser.parse_args(argv)

    cfg = config.load()
    if args.command == "mcp":  # before db.connect: an agent's server never migrates or backs up
        from carrel import agent, leads
        embed = leads.gemini_embedder() if os.environ.get("GEMINI_API_KEY") else None
        agent.serve(cfg.db_path, embed)
        return 0
    if args.command == "see-also" and args.near:  # read-only, like kwic
        from carrel import agent
        return see_also(agent.connect(cfg.db_path), args.near, args.limit, cfg.data_dir / "seealso.db")
    if args.command == "see-also":  # reads the vault, writes only data/seealso.db
        from carrel import seealso
        print(f"Embedding the notes in {cfg.vault_dir} and {cfg.notes_dir} with {seealso.MODEL}…")
        n = seealso.refresh(cfg.vault_dir, cfg.notes_dir, cfg.data_dir / "seealso.db")
        print(f"{n} passages in {cfg.data_dir / 'seealso.db'}.")
        return 0
    if args.command == "kwic":  # read-only, like mcp: safe while `just serve` runs
        from carrel import agent
        try:
            return kwic(agent.connect(cfg.db_path), args.term, args.start, args.end, args.width)
        except BrokenPipeError:  # `| head` closed the pipe; stop quietly (the Python docs' recipe)
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            return 0
    conn = db.connect(cfg.db_path, backup_dir=cfg.backup_dir)
    if args.command == "backup":
        print(db.backup(conn, cfg.backup_dir))
    elif args.command == "import":
        db.backup(conn, cfg.backup_dir)
        report = importer.import_export(conn, args.export, cfg.photo_roots)
        print(f"added {report.added}, already present {report.present}, skipped {len(report.skipped)},"
              f" re-linked {report.relinked} photos, {len(report.missing)} items with missing files")
        for title, reason in report.skipped:
            print(f"  skipped {title}: {reason}")
        for title, path in report.missing:
            print(f"  missing {title}: {path}")
    elif args.command == "newspapers":
        plan = newspapers.plan(conn, args.folder)
        print(newspapers.report(plan))
        if args.apply:
            db.backup(conn, cfg.backup_dir)
            added = [newspapers.add(conn, c, args.collection) for c in plan.clippings if c.status == "new"]
            print(f"imported {len(added)} items into '{args.collection}'")
        else:
            print("dry run: nothing imported; add --apply to import")
    elif args.command == "producer":
        from carrel import archive
        found = archive.plan(conn, args.ia_collection, args.folder, args.first, args.last)
        if args.download:
            args.folder.mkdir(parents=True, exist_ok=True)
            todo = [i for i in found if i.status == "missing"]
            for n, i in enumerate(todo, 1):
                print(f"downloading {n}/{len(todo)} {i.identifier}", flush=True)
                try:
                    i.path, i.status = archive.download(i, args.folder), "new"
                except httpx.HTTPError as e:  # IA can't serve some PDFs (500s); leave them missing, try again later
                    print(f"  failed: {e}")
        print(archive.report(found))
        if args.apply:
            db.backup(conn, cfg.backup_dir)
            added, unread = [], []
            for i in (i for i in found if i.status == "new"):
                try:
                    added.append(archive.add(conn, i, args.collection))
                except (OSError, RuntimeError) as e:  # iCloud can time out on a PDF it hasn't brought down; run again later
                    conn.rollback()
                    unread.append(i)
                    print(f"  couldn't read {i.path.name}: {e}")
            print(f"imported {len(added)} issues into '{args.collection}'"
                  + (f"; {len(unread)} couldn't be read, run again to retry them" if unread else ""))
        else:
            print("dry run: nothing imported; add --apply to import")
    elif args.command == "status":
        print_status(cfg, conn)
    elif args.command == "obsidian":
        from carrel import obsidian
        sources_dir = cfg.vault_dir  # the vault's "05 Sources"
        warn_unreadable_roots(cfg)
        print(f"Reading notes in {sources_dir} and looking for their scans under the photo folders…")
        found = obsidian.plan(conn, sources_dir, args.collection, files.build_index(cfg.photo_roots), args.store_as)
        print(obsidian.report(found, args.collection))
        if args.store_as:
            print(f"Filed in Carrel under '{args.store_as}'.")
        if not found and (close := obsidian.close_names(sources_dir, args.collection)):
            print(f"No notes name '{args.collection}'. Did you mean: {', '.join(close)}?")
        if args.apply:
            db.backup(conn, cfg.backup_dir)
            added = [obsidian.add(conn, s) for s in found if s.status == "new"]
            print(f"Imported {len(added)} items into '{args.store_as or args.collection}'.")
        else:
            print("Dry run: nothing imported; add --apply to import.")
    elif args.command == "ocr":
        from carrel import ocr
        todo = ocr.candidates(conn)[:args.limit]
        n_pages = conn.execute(f"SELECT count(*) FROM pages WHERE item_id IN ({','.join('?' * len(todo))})"
                               " AND NOT skip", todo).fetchone()[0] if todo else 0
        print(f"{len(todo)} items ({n_pages} pages) have no text yet")
        if not args.apply:
            print("dry run: nothing read; add --apply to read them (free, on this Mac)")
        elif todo:
            db.backup(conn, cfg.backup_dir)
            exe, start, failed = ocr.helper(cfg.data_dir / "bin"), time.monotonic(), 0
            for n, item_id in enumerate(todo, 1):
                try:
                    ocr.add(conn, item_id, exe)
                except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as e:
                    conn.rollback()  # iCloud still downloading, a missing file, an unreadable image: next time
                    failed += 1
                    print(f"  item {item_id}: {e}")
                if n % 25 == 0 or n == len(todo):
                    print(f"{n}/{len(todo)} items, {time.monotonic() - start:.0f} s", flush=True)
            print(f"read {len(todo) - failed} items; {failed} to try again")
    elif args.command == "places":
        from carrel import places
        folder = cfg.data_dir / "geonames"
        if not (folder / "US.txt").exists():
            print(f"No GeoNames files in {folder}; run `just geonames` first.")
            return 1
        print("Reading GeoNames (about 30 seconds)…")
        results = places.geocode(conn, folder)
        print(places.report(results))
        if args.csv:
            places.write_csv(results, args.csv)
            print(f"\nEvery name and its match: {args.csv}")
        if not args.all:
            kept = places.placed(conn)
            print(f"\n{len(kept):,} names already have coordinates and are kept (--all redoes them);"
                  f" {sum(r.confident and r.entity_id not in kept for r in results):,} new confident matches.")
        if args.apply:
            db.backup(conn, cfg.backup_dir)
            print(f"Saved coordinates for {places.save(conn, results, redo=args.all):,} place names;"
                  " see Analytics → Places.")
        else:
            print("Dry run: nothing saved; add --apply to store the confident matches.")
    elif args.command == "vault-adopt":
        found = vault.match_notes(conn, cfg.vault_dir)
        sure, review = vault.plan_adoption(conn, found, vault.read_review_sheet(args.reviewed) if args.reviewed else None)
        items = dict(conn.execute("SELECT id, vault_filename FROM items"))
        conflicts = []
        for note, item_id in sure:
            try:
                vault.prepare(conn, item_id, note, None, port=cfg.port, project=cfg.project)
            except vault.Conflict:
                conflicts.append(note)
        adopted = {n for n, _ in sure}
        hows = Counter(f["how"] for f in found if f["note"] in adopted)
        print(f"{len(found)} notes in {cfg.vault_dir} that no item has yet.")
        print(f"  adopt {len(sure)}: " + ", ".join(f"{n} {how}" for how, n in hows.items()))
        print(f"  of those, {len(conflicts)} have a transcription of their own that differs from Carrel's;"
              " they are left as they are and listed under Upkeep → Vault conflicts")
        print(f"  to review: {sum(1 for r in review if r['reason'] != 'no match')}; no match (left alone): "
              f"{sum(1 for r in review if r['reason'] == 'no match')}")
        old = [items[i] for _, i in sure if (items[i] or "").startswith("Carrel/")]
        if old:
            print(f"  {len(old)} items now in Carrel/ move to the adopted note; delete their old copies in Obsidian:")
            print("\n".join(f"    {cfg.vault_dir / name}" for name in old))
        lacking = [(r["id"], cfg.vault_dir / r["vault_filename"]) for r in conn.execute(
            "SELECT id, vault_filename FROM items i WHERE vault_filename NOT LIKE 'Carrel/%' AND NOT EXISTS"
            " (SELECT 1 FROM transcriptions t WHERE t.item_id=i.id AND trim(t.text) != '')")]
        lacking = [(i, p) for i, p in lacking if p.exists()
                   and vault._owned(p.read_text(encoding="utf-8", errors="replace"))[vault.OWNED.index("Transcription")]]
        if lacking:
            print(f"  {len(lacking)} adopted notes have a hand transcription Carrel lacks; --apply brings them in")
        if args.sheet:
            vault.write_review_sheet(conn, review, args.sheet, cfg.port)
            print(f"Review sheet: {args.sheet} (put an item id in adopt_id, then run with --reviewed)")
        if args.apply:
            db.backup(conn, cfg.backup_dir)
            for item_id, path in lacking:
                vault.take_hand_transcription(conn, item_id, path)
            failed = [n for n, i in sure if not vault.adopt(conn, n, i, cfg.vault_dir, port=cfg.port, project=cfg.project)]
            print(f"Adopted {len(sure)} notes; {len(failed)} conflicts to settle under Upkeep.")
        else:
            print("Dry run: nothing written; add --apply to adopt.")
    elif args.command == "vault-resync" and args.item_only:
        rows = conn.execute(
            "SELECT i.vault_filename, (SELECT path FROM pages p WHERE p.item_id=i.id ORDER BY position LIMIT 1)"
            " FROM items i WHERE coalesce(i.vault_filename, '') != '' ORDER BY i.id").fetchall()
        changes = []
        for name, first in rows:
            note = cfg.vault_dir / name
            if first and note.exists() and (text := vault.portable_item(note.read_text(encoding="utf-8"), first)):
                changes.append((note, text))
        print(f"{len(rows)} sent items: {len(changes)} notes would get a portable item line; nothing else in them changes.")
        if not args.apply:
            print("Dry run: nothing written; add --apply to change them.")
        elif changes:
            saved = cfg.backup_dir / f"notes-before-item-{datetime.now():%Y%m%d-%H%M%S}"
            saved.mkdir(parents=True)
            for note, text in changes:  # keep each note as it was, then change it
                (saved / note.name).write_bytes(note.read_bytes())
                vault._write(note, text.encode("utf-8"))
            print(f"Changed {len(changes)} notes; their old copies are in {saved}")
    elif args.command == "vault-resync":
        sent = [r[0] for r in conn.execute("SELECT id FROM items WHERE coalesce(vault_filename, '') != '' ORDER BY id")]
        if args.apply:
            db.backup(conn, cfg.backup_dir)
            conflicts = [i for i in sent if not vault.sync_safely(conn, i, cfg.vault_dir, port=cfg.port, project=cfg.project)]
            print(f"Resynced {len(sent) - len(conflicts)} notes; {len(conflicts)} conflicts to settle under Upkeep.")
        else:
            change, conflicts = 0, 0
            for i in sent:
                row = conn.execute("SELECT vault_filename, vault_fingerprint, vault_fields FROM items WHERE id=?", (i,)).fetchone()
                try:
                    text = vault.prepare(conn, i, cfg.vault_dir / row[0], row[1], port=cfg.port, project=cfg.project,
                                         fields=row[2])[0]
                    change += text is not None
                except vault.Conflict:
                    conflicts += 1
            print(f"{len(sent)} sent items: {change} notes would change, {conflicts} would be conflicts (left as they are).")
            print("Dry run: nothing written; add --apply to resync.")
    elif args.command == "leads":
        from carrel import leads
        if not cfg.notes_dir.is_dir():
            print(f"No notes folder at {cfg.notes_dir}; set notes_dir in config.toml.")
            return 1
        if not os.environ.get("GEMINI_API_KEY"):
            print("GEMINI_API_KEY is not set (embeddings use Gemini); run it with --env-file .env")
            return 1
        print(f"Reading notes in {cfg.notes_dir} and embedding new text…")
        r = leads.refresh(conn, cfg.notes_dir, leads.gemini_embedder())
        print(f"Notes: {r['notes_added']} new, {r['notes_changed']} changed, {r['notes_removed']} removed;"
              f" {r['notes_embedded']} embedded. Items embedded: {r['items_embedded']}."
              f" Estimated cost: ${r['estimated_cost']:.4f}.")
    elif args.command == "topics":
        from carrel import topics
        scales = tuple(int(s) for s in args.scales.split(","))
        print(f"Fitting {len(scales)} levels ({args.scales} topics); this takes a minute or so…")
        run_id = topics.run(conn, scales, args.seed)
        print(f"Stored topic run {run_id}; see Analytics → Topics.")
    elif args.command == "try":
        return try_model(conn, args.item, args.model)
    elif args.command == "score":
        if args.reviewed:
            print("\n".join(cer.score_reviewed(conn)))
            return 0
        refs = args.refs or cer.REFS
        if not refs.is_dir():
            print(f"No references folder at {refs}; add <item id>-name.md files there.")
            return 1
        print("\n".join(cer.score_refs(conn, refs)))
    elif args.command == "relink":
        warn_unreadable_roots(cfg)  # an unreadable folder looks empty, so nothing would be found
        relinked, still = importer.relink_all(conn, cfg.photo_roots)
        print(f"Re-linked {relinked} files; {still} still missing.")
    else:
        serve(cfg, conn, args.host)
    return 0


def kwic(conn, term: str, start, end, width: int) -> int:
    """A concordance: aligned on the phrase in a terminal; tab-separated (with titles) when piped."""
    from carrel import analysis
    result = analysis.terms_over_time(conn, [term], start, end)
    if not result["series"]:
        print("Give a word or phrase.")
        return 1
    years = [y["year"] for y in result["series"][0]["years"] if y["count"]]
    tty = sys.stdout.isatty()
    out = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    if not tty:
        out.writerow(["id", "date", "title", "before", "match", "after"])
    uses = docs = 0
    for year in years:
        for doc in analysis.term_context(conn, term, year, width=width, per_doc=10_000):
            docs += 1
            for h in doc["hits"]:
                uses += 1
                if tty:
                    print(f"#{doc['id']:<5} {doc['date'][:10]:<10}  {h['before'][-width:]:>{width}}"
                          f"  \033[1m{h['match']}\033[0m  {h['after'][:width]}")
                else:
                    out.writerow([doc["id"], doc["date"], doc["title"], h["before"], h["match"], h["after"]])
    if tty:
        print(f"\n{uses} uses in {docs} transcribed documents")
    return 0


def see_also(conn, near: str, limit: int, db_path: Path) -> int:
    """The sources and analysis notes closest to an item (by id) or an analysis note (by title)."""
    from carrel import agent
    found = agent.see_also(conn, **({"item_id": int(near)} if near.isdigit() else {"note": near}), limit=limit, db_path=db_path)
    if "error" in found:
        print(found["error"])
        return 1
    for r in found["results"]:
        where = f"#{r['id']}" if "id" in r else "note"
        print(f"{r['score']:.2f}  {where:<6} {(r.get('date') or '')[:10]:<10}  {r.get('title') or r['note']}")
    return 0


def try_model(conn, item_id: int, model: str) -> int:
    """A trial run: the text, tokens and cost, and scores against refs/ if there is a reference."""
    rows = conn.execute("SELECT * FROM pages WHERE item_id=? ORDER BY position", (item_id,)).fetchall()
    if not rows:
        print(f"No pages for item {item_id}.")
        return 1
    processor = jobs.processor_for(model)
    text = processor.transcribe([pages.to_part(r) for r in rows])
    print(text)
    print(f"{processor.model_name}: {len(rows)} page(s), {processor.input_tokens:,} in / "
          f"{processor.output_tokens:,} out tokens, ${processor.estimated_cost() or 0:.4f}")
    for ref in sorted(cer.REFS.glob(f"{item_id}-*.md")):
        print(cer.HEADER)
        print(cer.row(ref.stem, cer.score(ref.read_text(encoding="utf-8"), text)))
    return 0


UNREADABLE_HELP = ("allow the app you run Carrel from (e.g. Terminal) to read it: System Settings ›"
                   " Privacy & Security › Files and Folders, or Full Disk Access; then restart Carrel")


def _root_state(root) -> str:
    if not Path(root).exists():
        return "missing"
    return "exists, readable" if files.readable_root(root) else f"exists, NOT READABLE: {UNREADABLE_HELP}"


def warn_unreadable_roots(cfg: config.Config) -> None:
    for root in cfg.photo_roots:
        if Path(root).exists() and not files.readable_root(root):
            print(f"WARNING: can't read photos in {root}; {UNREADABLE_HELP}.")


def print_status(cfg: config.Config, conn) -> None:
    newest = max(cfg.backup_dir.glob("carrel-*.db"), default=None) if cfg.backup_dir.is_dir() else None
    count = lambda where: conn.execute(f"SELECT count(*) FROM items i WHERE {where}").fetchone()[0]
    jobs_by = dict(conn.execute("SELECT status, count(*) FROM jobs GROUP BY status").fetchall())
    print(f"database: {cfg.db_path}")
    print(f"vault: {cfg.vault_dir}")
    print(f"backups: {cfg.backup_dir}")
    print(f"offsite backups: {cfg.offsite_dir or 'off'}")
    print(f"newest backup: {datetime.strftime(datetime.fromtimestamp(newest.stat().st_mtime), '%Y-%m-%d %H:%M:%S') if newest else 'none'}")
    for root in cfg.photo_roots:
        print(f"photo root: {root} ({_root_state(root)})")
    if not cfg.photo_roots:
        print(f"photo root: none (set photo_roots in {cfg.data_dir / 'config.toml'})")
    print(f"items: {count('1')}")
    print(f"transcribed: {count('transcribed = 1')}")
    print(f"reviewed: {count(library.LATEST_REVIEWED + ' = 1')}")
    print(f"processed: {count('processed = 1')}")
    print(f"with missing files: {count(library.MISSING)}")
    print(f"sent to vault: {count('coalesce(vault_filename, \'\') != \'\'')}")
    print(f"vault conflicts: {count('vault_conflict = 1')}")
    print(f"jobs queued: {jobs_by.get('queued', 0)}, running: {jobs_by.get('running', 0)}, failed: {jobs_by.get('failed', 0)}")
    for key in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
        print(f"{key}: {'set' if os.environ.get(key) else 'not set'}")


def serve(cfg: config.Config, conn, host: str = "127.0.0.1") -> None:
    warn_unreadable_roots(cfg)
    db.backup(conn, cfg.backup_dir)
    copy_offsite(cfg)
    relinked, still = importer.relink_all(conn, cfg.photo_roots)
    print(f"Re-linked {relinked} files; {still} still missing.")
    requeued = jobs.recover(conn)
    worker = jobs.Worker(
        cfg.db_path,
        on_done=lambda c, item_id: vault.sync_safely(
            c, item_id, cfg.vault_dir, port=cfg.port, project=cfg.project),
    )
    worker.start()
    threading.Thread(target=_daily_backups, args=(cfg, worker.stopping), daemon=True,
                     name="carrel-backups").start()
    print(f"Carrel: http://127.0.0.1:{cfg.port}  ({requeued} interrupted jobs requeued)")
    web.create_app(cfg, worker).run(host=host, port=cfg.port, threaded=True,
                                     load_dotenv=False)  # `uv run --env-file .env` loads it


def copy_offsite(cfg: config.Config) -> None:
    if cfg.offsite_dir:
        try:
            if copied := db.copy_offsite(cfg.backup_dir, cfg.offsite_dir):
                print(f"Copied backup offsite: {copied}")
        except OSError as e:  # e.g. the terminal may not read/write iCloud Drive; local backups still work
            print(f"WARNING: couldn't copy a backup to {cfg.offsite_dir}: {e}")


def _daily_backups(cfg: config.Config, stopping: threading.Event) -> None:
    conn = db.connect(cfg.db_path)
    while not stopping.wait(3600):
        try:
            db.backup_if_due(conn, cfg.backup_dir)
            copy_offsite(cfg)
        except Exception:  # a failed tick must not end the daily backups
            traceback.print_exc()
