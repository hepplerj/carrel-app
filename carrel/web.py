"""Flask app: Library, item pages, activity, upkeep and entities."""

import hashlib
import html
import io
import json
import re
import secrets
import sqlite3
import threading
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from flask import (Blueprint, Flask, Response, abort, current_app, flash, g, make_response, redirect,
                   render_template, request, send_file, url_for)

import markdown
from markupsafe import Markup

from carrel import (agent, analysis, config, db, entities, files, gemini, importer, inbox, jobs, library, notes, ocr, pages,
                    variants, vault, versions)

STATIC = Path(__file__).parent / "static"
URL_ATTR = re.compile(r'\b(href|src)\s*=\s*"([^"]*)"', re.I)
SAFE_SCHEMES = ("http", "https", "mailto", "obsidian")


def safe_links(rendered: str) -> str:
    """Rendered notes with any link or image whose scheme isn't an everyday one pointed at "#". The
    address is read as a browser would: entities decoded, spaces and control characters dropped."""
    def check(m):
        url = re.sub(r"[\x00-\x20]", "", html.unescape(m.group(2)))
        scheme = re.match(r"([a-z][a-z0-9+.-]*):", url, re.I)
        return m.group(0) if not scheme or scheme.group(1).lower() in SAFE_SCHEMES else f'{m.group(1)}="#"'
    return URL_ATTR.sub(check, rendered)


bp = Blueprint("carrel", __name__)


def create_app(cfg: config.Config, worker: jobs.Worker | None = None) -> Flask:
    app = Flask(__name__)
    app.secret_key = secrets.token_hex(16)  # local only; used for flash messages
    app.config.update(
        CARREL=cfg, WORKER=worker,
        # Same format as SQLite's datetime('now'), for "spent this session".
        STARTED=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )
    app.jinja_env.globals["status_label"] = library.status_label
    app.jinja_env.globals["display_title"] = library.display_title
    app.jinja_env.globals["split_names"] = library.split_names
    app.jinja_env.filters["fromjson"] = json.loads
    app.jinja_env.filters["friendly_error"] = library.friendly_error
    app.jinja_env.globals["transcribers"] = jobs.TRANSCRIBERS
    app.jinja_env.globals["kind_labels"] = entities.KIND_LABELS
    app.jinja_env.globals["declined_page"] = gemini.DECLINED_PAGE
    app.jinja_env.globals["notes_template"] = versions.NOTES_TEMPLATE
    app.register_blueprint(bp)

    @app.before_request
    def guard():
        if request.host.rsplit(":", 1)[0].strip("[]") not in ("127.0.0.1", "localhost"):
            abort(400)  # DNS rebinding
        if request.method == "POST":
            site, origin = request.headers.get("Sec-Fetch-Site"), request.headers.get("Origin")
            if (site and site not in ("same-origin", "none")) or (
                    origin and urlsplit(origin).netloc != request.host):
                abort(403)  # cross-site request

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    @app.context_processor
    def chrome():
        worker = current_app.config["WORKER"]
        conn, htmx = get_conn(), bool(request.headers.get("HX-Request") or request.headers.get("X-Autosave"))  # htmx and autosave answers are fragments: no sidebar to feed
        conflicts = 0 if htmx else conn.execute("SELECT count(*) FROM items WHERE vault_conflict=1").fetchone()[0]
        return {"paused": worker.paused_reason if worker else None, "conflicts": conflicts,
                "nav_lists": [] if htmx else [r["name"] for r in library.lists(conn)],
                "nav_quick": library.QUICK, "nav_views": library.RECENT, "nav_recent_days": library.RECENT_DAYS}

    return app


def get_cfg() -> config.Config:
    return current_app.config["CARREL"]


def get_conn():
    if "conn" not in g:
        g.conn = db.connect(get_cfg().db_path)
    return g.conn


BUSY = "A transcription job for this item is queued or running; try again when it finishes.", 409


def mirror(item_ids) -> None:
    """Rewrite the vault copy of each item that has been sent (no-op for the rest)."""
    cfg, conn = get_cfg(), get_conn()
    for item_id in item_ids:
        vault.sync_safely(conn, item_id, cfg.vault_dir, port=cfg.port, project=cfg.project)


def refresh(message: str):
    """htmx response: show `message` after the page reloads."""
    flash(message)
    response = make_response(message)
    response.headers["HX-Refresh"] = "true"
    return response


def missing_image(error=None, path=None):
    """Placeholder SVG for a page that can't be shown: still in iCloud, unreadable, or missing."""
    if isinstance(error, pages.ICloudPending):
        name = "icloud.svg"
    elif path and files.dataless(path):  # offloaded, and reading it on demand failed: fetch it for next time
        files.request_download(path)
        name = "icloud.svg"
    elif isinstance(error, PermissionError) or (path and not files.readable_file(path)):
        name = "unreadable.svg"
    elif error is not None and not isinstance(error, pages.MissingFile):
        name = "unsupported.svg"  # readable but corrupt or in a format we can't render
    else:
        name = "missing.svg"
    return send_file(STATIC / name, mimetype="image/svg+xml")


def chosen_model() -> str:
    """The model picked in a form's menu ('' = the default); anything unknown is refused."""
    model = request.form.get("model", "")
    if model and model not in jobs.TRANSCRIBERS:
        abort(400)
    return model


def queued_message(ids, only_declined: bool = False) -> str:
    queued = jobs.enqueue(get_conn(), ids, model=chosen_model(), only_declined=only_declined)
    off = sum(1 for i in ids if jobs.no_transcribe(get_conn(), i))
    skipped = sum(1 for i in ids if not jobs.no_transcribe(get_conn(), i) and jobs.has_missing_files(get_conn(), i))
    message = f"Queued {queued} for transcription"
    if off:
        message += f"; {off} set to not transcribe"
    if skipped:
        message += f"; {skipped} skipped because files are missing or still downloading from iCloud"
    return message + "."


def checked_ids(name: str = "item_id") -> list[int]:
    """The item ids a form sent, without any that aren't numbers or no longer exist (a stale tab)."""
    ids = request.form.getlist(name, type=int)
    known = {r[0] for r in get_conn().execute(
        f"SELECT id FROM items WHERE id IN ({','.join('?' * len(ids))})", ids)}
    return [i for i in ids if i in known]


def bulk_ids() -> list[int]:
    """The checked items, or every item the Library's filters match when "Select all N" was chosen."""
    if request.form.get("scope") == "all":
        rows, _ = library.query_items(get_conn(), page=1, page_size=1_000_000, **filters_from(request.form))
        return [r["id"] for r in rows]
    return checked_ids()


def filters_from(source) -> dict:
    return {"q": source.get("q", "").strip(), "status": source.get("status", ""),
            "collection": source.get("collection", ""), "doc_type": source.get("doc_type", ""),
            "creator": source.get("creator", ""),
            "length": source.get("length", "") if source.get("length") in library.LENGTHS else "",
            "entity_id": source.get("entity", type=int), "list": source.get("list", "").strip(),
            "sort": source.get("sort", "") if source.get("sort", "").lstrip("-") in library.SORTS else "",
            "recent": source.get("recent", "") if source.get("recent") in library.RECENT else "",
            "year_from": source.get("from", type=int), "year_to": source.get("to", type=int),
            "badge": source.get("badge", "") if source.get("badge") in library.STATES else "",
            "vault": source.get("vault", "") if source.get("vault") in library.VAULT else ""}


FILTER_KEYS = ("q", "status", "collection", "doc_type", "entity", "creator", "length", "list", "sort", "recent", "from", "to", "badge", "vault")


@bp.get("/")
def library_page():
    filters = filters_from(request.args)
    page = max(request.args.get("page", 1, type=int), 1)
    rows, total = library.query_items(get_conn(), page=page, **filters)
    todo_ids = library.untranscribed_in(get_conn(), **filters)
    entity = entities.get(get_conn(), filters["entity_id"]) if filters["entity_id"] else None
    query = {k: v for k, v in request.args.items() if k != "page" and v}
    return render_template(
        "library.html", rows=rows, total=total, page=page, page_size=library.PAGE_SIZE,
        filters=filters, sort=library.effective_sort(filters['sort'], filters['recent'], filters['q']),
        year_group=library.year_group, facets=library.facets(get_conn()), entity=entity, lists=library.lists(get_conn(), **filters),
        views=library.RECENT, view_counts=library.recent_counts(get_conn(), **filters),
        quick=library.QUICK, quick_counts=library.quick_counts(get_conn(), **filters),
        # All items and the quick filters keep the search and other filters but leave a list or recent view.
        scope_link=lambda status="": {k: v for k, v in {**query, "list": "", "recent": "", "status": status}.items() if v},
        query=query, item_query={k: v for k, v in query.items() if k in FILTER_KEYS},
        clear=lambda *keys: {k: v for k, v in query.items() if k not in keys},
        view_name=filters["list"] or (library.RECENT[filters["recent"]][0] if filters["recent"]
                                      else {s: n for n, s in library.QUICK.items()}.get(filters["status"], "All items")),
        # Clear all keeps the sidebar's scope (list, recent view) and the sort.
        clear_all={k: v for k, v in query.items() if k in ("list", "recent", "sort")},
        creator_link=lambda name: {**query, "creator": name}, vault_dir=get_cfg().vault_dir,
        todo_count=len(todo_ids), lengths=library.LENGTHS, vaults=library.VAULT,
    )


@bp.get("/jump")
def jump():
    """The header's Jump to box: matches as you type (issue #38)."""
    q = request.args.get("q", "")
    return render_template("_jump.html", q=q.strip(), found=library.jump(get_conn(), q))


@bp.get("/items/<int:item_id>/see-also")
def item_see_also(item_id):
    """The item page's See also fold, loaded when it's first opened (the index takes a few seconds to load)."""
    return render_template("_see_also.html", found=agent.see_also(get_conn(), item_id=item_id, limit=12,
                                                                  db_path=get_cfg().data_dir / "seealso.db"))


@bp.get("/items/<int:item_id>/peek")
def item_peek(item_id):
    """The Library's slide-out: an item's metadata and summary, without leaving the list."""
    conn = get_conn()
    row = library.item_row(conn, item_id)
    if row is None:
        abort(404)
    return render_template(
        "_peek.html", row=row, lists=library.item_lists(conn, item_id),
        page_ids=[r[0] for r in conn.execute(
            "SELECT id FROM pages WHERE item_id=? ORDER BY position LIMIT 4", (item_id,))],
        item_entities=[e for e in entities.for_item(conn, item_id) if e["accepted"]],
        item_query={k: v for k, v in request.args.items() if k in FILTER_KEYS and v})


@bp.get("/thumb/<int:page_id>")
def thumb(page_id):
    row = get_page(page_id)
    try:
        return send_file(pages.thumbnail(row, get_cfg().data_dir / "thumbs"))
    except pages.MissingFile as e:
        return missing_image(e)
    except Exception as e:  # unreadable, corrupt or unsupported: a placeholder, never a broken image
        current_app.logger.warning("can't show page %s (%s): %s", page_id, row["path"], e)
        return missing_image(e, row["path"])


@bp.get("/badge/<int:item_id>")
def badge(item_id):
    row = library.item_row(get_conn(), item_id)
    if row is None:
        abort(404)
    return render_template("_badge.html", row=row, icon=request.args.get("icon"))


@bp.post("/bulk")
def bulk():
    ids = bulk_ids()
    action = request.form.get("action")
    if not ids:
        return refresh("Nothing was checked.")
    conn = get_conn()
    if action == "transcribe":
        return refresh(queued_message(ids))
    if action == "list":
        name = request.form.get("list_name", "").strip()
        if not name:
            return refresh("Type a list name first.")
        library.add_to_list(conn, ids, name)
        return refresh(f"Added {len(ids)} to the list “{name}”.")
    if action == "no-transcribe":
        free = [i for i in ids if not jobs.busy(conn, i)]
        conn.executemany("UPDATE items SET no_transcribe=1, updated_at=datetime('now') WHERE id=?",
                         [(i,) for i in free])
        conn.commit()
        waiting = len(ids) - len(free)
        return refresh(f"{len(free)} set to not transcribe." + (
            f" {waiting} left alone: queued or running." if waiting else ""))
    if action == "allow-transcribe":
        conn.executemany("UPDATE items SET no_transcribe=0, updated_at=datetime('now') WHERE id=?", [(i,) for i in ids])
        conn.commit()
        return refresh(f"{len(ids)} can be transcribed again.")
    if action == "processed":
        conn.executemany("UPDATE items SET processed=1, updated_at=datetime('now') WHERE id=?",
                         [(i,) for i in ids])
        conn.commit()
        mirror(ids)
        return refresh(f"Marked {len(ids)} processed.")
    if action == "send":
        cfg, sent, conflicts, failed = get_cfg(), 0, 0, []
        for item_id in ids:
            try:
                vault.send(conn, item_id, cfg.vault_dir, port=cfg.port, project=cfg.project)
                sent += 1
            except vault.Conflict:
                conn.execute("UPDATE items SET vault_conflict=1 WHERE id=?", (item_id,))
                conn.commit()
                conflicts += 1
            except Exception as e:  # keep going; report at the end
                failed.append(str(e))
        message = f"Sent {sent} to the vault"
        if conflicts:
            message += f"; {conflicts} conflict{'s' * (conflicts != 1)}"
        if failed:
            message += f"; {len(failed)} failed: {failed[0]}"
        return refresh(message + ".")
    abort(400)


@bp.get("/export.xlsx")
def export_library():
    """The Library's current view (filters and sort, every page) as a Newman-style workbook."""
    from carrel import export
    filters = filters_from(request.args)
    rows, _ = library.query_items(get_conn(), page=1, page_size=1_000_000, **filters)
    described = "; ".join(f"{k} {v}" for k, v in request.args.items() if k in FILTER_KEYS and v)
    return Response(export.workbook(get_conn(), rows, get_cfg().port, described), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="carrel-sources-{datetime.now():%Y-%m-%d}.xlsx"'})


@bp.post("/transcribe/review")
def transcribe_review():
    """The review dialog for a bulk run: what will run, what's skipped, and the cost per model."""
    if request.form.get("scope") == "matching":
        ids = library.untranscribed_in(get_conn(), **filters_from(request.form))
    else:
        ids = bulk_ids()
    plan = jobs.review(get_conn(), ids)
    costs = {m: (plan["pages"] * per_page, plan["declined"] * per_page)
             for m, (_, per_page) in jobs.TRANSCRIBERS.items()}
    return render_template("_review.html", plan=plan, costs=costs, chosen=len(ids),
                           default_model=request.form.get("model", ""))


@bp.post("/transcribe/queue")
def transcribe_queue():
    declined_only = request.form.get("pages") == "declined"
    ids = checked_ids("partial_id" if declined_only else "item_id")
    if not ids:
        return refresh("Nothing to queue.")
    return refresh(queued_message(ids, only_declined=declined_only))


EDITABLE = ("title", "doc_type", "date", "creator", "recipient", "publisher", "archive",
            "collection", "box", "folder", "page")


def get_item(item_id):
    item = get_conn().execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    return item


def back_to_item(item_id):
    mirror([item_id])
    if request.headers.get("X-Autosave"):  # the item page saving as you type (issue #39): no page to redraw,
        conn, item = get_conn(), get_item(item_id)  # only the parts of it that the save changes
        return render_template("_item_parts.html", parts=True, item=item, **item_parts(conn, item),
                               **page_state(conn, item_id))
    return redirect(url_for("carrel.item_page", item_id=item_id), 303)


def tag_context(item_id) -> dict:
    return {"item_entities": entities.for_item(get_conn(), item_id), "kinds": entities.KINDS}


def tags_response(item_id):
    """htmx gets just the re-rendered tag sections; plain form posts get the usual redirect."""
    if not request.headers.get("HX-Request"):
        return back_to_item(item_id)
    mirror([item_id])
    return render_template("_tags.html", item=get_item(item_id), **tag_context(item_id))


@bp.get("/items/<int:item_id>")
def item_page(item_id):
    conn = get_conn()
    item = get_item(item_id)
    parts = item_parts(conn, item)
    transcription, notes_text = parts["transcription"], parts["notes_text"]
    history = versions.transcription_history(conn, item_id)
    cut_into = conn.execute(
        "SELECT DISTINCT a.id, a.title FROM pages p JOIN pages q ON q.source_page_id = p.id"
        " JOIN items a ON a.id = q.item_id WHERE p.item_id=? ORDER BY a.id", (item_id,)).fetchall()
    appended_to = json.loads(item["extra"]).get("appended_to")
    # Where this might belong: the same paper on the same date first (a clipping continued on another page).
    append_choices = conn.execute(
        f"SELECT i.id, i.title, i.publisher, i.date, i.page FROM items i WHERE i.id != ? AND i.publisher != ''"
        f" AND i.publisher = ? AND i.date = ? AND NOT {library.ARCHIVED} ORDER BY cast(i.page AS integer), i.id",
        (item_id, item["publisher"], item["date"])).fetchall()
    return render_template(
        "item.html", **viewer_context(conn, item), **parts, past_names=library.past_names(conn),
        vault_dir=get_cfg().vault_dir,
        field_values=library.field_values(conn),
        **tag_context(item_id),
        history=history,
        current_prompts=history[0] if history else {},
        page_models=json.loads(transcription["page_models"]) if transcription else [],
        fallback_model=gemini.DEFAULT_FALLBACK_MODEL,
        notes_html=safe_links(markdown.markdown(notes_text.replace("<", "&lt;"))),
        notes_versions=versions.notes_history(conn, item_id),
        cut_into=cut_into, appended_to=appended_to, append_choices=append_choices, item_lists=library.item_lists(conn, item_id), all_lists=library.lists(conn),
    )


def item_parts(conn, item) -> dict:
    """What _item_parts.html needs beside page_state: the parts of the item page a save changes away from
    its own form (title, status line, the rows of actions, paragraph links). An autosave gets just these back."""
    item_id = item["id"]
    transcription = versions.current_transcription(conn, item_id)
    notes_text = versions.current_notes(conn, item_id)
    transcription_text = transcription["text"] if transcription else ""
    lead_titles = defaultdict(list)  # block id -> the themes anchored in it (Leads, and old highlights)
    for h in conn.execute("SELECT theme, block_id FROM highlights WHERE item_id=? ORDER BY id", (item_id,)):
        if h["theme"] not in lead_titles[h["block_id"]]:
            lead_titles[h["block_id"]].append(h["theme"])
    paragraphs = [
        (pid, preview, notes.link(item["vault_filename"], pid) if item["vault_filename"] else None, lead_titles.get(pid, []))
        for pid, preview in notes.paragraphs_with_ids(notes_text)
        + notes.paragraphs_with_ids(transcription_text)
    ]
    return dict(
        status_row=library.item_row(conn, item_id), gemini_fields=json.loads(item["gemini_fields"]),
        transcription=transcription, notes_text=notes_text, paragraphs=paragraphs,
        needs_confirm=bool(transcription and (transcription["reviewed"] or notes.ids_in(transcription_text))),
    )


def page_state(conn, item_id) -> dict:
    """An item's pages, whether a job holds it, and the page files that can't be read just now."""
    rows = conn.execute("SELECT * FROM pages WHERE item_id=? ORDER BY position", (item_id,)).fetchall()
    return dict(pages=rows, busy=jobs.busy(conn, item_id),
                unusable=[(r["path"], files.status(r["path"])) for r in rows if files.status(r["path"]) != "ok"])


def viewer_context(conn, item) -> dict:
    """What _viewer.html and the previous/next links need, for the item and review pages."""
    item_id = item["id"]
    state = page_state(conn, item_id)
    page_rows = state["pages"]
    page_index = min(max(request.args.get("page", 1, type=int), 1), max(len(page_rows), 1)) - 1
    articles = conn.execute(
        "SELECT a.id, a.title, min(f.page) AS page FROM items a JOIN pages q ON q.item_id = a.id"
        " JOIN pages s ON s.id = q.source_page_id JOIN items f ON f.id = s.item_id"
        " WHERE f.publisher=? AND f.date=? GROUP BY a.id ORDER BY a.id",
        (item["publisher"], item["date"])).fetchall()
    prev_id, next_id, position, total = library.neighbors(
        conn, item_id, **filters_from(request.args))
    return dict(
        item=item, **state, page_index=page_index, articles=articles,
        filter_query={k: v for k, v in request.args.items() if k in FILTER_KEYS and v},
        prev_id=prev_id, next_id=next_id, position=position, total=total,
        regions=[region_data(conn, p, len(page_rows)) for p in page_rows],
    )


@bp.get("/items/<int:item_id>/review")
def review_page(item_id):
    """Page image beside its editable transcription, for working through a filtered list."""
    conn = get_conn()
    item = get_item(item_id)
    return render_template("review.html", **viewer_context(conn, item), row=library.item_row(conn, item_id),
                           transcription=versions.current_transcription(conn, item_id))


@bp.post("/items/<int:item_id>/review-next")
def review_next(item_id):
    """Save any edit, mark reviewed (action=next), then go to the next item in the same filter."""
    conn = get_conn()
    get_item(item_id)
    if jobs.busy(conn, item_id):
        return BUSY
    filters = filters_from(request.form)
    query = {"entity" if k == "entity_id" else k: v for k, v in filters.items() if v}
    _, next_id, _, _ = library.neighbors(conn, item_id, **filters)  # before marking: it may leave the list
    if versions.current_transcription(conn, item_id) is not None:
        if "text" in request.form:
            versions.edit_transcription(conn, item_id, request.form["text"])
        current = versions.current_transcription(conn, item_id)
        if request.form.get("action") == "next" and not current["reviewed"]:
            versions.mark_reviewed(conn, item_id)
        mirror([item_id])
    if request.form.get("action") == "save":
        return redirect(url_for("carrel.review_page", item_id=item_id, **query), 303)
    if next_id is None:
        flash("That was the last item in this list.")
        return redirect(url_for("carrel.library_page", **query), 303)
    return redirect(url_for("carrel.review_page", item_id=next_id, **query), 303)


def region_data(conn, page, npages) -> dict:
    """What the viewer needs to draw regions on a page: a whole page (articles cut from it),
    a piece of an article (its siblings cut from the same page), or neither (a Tropy crop)."""
    piece = page["source_page_id"] is not None
    kind = "piece" if piece else "source" if page["crop_w"] is None else "none"
    others = conn.execute(
        "SELECT q.*, a.title FROM pages q JOIN items a ON a.id = q.item_id"
        " WHERE q.source_page_id=? AND q.id != ? ORDER BY q.id",
        (page["source_page_id"] if piece else page["id"], page["id"])).fetchall()
    box = lambda r: {"x": r["crop_x"], "y": r["crop_y"], "w": r["crop_w"], "h": r["crop_h"]}
    return {
        "kind": kind, "crop": box(page) if piece else None, "last": piece and npages == 1,
        "outlines": kind == "source" and not page["angle"],  # the normal view is the whole page
        "whole": url_for("carrel.full_page", page_id=page["id"], whole=1),
        "regions": [{**box(r), "href": url_for("carrel.item_page", item_id=r["item_id"]),
                     "title": r["title"] or f"Article {r['item_id']}"} for r in others],
        "urls": {"cut": url_for("carrel.cut_region", page_id=page["id"]),
                 "adjust": url_for("carrel.adjust_region", page_id=page["id"]),
                 "remove": url_for("carrel.remove_region", page_id=page["id"])},
    }


@bp.get("/page/<int:page_id>/full")
def full_page(page_id):
    row = get_page(page_id)
    if request.args.get("whole"):  # the uncropped, unrotated page that regions are drawn on
        row = {**dict(row), "crop_w": None, "angle": 0}
    try:
        image = pages.render(row)
    except pages.MissingFile as e:
        return missing_image(e)
    except Exception as e:  # unreadable, corrupt or unsupported: a placeholder, never a broken image
        current_app.logger.warning("can't show page %s (%s): %s", page_id, row["path"], e)
        return missing_image(e, row["path"])
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=90)
    buf.seek(0)
    return send_file(buf, mimetype="image/jpeg")



def get_page(page_id):
    page = get_conn().execute("SELECT * FROM pages WHERE id=?", (page_id,)).fetchone()
    if page is None:
        abort(404)
    return page


def region_from(form) -> tuple[int, int, int, int]:
    """x, y, w, h in page pixels; render() clips anything past the edges."""
    try:
        x, y, w, h = (round(float(form[k])) for k in ("x", "y", "w", "h"))
    except (KeyError, ValueError):
        abort(400)
    if x < 0 or y < 0 or w < 10 or h < 10:
        abort(400)
    return x, y, w, h


def drop_thumbs(page_id) -> None:
    for cached in (get_cfg().data_dir / "thumbs").glob(f"{page_id}-*.jpg"):
        cached.unlink(missing_ok=True)


def to_page(page):
    """Redirect to the item page showing this page."""
    index = get_conn().execute("SELECT count(*) FROM pages WHERE item_id=? AND position <= ?",
                               (page["item_id"], page["position"])).fetchone()[0]
    return redirect(url_for("carrel.item_page", item_id=page["item_id"], page=index), 303)


@bp.post("/pages/<int:page_id>/regions")
def cut_region(page_id):
    """Cut a region of a whole page into a new article item, or onto the end of an existing one."""
    conn = get_conn()
    source = get_page(page_id)
    if source["crop_w"] is not None:
        abort(400)  # already a region; draw on the whole page
    x, y, w, h = region_from(request.form)
    article_id = request.form.get("article", type=int)
    if article_id:
        get_item(article_id)
        if jobs.busy(conn, article_id):
            return BUSY
    else:
        article_id = conn.execute(
            "INSERT INTO items (doc_type, date, publisher, archive, collection, box, folder, page)"
            " SELECT doc_type, date, publisher, archive, collection, box, folder, page"
            " FROM items WHERE id=?", (source["item_id"],)).lastrowid
        conn.execute("INSERT INTO tags SELECT ?, tag FROM tags WHERE item_id=?",
                     (article_id, source["item_id"]))
    position = conn.execute("SELECT coalesce(max(position), 0) + 1 FROM pages WHERE item_id=?",
                            (article_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO pages (item_id, position, path, mimetype, pdf_page, width, height, angle,"
        " missing, checksum, size, crop_x, crop_y, crop_w, crop_h, source_page_id)"
        " SELECT ?, ?, path, mimetype, pdf_page, width, height, angle, missing, checksum, size,"
        " ?, ?, ?, ?, id FROM pages WHERE id=?",
        (article_id, position, x, y, w, h, page_id))
    db.reindex(conn, article_id)
    conn.commit()
    mirror([article_id])
    link = Markup('<a href="{}">{}</a>').format(url_for(".item_page", item_id=article_id), article_id)
    flash(Markup("Region saved to article {}").format(link) + (f", page {position}." if position > 1 else "."))
    return to_page(source)


def get_piece(page_id):
    page = get_page(page_id)
    if page["source_page_id"] is None:
        abort(400)  # only regions cut in Carrel are adjusted here, not Tropy selections
    return page


@bp.post("/pages/<int:page_id>/region")
def adjust_region(page_id):
    conn = get_conn()
    piece = get_piece(page_id)
    if jobs.busy(conn, piece["item_id"]):
        return BUSY
    conn.execute("UPDATE pages SET crop_x=?, crop_y=?, crop_w=?, crop_h=? WHERE id=?",
                 (*region_from(request.form), page_id))
    conn.commit()
    drop_thumbs(page_id)
    flash("Region adjusted. Re-transcribe to read the new region.")
    return to_page(piece)


@bp.post("/pages/<int:page_id>/region/delete")
def remove_region(page_id):
    """Remove a region; an article left with no regions is deleted with it."""
    conn = get_conn()
    piece = get_piece(page_id)
    item_id = piece["item_id"]
    if jobs.busy(conn, item_id):
        return BUSY
    current = versions.current_transcription(conn, item_id)
    if current and current["reviewed"]:
        return "This article's transcription is reviewed, so its regions can't be removed.", 409
    source = conn.execute("SELECT * FROM pages WHERE id=?", (piece["source_page_id"],)).fetchone()
    last = not conn.execute("SELECT 1 FROM pages WHERE item_id=? AND id!=?", (item_id, page_id)).fetchone()
    if last:  # the article goes with it, and its versions and notes: keep a copy
        db.backup(conn, get_cfg().backup_dir)
    conn.execute("DELETE FROM pages WHERE id=?", (page_id,))
    drop_thumbs(page_id)
    if not last:
        conn.commit()
        flash("Region removed.")
        return back_to_item(item_id)
    conn.execute("DELETE FROM items WHERE id=?", (item_id,))
    db.reindex(conn, item_id)  # drops its search row
    conn.commit()
    flash(f"Region removed; article {item_id} had no other regions and was deleted.")
    return to_page(source) if source else redirect(url_for("carrel.library_page"), 303)


@bp.post("/items/<int:item_id>/metadata")
def save_metadata(item_id):
    conn = get_conn()
    item = get_item(item_id)
    if jobs.busy(conn, item_id):
        return BUSY
    values = {field: request.form.get(field, item[field] or "").strip() for field in EDITABLE}  # not posted: kept
    for field in ("creator", "recipient"):
        values[field] = library.join_names(library.split_names(values[field]))
    # A Gemini-filled field keeps its marker only while its value is unchanged.
    still_gemini = [f for f in json.loads(item["gemini_fields"]) if values.get(f) == item[f]]
    assignments = ", ".join(f"{field}=?" for field in EDITABLE)
    conn.execute(
        f"UPDATE items SET {assignments}, gemini_fields=?,"
        " updated_at=datetime('now') WHERE id=?",
        [*values.values(), json.dumps(still_gemini), item_id],
    )
    db.reindex(conn, item_id)
    conn.commit()
    return back_to_item(item_id)


@bp.post("/items/<int:item_id>/processed")
def toggle_processed(item_id):
    get_item(item_id)
    get_conn().execute("UPDATE items SET processed=?, updated_at=datetime('now') WHERE id=?",
                       (int(request.form.get("value") == "1"), item_id))
    get_conn().commit()
    return back_to_item(item_id)


@bp.post("/items/<int:item_id>/lists")
def item_list(item_id):
    get_item(item_id)
    name = request.form.get("name", "").strip()
    if name and request.form.get("remove"):
        library.remove_from_list(get_conn(), item_id, name)
    elif name:
        library.add_to_list(get_conn(), [item_id], name)
    return redirect(url_for("carrel.item_page", item_id=item_id, **{k: v for k, v in request.args.items() if k in FILTER_KEYS}) + "#lists", 303)


@bp.post("/items/<int:item_id>/no-transcribe")
def toggle_no_transcribe(item_id):
    get_item(item_id)
    if jobs.busy(get_conn(), item_id):
        return BUSY
    get_conn().execute("UPDATE items SET no_transcribe=?, updated_at=datetime('now') WHERE id=?",
                       (int(request.form.get("value") == "1"), item_id))
    get_conn().commit()
    return back_to_item(item_id)


@bp.post("/items/<int:item_id>/append")
def append_item(item_id):
    """Put this item's pages and transcription after another item's (the reverse of a split)."""
    get_item(item_id)
    conn = get_conn()
    target_id = request.form.get("other", type=int) or request.form.get("target", type=int)
    if not target_id:
        flash("Choose the item to append this to.")
        return redirect(url_for("carrel.item_page", item_id=item_id), 303)
    if jobs.busy(conn, item_id) or jobs.busy(conn, target_id):
        return "A transcription job for one of these items is queued or running; try again when it finishes.", 409
    db.backup(conn, get_cfg().backup_dir)
    try:
        versions.append_item(conn, item_id, target_id)
    except ValueError as e:
        conn.rollback()
        flash(f"Not appended: {e}.")
        return redirect(url_for("carrel.item_page", item_id=item_id), 303)
    mirror([target_id])
    sent = " Its vault note was left as it was." if get_item(item_id)["vault_filename"] else ""
    flash(Markup("Appended item {} here: its pages and transcription follow this item's.{}").format(
        Markup('<a href="{}">{}</a>').format(url_for(".item_page", item_id=item_id), item_id), sent))
    return redirect(url_for("carrel.item_page", item_id=target_id), 303)


@bp.post("/items/<int:item_id>/split")
def split_page(item_id):
    """Move the page being viewed to a new item of its own (e.g. a -2 clipping of another article)."""
    get_item(item_id)
    conn = get_conn()
    if jobs.busy(conn, item_id):
        return BUSY
    db.backup(conn, get_cfg().backup_dir)
    try:
        new_id = versions.split_page(conn, item_id, request.form.get("page_id", type=int))
    except ValueError as e:
        conn.rollback()
        return str(e), 400
    mirror([item_id])
    flash("Split that page into this new item; the original keeps its other pages.")
    return redirect(url_for("carrel.item_page", item_id=new_id), 303)


@bp.post("/items/<int:item_id>/pages/<int:page_id>/skip")
def skip_page(item_id, page_id):
    """Leave a page out of transcription (or bring it back); the photo itself is untouched."""
    get_item(item_id)
    conn = get_conn()
    if jobs.busy(conn, item_id):
        return BUSY
    page = conn.execute("SELECT position FROM pages WHERE id=? AND item_id=?", (page_id, item_id)).fetchone()
    if page is None:
        abort(404)
    skip = request.form.get("skip") == "1"
    conn.execute("UPDATE pages SET skip=? WHERE id=?", (int(skip), page_id))
    conn.commit()
    flash(f"Page {page['position']} will be {'skipped' if skip else 'transcribed'} from the next run on;"
          " re-transcribe to apply it to the text.")
    return redirect(url_for("carrel.item_page", item_id=item_id, page=page["position"]), 303)


@bp.post("/items/<int:item_id>/delete")
def delete_item(item_id):
    """Remove the item from Carrel. Files on disk and any vault note are left alone."""
    item = get_item(item_id)
    conn = get_conn()
    if jobs.busy(conn, item_id):
        return BUSY
    checksums = [r[0] for r in conn.execute(
        "SELECT checksum FROM pages WHERE item_id=? AND checksum != ''", (item_id,))]
    db.backup(conn, get_cfg().backup_dir)
    conn.execute("INSERT INTO deleted_items (title, import_key, checksums) VALUES (?, ?, ?)",
                 (item["title"], item["import_key"], json.dumps(checksums)))
    conn.execute("DELETE FROM search WHERE rowid=?", (item_id,))
    conn.execute("DELETE FROM items WHERE id=?", (item_id,))
    conn.commit()
    flash(f"Deleted “{library.display_title(item)}”." + (
        f" Its vault note {item['vault_filename']} was left in place." if item["vault_filename"] else ""))
    return redirect(url_for("carrel.library_page"), 303)


@bp.post("/items/<int:item_id>/confirm")
def confirm_gemini(item_id):
    get_item(item_id)
    get_conn().execute("UPDATE items SET gemini_fields='[]' WHERE id=?", (item_id,))
    get_conn().commit()
    return back_to_item(item_id)


@bp.post("/items/<int:item_id>/entities")
def add_entity(item_id):
    get_item(item_id)
    kind, name = request.form.get("kind", ""), request.form.get("name", "").strip()
    if kind not in entities.KINDS or not name:
        if request.headers.get("HX-Request"):
            return tags_response(item_id)  # nothing to add; show the sections unchanged
        abort(400)
    entities.link(get_conn(), item_id, kind, name, "user", accepted=True)
    return tags_response(item_id)


@bp.post("/items/<int:item_id>/entities/<int:entity_id>/<action>")
def entity_action(item_id, entity_id, action):
    get_item(item_id)
    if action == "accept":
        entities.accept(get_conn(), item_id, entity_id)
    elif action == "reject":
        entities.reject(get_conn(), item_id, entity_id)
    else:
        abort(400)
    return tags_response(item_id)


@bp.post("/items/<int:item_id>/entities/all/<kind>/<action>")
def entity_action_all(item_id, kind, action):
    """Accept or reject every suggestion (pending link) of one kind on the item."""
    get_item(item_id)
    if kind not in entities.KINDS or action not in ("accept", "reject"):
        abort(400)
    act = entities.accept if action == "accept" else entities.reject
    for e in entities.for_item(get_conn(), item_id):
        if e["kind"] == kind and not e["accepted"]:
            act(get_conn(), item_id, e["id"])
    return tags_response(item_id)


@bp.post("/items/<int:item_id>/transcription")
def save_transcription(item_id):
    get_item(item_id)
    if jobs.busy(get_conn(), item_id):
        return BUSY
    versions.edit_transcription(get_conn(), item_id, request.form.get("text", ""))
    return back_to_item(item_id)


@bp.post("/items/<int:item_id>/review")
def review(item_id):
    get_item(item_id)
    if jobs.busy(get_conn(), item_id):
        return BUSY
    if versions.current_transcription(get_conn(), item_id) is None:
        abort(400)
    versions.mark_reviewed(get_conn(), item_id)
    return back_to_item(item_id)


@bp.post("/items/<int:item_id>/unreview")
def unreview(item_id):
    get_item(item_id)
    if jobs.busy(get_conn(), item_id):
        return BUSY
    current = versions.current_transcription(get_conn(), item_id)
    if current is None or not current["reviewed"]:
        abort(400)
    versions.mark_unreviewed(get_conn(), item_id)
    return back_to_item(item_id)


@bp.post("/items/<int:item_id>/retranscribe")
def retranscribe(item_id):
    get_item(item_id)
    current = versions.current_transcription(get_conn(), item_id)
    if current and (current["reviewed"] or notes.ids_in(current["text"])) \
            and request.form.get("confirm") != "1":
        return "This transcription is reviewed or has paragraph links; confirm to replace it.", 409
    flash(queued_message([item_id], only_declined=request.form.get("scope") == "declined"))
    return back_to_item(item_id)


@bp.post("/items/<int:item_id>/notes")
def save_notes(item_id):
    get_item(item_id)
    versions.save_notes(get_conn(), item_id, request.form.get("text", ""))
    return back_to_item(item_id)


@bp.post("/items/<int:item_id>/restore/<kind>/<int:version_id>")
def restore(item_id, kind, version_id):
    get_item(item_id)
    table = {"transcription": "transcriptions", "notes": "notes"}.get(kind)
    if table is None or get_conn().execute(
            f"SELECT 1 FROM {table} WHERE id=? AND item_id=?", (version_id, item_id)).fetchone() is None:
        abort(404)
    if kind == "transcription":
        if jobs.busy(get_conn(), item_id):
            return BUSY
        versions.restore_transcription(get_conn(), version_id)
    else:
        versions.restore_notes(get_conn(), version_id)
    return back_to_item(item_id)


@bp.post("/items/<int:item_id>/send")
def send_item(item_id):
    get_item(item_id)
    cfg = get_cfg()
    try:
        path = vault.send(get_conn(), item_id, cfg.vault_dir, port=cfg.port, project=cfg.project)
        flash(f"Written to the vault as {path.name}.")
    except vault.Conflict:
        get_conn().execute("UPDATE items SET vault_conflict=1 WHERE id=?", (item_id,))
        get_conn().commit()
        flash("The vault copy was edited in Obsidian; resolve it on the Upkeep page.")
    return redirect(url_for("carrel.item_page", item_id=item_id), 303)


_WATCH_LOCK = threading.Lock()


def db_version() -> int:
    """A number that moves whenever any connection commits a change. It is SQLite's data_version, which
    only means something to one connection comparing it with itself, so one is kept open just to ask."""
    with _WATCH_LOCK:
        watch = current_app.config.get("WATCH")
        if watch is None:
            watch = current_app.config["WATCH"] = sqlite3.connect(get_cfg().db_path, check_same_thread=False)
        return watch.execute("PRAGMA data_version").fetchall()[0][0]


def activity_numbers(conn) -> dict:
    """The Transcription page's slow numbers: spend by model, where every item stands, why the failed ones failed."""
    # A version's cost and tokens are split evenly across its pages, so a fallback-model page
    # gets an approximate share; metadata extraction rides along with the transcription model.
    # Skipped pages were never sent, so they get no share and no card.
    sent = "(SELECT count(*) FROM json_each(t.page_models) WHERE value != 'skipped')"
    by_model = conn.execute(
        "SELECT p.value AS model, count(*) AS pages,"
        f" sum(t.cost / {sent}) AS cost,"
        f" sum(1.0 * (t.input_tokens + t.output_tokens) / {sent}) AS tokens,"
        " sum(t.cost IS NULL) AS unpriced"
        " FROM transcriptions t, json_each(t.page_models) p WHERE t.origin='gemini' AND p.value != 'skipped'"
        # Reviewing or adding a block id copies a run's tokens and cost onto a new version: count the run once.
        " AND t.id IN (SELECT min(id) FROM transcriptions WHERE origin='gemini'"
        "  GROUP BY item_id, input_tokens, output_tokens, cost)"
        " GROUP BY p.value ORDER BY pages DESC").fetchall()
    # "declined" is an outcome, not a model: its share of a run's cost shows as not attributed to a model.
    by_model = [m for m in by_model if m["model"] != gemini.DECLINED]
    states = library.status_counts(conn)
    # Every item whose status is "failed" (the failed list above stops at 100), sorted by why.
    failures = conn.execute(
        "SELECT i.id, (SELECT j.error FROM jobs j WHERE j.item_id = i.id ORDER BY j.id DESC LIMIT 1) AS error"
        f" FROM items i WHERE {library.STATUS_WHERE['failed']} AND NOT {library.ARCHIVED}").fetchall()
    return dict(by_model=by_model, states=states, failed_ids=[f["id"] for f in failures],
                failure_kinds=Counter(library.failure_kind(f["error"] or "") for f in failures))


@bp.get("/activity")
def activity():
    conn = get_conn()
    select = "SELECT j.*, i.title, i.publisher, i.date, i.page FROM jobs j JOIN items i ON i.id = j.item_id"
    active = conn.execute(f"{select} WHERE j.status IN ('queued', 'running') ORDER BY j.id").fetchall()
    failed = conn.execute(
        f"{select} WHERE j.status='failed' AND NOT EXISTS"
        " (SELECT 1 FROM jobs k WHERE k.item_id = j.item_id AND k.id > j.id)"
        " ORDER BY j.id DESC LIMIT 100").fetchall()
    done = conn.execute(f"{select} WHERE j.status='done' ORDER BY j.id DESC LIMIT 20").fetchall()
    session_cost = conn.execute(
        "SELECT coalesce(sum(cost), 0) FROM jobs WHERE finished_at >= ?",
        (current_app.config["STARTED"],)).fetchone()[0]
    total_cost = conn.execute("SELECT coalesce(sum(cost), 0) FROM jobs").fetchone()[0]
    # The slow numbers take half a second and the page asks again every 5 s: they are worked out again
    # only after something has been saved, by anyone.
    version, kept = db_version(), current_app.config.get("ACTIVITY_NUMBERS")
    if not kept or kept[0] != version:
        kept = current_app.config["ACTIVITY_NUMBERS"] = (version, activity_numbers(conn))
    numbers = kept[1]
    embeddings = conn.execute(
        "SELECT count(*) FILTER (WHERE NOT backfill) AS runs, sum(backfill) AS backfilled, max(at) FILTER (WHERE NOT backfill) AS last,"
        " coalesce(sum(chars), 0) / 4 AS tokens, coalesce(sum(estimated_cost), 0) AS cost FROM embedding_runs").fetchone()
    return render_template("activity.html", active=active, failed=failed, done=done, embeddings=embeddings,
                           session_cost=session_cost, total_cost=total_cost, **numbers,
                           kind_labels=library.FAILURE_KINDS,
                           unattributed=total_cost - sum(m["cost"] or 0 for m in numbers["by_model"]),
                           lines=list(gemini.CONSOLE))


@bp.get("/activity/console")
def console():
    return render_template("_console.html", lines=list(gemini.CONSOLE))


@bp.get("/upkeep")
def upkeep():
    conn = get_conn()
    missing = conn.execute(f"SELECT count(*) FROM items i WHERE {library.MISSING}").fetchone()[0]
    conflict_items = conn.execute(
        "SELECT id, title, publisher, date, page, vault_filename FROM items WHERE vault_conflict=1 ORDER BY title").fetchall()
    return render_template("upkeep.html", missing=missing, conflict_items=conflict_items,
                           field_values=library.field_values(conn), lists=library.lists(conn))


@bp.get("/inbox")
def inbox_page():
    """Browse the photo folders one level at a time (or paste a folder's path); a folder shows its
    subfolders and a table of the scans in it that Carrel doesn't have yet."""
    conn, roots = get_conn(), get_cfg().photo_roots
    if "path" in request.args:
        rel = inbox.relative(request.args["path"], roots)
        if rel is None:
            flash(f"{request.args['path']} isn't a folder under the photo folders.")
            return redirect(url_for("carrel.inbox_page"), 303)
        return redirect(url_for("carrel.inbox_page", folder=rel) if rel else url_for("carrel.inbox_page"), 303)
    rel = request.args.get("folder", "").strip("/")
    files = inbox.listing(conn, roots, rel) if rel else []
    return render_template(
        "inbox.html", folder=rel, crumbs=rel.split("/") if rel else [], subfolders=inbox.subfolders(roots, rel),
        files=files, recent=[] if rel else inbox.recent(conn, roots), backlog=None if rel else inbox.backlog(conn, roots),
        editable=EDITABLE, config_file=None if roots else get_cfg().data_dir / "config.toml",
        field_values=library.field_values(conn) if files else {}, past_names=library.past_names(conn) if files else [])


@bp.post("/inbox/skip")
def inbox_skip():
    """Leave a folder (and the folders in it) out of the Inbox's backlog, or bring it back (undo)."""
    folder, conn = request.form.get("folder", "").strip("/"), get_conn()
    if request.form.get("undo"):
        conn.execute("DELETE FROM inbox_skips WHERE folder=?", (folder,))
    elif folder and inbox._folder(get_cfg().photo_roots, folder) is not None:
        conn.execute("INSERT OR IGNORE INTO inbox_skips (folder) VALUES (?)", (folder,))
    conn.commit()
    return redirect(url_for("carrel.inbox_page") + "#backlog", 303)


@bp.post("/inbox/choose")
def inbox_choose():
    """Open Finder's folder picker on this Mac, then the chosen folder (a POST, so no other site can pop it up)."""
    roots = get_cfg().photo_roots
    try:
        picked = inbox.choose_folder(Path(roots[0]).resolve()) if roots else None
    except RuntimeError as e:
        flash(f"Couldn't open Finder's folder picker ({e}); paste the folder's path instead.")
        return redirect(url_for("carrel.inbox_page"), 303)
    rel = inbox.relative(picked, roots) if picked else ""
    if rel is None:
        flash(f"{picked} isn't a folder under the photo folders.")
    return redirect(url_for("carrel.inbox_page", folder=rel) if rel else url_for("carrel.inbox_page"), 303)


@bp.get("/inbox/thumb")
def inbox_thumb():
    """A file not yet in Carrel, as a JPEG (its first page), for the Inbox table and preview."""
    path = inbox.within(request.args.get("path", ""), get_cfg().photo_roots)
    if path is None:
        abort(404)
    size = min(request.args.get("size", 240, type=int), 1600)
    state = files.status(path)
    if state == "icloud":
        files.request_download(path)
        return missing_image(pages.ICloudPending(str(path)))
    if state == "missing":
        abort(404)
    key = hashlib.sha1(f"{path}:{path.stat().st_mtime_ns}".encode()).hexdigest()
    cached = get_cfg().data_dir / "thumbs" / f"inbox-{key}-{size}.jpg"
    if not cached.exists():
        row = {"path": str(path), "mimetype": "application/pdf" if path.suffix.lower() == ".pdf" else "", "pdf_page": 0, "width": None,
               "crop_w": None, "angle": 0}
        try:
            im = pages.render(row, draft=size)
        except Exception as e:  # unreadable, corrupt or HEIC: a placeholder, never a broken image
            return missing_image(e, str(path))
        im.thumbnail((size, size))
        cached.parent.mkdir(parents=True, exist_ok=True)
        im.save(cached, "JPEG", quality=80)
    return send_file(cached, mimetype="image/jpeg")


@bp.post("/inbox/import")
def inbox_import():
    conn, body = get_conn(), request.get_json(silent=True) or {}
    rows = body.get("rows")
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        return {"error": "Choose some files first"}, 400
    # Imports only add, so one backup an hour covers an evening of them without pruning away
    # the day's earlier backups (db.KEEP_TODAY).
    def backup():
        db.backup_if_due(conn, get_cfg().backup_dir, max_age=timedelta(hours=1))

    try:
        ids = inbox.add(conn, get_cfg().photo_roots, rows, one_item=bool(body.get("one_item")), fields=EDITABLE,
                        before_write=backup)
    except inbox.Refused as e:
        conn.rollback()
        return {"error": str(e)}, 400
    ocr.read_later(get_cfg().db_path, get_cfg().data_dir / "bin", ids)  # free text for search (#40)
    return {"items": [{"id": i, "url": url_for("carrel.item_page", item_id=i)} for i in ids]}


@bp.post("/upkeep/rename")
def rename_value():
    """Rename one archive, collection, publisher or type on every item that has it (backs up first)."""
    field, _, old = request.form.get("old", "").partition(":")
    new = request.form.get("new", "").strip()
    if field not in library.VALUE_FIELDS or not old or not new or new == old:
        flash("Choose a value and type its new name.")
        return redirect(url_for("carrel.upkeep"), 303)
    conn = get_conn()
    db.backup(conn, get_cfg().backup_dir)
    busy = {r[0] for r in conn.execute(f"SELECT id FROM items WHERE {field}=?", (old,)) if jobs.busy(conn, r[0])}
    ids = library.rename_value(conn, field, old, new, skip=busy)
    for item_id in ids:
        db.reindex(conn, item_id)  # collection is searchable
    conn.commit()
    mirror(ids)
    flash(f"Renamed {field} “{old}” to “{new}” on {len(ids)} item{'s' * (len(ids) != 1)}."
          + (f" {len(busy)} with a transcription job running were left; rename again when it finishes." if busy else ""))
    return redirect(url_for("carrel.upkeep"), 303)


@bp.post("/upkeep/rename-list")
def rename_list():
    """Rename a list, or merge it into another (backs up first)."""
    old, new = request.form.get("old", ""), request.form.get("new", "").strip()
    if not old or not new or new == old:
        flash("Choose a list and type its new name.")
        return redirect(url_for("carrel.upkeep"), 303)
    conn = get_conn()
    db.backup(conn, get_cfg().backup_dir)
    n = library.rename_list(conn, old, new)
    flash(f"Renamed list “{old}” to “{new}” ({n} item{'s' * (n != 1)}).")
    return redirect(url_for("carrel.upkeep"), 303)


@bp.post("/relink")
def relink():
    db.backup(get_conn(), get_cfg().backup_dir)
    relinked, still = importer.relink_all(get_conn(), get_cfg().photo_roots)
    flash(f"Re-linked {relinked} files; {still} still missing.")
    return redirect(url_for("carrel.upkeep"), 303)


@bp.post("/activity/resume")
def resume():
    worker = current_app.config["WORKER"]
    if worker:
        worker.resume()
    gemini.say("queue resumed")
    flash("Queue resumed.")
    return redirect(url_for("carrel.activity"), 303)


@bp.post("/activity/pause")
def pause():
    worker = current_app.config["WORKER"]
    if worker:
        worker.pause("paused from the Transcription page; the item in progress finishes, nothing new starts.")
    gemini.say("queue paused; the item in progress finishes", "WRN")
    flash("Queue paused.")
    return redirect(url_for("carrel.activity"), 303)


@bp.post("/activity/clear")
def clear_queue():
    """Remove jobs that haven't started; a running one finishes. Also lifts a pause."""
    conn = get_conn()
    removed = conn.execute("DELETE FROM jobs WHERE status='queued'").rowcount
    conn.commit()
    gemini.say(f"cleared {removed} queued job{'s' * (removed != 1)}")
    worker = current_app.config["WORKER"]
    was_paused = worker and worker.paused_reason
    if was_paused:  # nothing is left for the pause to hold back, so new jobs (on any model) can start
        worker.resume()
    flash(f"Removed {removed} queued job{'s' * (removed != 1)}." + (" The queue is no longer paused." if was_paused else ""))
    return redirect(url_for("carrel.activity"), 303)


@bp.post("/jobs/<int:job_id>/retry")
def retry_job(job_id):
    jobs.retry(get_conn(), job_id, model=chosen_model())
    flash("Queued again.")
    return redirect(url_for("carrel.activity"), 303)


@bp.post("/upkeep/conflicts")
def resolve_conflicts():
    """Settle the vault conflicts picked on Upkeep (choice-<id> = keep-vault or overwrite) in one go,
    after a backup. Items with a job queued or running are skipped and stay listed."""
    conn, cfg = get_conn(), get_cfg()
    kw = dict(port=cfg.port, project=cfg.project)
    picks = {int(k.removeprefix("choice-")): v for k, v in request.form.items()
             if k.startswith("choice-") and k.removeprefix("choice-").isdigit() and v in ("keep-vault", "overwrite")}
    picks = {i: v for i, v in picks.items()
             if conn.execute("SELECT 1 FROM items WHERE id=? AND vault_conflict=1", (i,)).fetchone()}
    if not picks:
        flash("Nothing chosen: pick the vault's or Carrel's transcription for a note, then Save.")
        return redirect(url_for("carrel.upkeep"), 303)
    db.backup(conn, cfg.backup_dir)
    done, busy, failed = 0, 0, []
    for item_id, choice in picks.items():
        if jobs.busy(conn, item_id):
            busy += 1
            continue
        try:
            if choice == "keep-vault":
                vault.keep_vault_version(conn, item_id, cfg.vault_dir, **kw)
            else:
                vault.sync(conn, item_id, cfg.vault_dir, force=True, **kw)
            done += 1
        except (ValueError, OSError) as e:
            failed.append(f"#{item_id}: {e}")
    flash(f"Resolved {done} conflict{'s' if done != 1 else ''}."
          + (f" {busy} skipped while a transcription job runs for them; try again when it finishes." if busy else "")
          + (f" Couldn't resolve {'; '.join(failed)}." if failed else ""))
    return redirect(url_for("carrel.upkeep"), 303)


@bp.post("/import")
def import_upload():
    upload = request.files.get("export")
    if upload is None or not upload.filename:
        abort(400)
    cfg = get_cfg()
    saved = cfg.data_dir / "imports" / datetime.now().strftime("tropy-%Y-%m-%d-%H%M%S.json")
    saved.parent.mkdir(parents=True, exist_ok=True)
    upload.save(saved)
    db.backup(get_conn(), cfg.backup_dir)
    try:
        report = importer.import_export(get_conn(), saved, cfg.photo_roots)
    except (ValueError, KeyError, OSError):
        saved.unlink(missing_ok=True)
        flash("That file isn't a Tropy JSON-LD export (File › Export › JSON-LD in Tropy).")
        return redirect(url_for("carrel.upkeep"), 303)
    flash(f"Imported {report.added} new items; {report.present} already present;"
          f" {len(report.skipped)} skipped; {report.relinked} photos re-linked;"
          f" {len(report.missing)} items with missing files.")
    for title, path in report.missing[:20]:
        flash(f"Missing file for {title}: {path or '(no path)'}")
    for title, reason in report.skipped[:20]:
        flash(f"Skipped {title}: {reason}")
    return redirect(url_for("carrel.upkeep"), 303)


def analysis_args():
    lo, hi = analysis.year_bounds(get_conn())
    start = request.args.get("from", type=int) or lo
    end = request.args.get("to", type=int) or hi
    terms = [t.strip() for t in re.split(r"[\n,]", request.args.get("terms", "")) if t.strip()][:6]
    return dict(start=start, end=end, lo=lo, hi=hi, min_letters=max(request.args.get("min", 1, type=int), 1),
                terms=terms)


@bp.get("/analysis")
def analysis_page():
    return render_template("analysis.html")


@bp.get("/analysis/network")
def network_page():
    a = analysis_args()
    return render_template("analysis_network.html", **a,
                           net=analysis.network(get_conn(), a["start"], a["end"], a["min_letters"]),
                           query={k: v for k, v in request.args.items() if v})


@bp.get("/analysis/terms/context")
def term_context_fragment():
    term, year = request.args.get("term", ""), request.args.get("year", type=int)
    return render_template("_term_context.html", term=term, year=year,
                           docs=analysis.term_context(get_conn(), term, year, per_doc=None) if year else [])


@bp.get("/analysis/places")
def places_page():
    a = analysis_args()
    return render_template("analysis_places.html", **a,
                           data=analysis.place_map(get_conn(), a["start"], a["end"]))


@bp.get("/analysis/terms")
def terms_page():
    a = analysis_args()
    result = analysis.terms_over_time(get_conn(), a["terms"], a["start"], a["end"]) if a["terms"] else None
    return render_template("analysis_terms.html", **a, terms_result=result,
                           query={k: v for k, v in request.args.items() if v})


@bp.get("/analysis/network.<fmt>")
def network_export(fmt):
    a = analysis_args()
    net = analysis.network(get_conn(), a["start"], a["end"], a["min_letters"])
    name = f"carrel-correspondence-{a['start']}-{a['end']}"
    if fmt == "csv":
        body, mime = analysis.network_csv(net), "text/csv"
    elif fmt == "gexf":
        body, mime = analysis.network_gexf(net), "application/gexf+xml"
    elif fmt == "json":  # nodes + links, as d3 and most JS graph libraries read them
        body, mime = json.dumps({"range": [a["start"], a["end"]], **net}, indent=1), "application/json"
    else:
        abort(404)
    return Response(body, content_type=f"{mime}; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}.{fmt}"'})


def comention_args(orgs=False):
    """Year range (None when it's the whole catalog, so undated documents count), focus, minimum."""
    a = analysis_args()
    focus = request.args.get("person", "").strip()
    a["min_shared"] = max(request.args.get("min", 2 if focus else 5, type=int), 1)
    a["focus"] = focus
    full = (a["start"], a["end"]) == (a["lo"], a["hi"])
    a["net"] = analysis.comentions(get_conn(), None if full else a["start"], None if full else a["end"],
                                   a["min_shared"], focus, orgs=orgs)
    a["orgs"] = orgs
    return a


@bp.get("/analysis/people")
@bp.get("/analysis/organizations", endpoint="org_comentions_page", defaults={"orgs": True})
def comentions_page(orgs=False):
    a = comention_args(orgs)
    kinds = ("person", "organization") if orgs else ("person",)
    people = [r[0] for r in get_conn().execute(  # for the name box: anyone in three or more documents
        "SELECT e.name FROM entities e JOIN item_entities ie ON ie.entity_id = e.id"
        f" WHERE e.kind IN ({', '.join('?' for _ in kinds)})"
        " GROUP BY e.id HAVING count(*) >= 3 ORDER BY e.name", kinds)]
    return render_template("analysis_people.html", **a, people=people,
                           query={k: v for k, v in request.args.items() if v})


@bp.get("/analysis/people.<fmt>")
@bp.get("/analysis/organizations.<fmt>", endpoint="org_comentions_export", defaults={"orgs": True})
def comentions_export(fmt, orgs=False):
    a = comention_args(orgs)
    name = ("carrel-people-orgs" if orgs else "carrel-people") + (
        f"-{re.sub(r'[^A-Za-z0-9]+', '-', a['focus']).strip('-')}" if a["focus"] else "")
    if fmt == "csv":
        body, mime = analysis.comentions_csv(a["net"]), "text/csv"
    elif fmt == "gexf":
        body, mime = analysis.comentions_gexf(a["net"]), "application/gexf+xml"
    elif fmt == "json":
        body, mime = json.dumps({"range": [a["start"], a["end"]], **a["net"]}, indent=1), "application/json"
    else:
        abort(404)
    return Response(body, content_type=f"{mime}; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}.{fmt}"'})


@bp.get("/analysis/topics")
def topics_page():
    from carrel import topics
    run = topics.latest(get_conn())
    if run is None:
        return render_template("analysis_topics.html", run=None)
    ids = {d["id"] for level in run["levels"] for t in level for d in t["top_items"]}
    titles = {r["id"]: library.display_title(r) for r in get_conn().execute(
        f"SELECT id, title, publisher, date, page FROM items WHERE id IN ({','.join('?' * len(ids)) or 'NULL'})", list(ids))}
    view = "topic" if request.args.get("view") == "topic" else "overview"  # the overview was "?view=time"
    one = None
    if view == "topic":
        one = topics.one(get_conn(), run, request.args.get("id") or run["levels"][1][0]["id"])
        if one is None:
            abort(404)
    by_id = {t["id"]: t for level in run["levels"] for t in level}
    level = request.args.get("level", 1, type=int) if request.args.get("level", type=int) in range(len(run["levels"])) else 1
    return render_template("analysis_topics.html", run=run, titles=titles, view=view, level=level,
                           time=topics.over_time(run, level) if view == "overview" else None, thin=topics.THIN, flat=topics.FLAT,
                           one=one, by_id=by_id, names=topics.names(get_conn(), run["id"]))


@bp.post("/analysis/topics/<int:run_id>/<topic_id>/name")
def topic_name(run_id, topic_id):
    """Jason's name for a topic in one run; an empty name clears it."""
    conn = get_conn()
    name = request.form.get("name", "").strip()
    if name:
        conn.execute("INSERT INTO topic_names (run_id, topic_id, name) VALUES (?, ?, ?)"
                     " ON CONFLICT (run_id, topic_id) DO UPDATE SET name=excluded.name", (run_id, topic_id, name))
    else:
        conn.execute("DELETE FROM topic_names WHERE run_id=? AND topic_id=?", (run_id, topic_id))
    conn.commit()
    return redirect(url_for("carrel.topics_page", view="topic", id=topic_id), 303)


@bp.get("/analysis/topics.json")
def topics_export():
    from carrel import topics
    run = topics.latest(get_conn())
    if run is None:
        abort(404)
    return Response(json.dumps(run, indent=1), content_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="carrel-topics-run-{run["id"]}.json"'})


@bp.get("/analysis/terms.csv")
def terms_export():
    a = analysis_args()
    return Response(analysis.terms_csv(analysis.terms_over_time(get_conn(), a["terms"], a["start"], a["end"])), content_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="carrel-terms-over-time.csv"'})


@bp.get("/entities")
def entities_page():
    kind = request.args.get("kind")
    kind = kind if kind in entities.KINDS else None
    q = request.args.get("q", "").strip()
    sort = "name" if request.args.get("sort") == "name" else "items"  # the names in use come first
    page = max(request.args.get("page", 1, type=int), 1)
    rows, total = entities.page_with_counts(get_conn(), kind, q, page, ENTITIES_PAGE_SIZE, sort)
    return render_template(
        "entities.html", rows=rows, total=total, page=page, page_size=ENTITIES_PAGE_SIZE,
        kinds=entities.KINDS, kind=kind, q=q, sort=sort,
        query={k: v for k, v in (("kind", kind), ("q", q), ("sort", sort if sort != "items" else "")) if v},
        # Merge suggestions offer every name of each kind on this page, not just the rows shown.
        names={k: entities.names_of_kind(get_conn(), k) for k in sorted({r["kind"] for r in rows})})


DUPLICATE_KINDS = ("person", "organization", "place")


@bp.get("/entities/names")
def entity_names():
    """Every entity name by kind: tags.js asks once per page, when a tag box is first used."""
    return entities.names_by_kind(get_conn())


@bp.get("/entities/duplicates")
def duplicates_page():
    kind = request.args.get("kind")
    kind = kind if kind in DUPLICATE_KINDS else "person"
    return render_template("duplicates.html", kinds=DUPLICATE_KINDS, variant_kind=kind,
                           variant_groups=variants.groups(get_conn(), kind))


ENTITIES_PAGE_SIZE = 100


@bp.post("/entities/variants")
def merge_variants():
    """Merge a reviewed group of name variants into the chosen name."""
    kind = request.form.get("kind")
    if kind not in entities.KINDS:
        abort(400)
    keep = request.form.get("keep", "").strip()
    others = [n for n in request.form.getlist("names") if n != keep]
    if not keep or not others:
        flash("Tick at least two names, and choose the one to keep.")
        return redirect(url_for("carrel.duplicates_page", kind=kind), 303)
    db.backup(get_conn(), get_cfg().backup_dir)
    mirror(variants.merge_names(get_conn(), kind, keep, others))
    flash(f"Merged {len(others)} name{'s' * (len(others) != 1)} into {keep}.")
    return redirect(url_for("carrel.duplicates_page", kind=kind), 303)


@bp.post("/entities/variants/delete")
def delete_variants():
    """Delete the ticked names of a duplicate group outright (e.g. names an LLM made up)."""
    kind = request.form.get("kind")
    if kind not in entities.KINDS:
        abort(400)
    conn = get_conn()
    found = [r for name in request.form.getlist("names")
             if (r := conn.execute("SELECT id, name FROM entities WHERE kind=? AND name=?", (kind, name)).fetchone())]
    left = len(request.form.getlist("names")) - len(found)
    if not found and not left:
        flash("Tick the names to delete.")
        return redirect(url_for("carrel.duplicates_page", kind=kind), 303)
    if found:
        db.backup(conn, get_cfg().backup_dir)
    affected = set()
    for r in found:
        affected.update(entities.delete(conn, r["id"]))
    mirror(sorted(affected))
    message = f"Deleted {len(found)} name{'s' * (len(found) != 1)} from {len(affected)} document{'s' * (len(affected) != 1)}"
    if left:
        message += f"; {left} only appear{'s' * (left == 1)} as a letter's sender or recipient, so edit those on the item"
    flash(message + ".")
    return redirect(url_for("carrel.duplicates_page", kind=kind), 303)


def back_to_entities(kind=None):
    return redirect(url_for("carrel.entities_page", kind=kind), 303)


def get_entity(entity_id):
    entity = entities.get(get_conn(), entity_id)
    if entity is None:
        abort(404)
    return entity


@bp.post("/entities/<int:entity_id>/merge")
def merge_entity(entity_id):
    source = get_entity(entity_id)
    name = request.form.get("target", "").strip()
    target = entities.find(get_conn(), source["kind"], name)
    if target is None:
        flash(f"No {source['kind']} named {name!r}.")
        return back_to_entities(source["kind"])
    if source["id"] == target["id"]:
        flash("That's the same entity.")
        return back_to_entities(source["kind"])
    db.backup(get_conn(), get_cfg().backup_dir)
    try:
        if source["kind"] == "person":  # also rewrites letters' senders and recipients (AKS → Alan K. Simpson)
            names = [source["name"], *json.loads(source["aliases"])]
            mirror(variants.merge_names(get_conn(), "person", target["name"], names))
        else:
            mirror(entities.merge(get_conn(), entity_id, target["id"]))
        flash(f"Merged {source['name']} into {target['name']}.")
    except ValueError as e:
        flash(str(e))
    return back_to_entities(source["kind"])


@bp.post("/entities/<int:entity_id>/rename")
def rename_entity(entity_id):
    entity = get_entity(entity_id)
    if entity["kind"] == "theme":  # the rows of `highlights` filed under it are renamed with it
        db.backup(get_conn(), get_cfg().backup_dir)
    try:
        mirror(entities.rename(get_conn(), entity_id, request.form.get("name", "")))
    except ValueError as e:
        flash(str(e))
    return back_to_entities(entity["kind"])


@bp.post("/entities/<int:entity_id>/delete")
def delete_entity(entity_id):
    entity = get_entity(entity_id)
    db.backup(get_conn(), get_cfg().backup_dir)
    mirror(entities.delete(get_conn(), entity_id))
    flash(f"Deleted {entity['name']}.")
    return back_to_entities(entity["kind"])
