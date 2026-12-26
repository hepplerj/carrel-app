"""Persistent transcription queue, the worker thread that runs it, and merging results."""

import functools
import json
import os
import subprocess
import threading
import traceback
from pathlib import Path

import anthropic
import httpx
from google.genai import errors

from carrel import claude, db, entities, files, gemini, pages, versions

# The models a run can be started with: id -> (menu label, rough $ per page).
# ponytail: Claude per-page costs are estimates from list prices until real runs measure them
# (the Transcription page's cost cards show the measured figures).
TRANSCRIBERS = {
    gemini.DEFAULT_MODEL: ("Gemini Flash", 0.0044),
    "claude-haiku-5-5": ("Claude Haiku 5.5", 0.0005),
    "claude-sonnet-5-5": ("Claude Sonnet 5.5", 0.02),
    "claude-opus-5-5": ("Claude Opus 5.5", 0.04),
}

# Gemini metadata key -> items column. Gemini only ever fills columns that are empty.
FILLABLE = {"title": "title", "date": "date", "author": "creator", "recipient": "recipient",
            "publication": "publisher", "doc_type": "doc_type"}
SUGGESTED = {"people": "person", "organization": "organization", "locations": "place"}


def busy(conn, item_id) -> bool:
    return conn.execute(
        "SELECT 1 FROM jobs WHERE item_id=? AND status IN ('queued', 'running')", (item_id,)
    ).fetchone() is not None


def has_missing_files(conn, item_id) -> bool:
    """True when any page's file is absent or still an iCloud placeholder (checked live)."""
    return any(files.status(r[0]) != "ok"
               for r in conn.execute("SELECT path FROM pages WHERE item_id=? AND NOT skip", (item_id,)))


def no_transcribe(conn, item_id) -> bool:
    return bool(conn.execute("SELECT no_transcribe FROM items WHERE id=?", (item_id,)).fetchone()[0])


def enqueue(conn, item_ids, model: str = "", only_declined: bool = False) -> int:
    added = 0
    for item_id in item_ids:
        if not busy(conn, item_id) and not no_transcribe(conn, item_id) and not has_missing_files(conn, item_id):
            conn.execute("INSERT INTO jobs (item_id, model, only_declined) VALUES (?, ?, ?)",
                         (item_id, model, int(only_declined)))
            added += 1
    conn.commit()
    return added


def review(conn, item_ids) -> dict:
    """What a bulk run would do: items ready to queue, their pages, declined pages, and skips."""
    ready, skipped = [], {"already queued": 0, "set to not transcribe": 0, "missing files": 0}
    for item_id in dict.fromkeys(item_ids):
        if busy(conn, item_id):
            skipped["already queued"] += 1
        elif no_transcribe(conn, item_id):
            skipped["set to not transcribe"] += 1
        elif has_missing_files(conn, item_id):
            skipped["missing files"] += 1
        else:
            ready.append(item_id)
    marks = ",".join("?" * len(ready)) or "NULL"
    pages = conn.execute(f"SELECT count(*) FROM pages WHERE item_id IN ({marks}) AND NOT skip", ready).fetchone()[0]
    partial, declined = [], 0
    for item_id in ready:
        current = versions.current_transcription(conn, item_id)
        if current and gemini.DECLINED_PAGE in current["text"]:
            partial.append(item_id)
            declined += current["text"].count(gemini.DECLINED_PAGE)
    return {"ready": ready, "pages": pages, "partial": partial, "declined": declined,
            "skipped": {k: v for k, v in skipped.items() if v}}


def recover(conn) -> int:
    """Jobs left 'running' by a crash or quit go back in the queue."""
    count = conn.execute("UPDATE jobs SET status='queued' WHERE status='running'").rowcount
    conn.commit()
    return count


def retry(conn, job_id, model: str | None = None) -> None:
    """Queue a failed job again, with another model if one is given."""
    conn.execute(
        "UPDATE jobs SET status='queued', error='', finished_at=NULL, model=coalesce(?, model)"
        " WHERE id=? AND status='failed'",
        (model or None, job_id),
    )
    conn.commit()


@functools.cache
def pipeline_version() -> str:
    """The Carrel commit that does the transcribing (the prompts and pipeline live in carrel/gemini.py).
    A Docker image has no git checkout, so it carries the commit it was built from in CARREL_VERSION."""
    if version := os.environ.get("CARREL_VERSION"):
        return version
    source = Path(gemini.__file__).resolve().parent
    try:
        return subprocess.run(
            ["git", "-C", str(source), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def merge_result(conn, item_id, text, metadata: dict, **provenance) -> int:
    """Store a run: a new transcription version, empty fields filled, entities suggested."""
    item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    filled = set(json.loads(item["gemini_fields"]))
    for key, column in FILLABLE.items():
        new = (metadata.get(key) or "").strip()
        if new and not item[column]:
            conn.execute(f"UPDATE items SET {column}=? WHERE id=?", (new, item_id))
            filled.add(column)
    conn.execute(
        "UPDATE items SET gemini_fields=?, summary=CASE WHEN summary='' THEN ? ELSE summary END"
        " WHERE id=?",
        (json.dumps(sorted(filled)), (metadata.get("overview") or "").strip(), item_id),
    )
    for key, kind in SUGGESTED.items():
        for name in metadata.get(key) or []:
            if name.strip():
                entities.suggest(conn, item_id, kind, name)
    return versions.add_transcription(conn, item_id, text, origin="gemini", **provenance)


def sections(text: str) -> dict[int, str]:
    """Page number -> that page's text, from the <!-- page N --> markers."""
    parts = versions.PAGE_MARKER.split(text)  # [before, "1", body, "2", body, ...]
    return {int(n): body.strip() for n, body in zip(parts[1::2], parts[2::2])}


def join_sections(by_page: dict[int, str]) -> str:
    return "\n\n".join(f"<!-- page {n} -->\n\n{body}" for n, body in sorted(by_page.items())) + "\n"


def fill_declined(conn, job, processor, rows) -> int | None:
    """Transcribe only the pages still marked declined and splice them into a new version.

    Metadata is left as it is. ponytail: the version's cost covers only the filled pages but
    the Transcription page's cost cards spread a version's cost over all its pages, so they blur a little here.
    """
    base = versions.current_transcription(conn, job["item_id"])
    by_page = sections(base["text"]) if base else {}
    todo = [n for n, body in by_page.items() if body == gemini.DECLINED_PAGE and n <= len(rows)]
    if not todo:
        return _finish(conn, job, 0.0, "No declined pages to fill")
    tokens_in, tokens_out = processor.input_tokens, processor.output_tokens
    cost_before = processor.estimated_cost() or 0.0
    filled = sections(processor.transcribe([pages.to_part(rows[n - 1]) for n in todo]))
    models = json.loads(base["page_models"])
    models += [""] * (len(rows) - len(models))
    for i, n in enumerate(todo):
        by_page[n] = filled[i + 1]
        models[n - 1] = processor.last_page_models[i]
    cost = (processor.estimated_cost() or 0.0) - cost_before
    lead = versions.PAGE_MARKER.split(base["text"])[0].strip()  # anything written above page 1 stays
    version_id = versions.add_transcription(
        conn, job["item_id"], (lead + "\n\n" if lead else "") + join_sections(by_page), origin="gemini",
        page_models=models[:len(rows)],
        prompt_id=versions.save_prompt(conn, gemini.TRANSCRIBE_PROMPT),
        metadata_model=base["metadata_model"], metadata_prompt_id=base["metadata_prompt_id"],
        input_tokens=processor.input_tokens - tokens_in, output_tokens=processor.output_tokens - tokens_out,
        cost=cost, pipeline_version=pipeline_version(),
    )
    still = [n for n in todo if models[n - 1] == gemini.DECLINED]
    note = f"Filled page{'s' * (len(todo) > 1)} {', '.join(map(str, todo))} with {processor.model_name}"
    if still:
        note += f"; still declined: {', '.join(map(str, still))}"
    _finish(conn, job, cost, note)
    return version_id


def _finish(conn, job, cost: float, note: str = "") -> None:
    gemini.say(f"done, ${cost:.4f}" + (f" · {note}" if note else ""), "WRN" if note else "INF", job["item_id"])
    conn.execute(
        "UPDATE jobs SET status='done', error=?, cost=cost+?, finished_at=datetime('now') WHERE id=?",  # + any failed try
        (note, cost, job["id"]),
    )
    conn.commit()


def run_job(conn, job, processor) -> int:
    conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job["id"],))
    conn.commit()
    rows = conn.execute(
        "SELECT * FROM pages WHERE item_id=? ORDER BY position", (job["item_id"],)
    ).fetchall()
    title = conn.execute("SELECT title FROM items WHERE id=?", (job["item_id"],)).fetchone()
    n = sum(not r["skip"] for r in rows)
    gemini.say(f"{title[0] if title and title[0] else 'untitled'} · {processor.model_name}"
               + (", declined pages only" if job["only_declined"] else f", {n} page{'s' * (n != 1)}"),
               item_id=job["item_id"])
    if job["only_declined"]:
        return fill_declined(conn, job, processor, rows)
    send = [row for row in rows if not row["skip"]]
    if not send:
        raise ValueError("every page of this item is set to skip")
    tokens_in, tokens_out = processor.input_tokens, processor.output_tokens
    cost_before = processor.estimated_cost() or 0.0
    text = processor.transcribe([pages.to_part(row) for row in send])
    page_models = list(processor.last_page_models)
    if len(send) < len(rows):  # put skipped pages back in place so markers match photos
        done, by_page, page_models = iter(sections(text).values()), {}, []
        models = iter(processor.last_page_models)
        for n, row in enumerate(rows, 1):
            by_page[n] = gemini.SKIPPED_PAGE if row["skip"] else next(done)
            page_models.append(gemini.SKIPPED if row["skip"] else next(models))
        text = join_sections(by_page)
    try:
        metadata, metadata_note = processor.extract_metadata(text), ""
    except Exception as e:  # the pages are paid for: keep the text, leave the fields for a later run
        metadata, metadata_note = {}, f"metadata not extracted: {str(e)[:300]}"
    cost = (processor.estimated_cost() or 0.0) - cost_before
    version_id = merge_result(
        conn, job["item_id"], text, metadata,
        page_models=page_models,
        prompt_id=versions.save_prompt(conn, gemini.TRANSCRIBE_PROMPT),
        metadata_model=processor.model_name,
        metadata_prompt_id=versions.save_prompt(conn, gemini.METADATA_INSTRUCTIONS),  # the exact text sent
        input_tokens=processor.input_tokens - tokens_in,
        output_tokens=processor.output_tokens - tokens_out,
        cost=cost,
        pipeline_version=pipeline_version(),
    )
    declined = [n for n, m in enumerate(page_models, 1) if m == gemini.DECLINED]
    who = "Gemini" if processor.model_name.startswith("gemini") else processor.model_name
    note = f"{who} declined page{'s' if len(declined) > 1 else ''} {', '.join(map(str, declined))}" if declined else ""
    _finish(conn, job, cost, "; ".join(n for n in (note, metadata_note) if n))
    return version_id


class MissingApiKey(RuntimeError):
    pass


def processor_for(model: str):
    """A processor for the model a job asked for ('' = Gemini's default)."""
    model = model or gemini.DEFAULT_MODEL
    if model.startswith("claude-"):
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise MissingApiKey("ANTHROPIC_API_KEY is not set; add it to .env and restart Carrel")
        return claude.ClaudeDocumentProcessor(model)
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise MissingApiKey("GEMINI_API_KEY is not set; start Carrel with --env-file")
    return gemini.GeminiDocumentProcessor(key, model=model)


class Worker(threading.Thread):
    """Runs queued jobs one at a time in the background."""

    def __init__(self, db_path, processor_factory=processor_for, on_done=None, poll=2.0):
        super().__init__(daemon=True, name="carrel-worker")
        self.db_path = db_path
        self.processor_factory = processor_factory
        self.on_done = on_done
        self.poll = poll
        self.processors: dict = {}  # model -> processor, kept so token and cost totals run on
        self.paused_reason: str | None = None
        self.api_failures = 0
        self.stopping = threading.Event()

    def run(self) -> None:
        conn = db.connect(self.db_path)
        while not self.stopping.is_set():
            try:
                idle = not self.step(conn)
            except Exception:  # never let the queue die silently
                traceback.print_exc()
                idle = True
            if idle:
                self.stopping.wait(self.poll)

    def step(self, conn) -> bool:
        """Run the oldest queued job. False when paused or there was nothing to do."""
        if self.paused_reason:
            return False
        job = conn.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if job is None:
            return False
        processor, spent_before = None, 0.0
        try:
            model = job["model"] or gemini.DEFAULT_MODEL
            if model not in self.processors:
                self.processors[model] = self.processor_factory(model)
            processor = self.processors[model]
            spent_before = processor.estimated_cost() or 0.0
            run_job(conn, job, processor)
        except MissingApiKey as e:  # environment problem: leave the job queued and pause
            conn.rollback()
            self.paused_reason = str(e)
            gemini.say(f"paused: {e}", "WRN")
            return False
        except Exception as e:  # recorded on the job; the queue moves on
            conn.rollback()
            spent = (processor.estimated_cost() or 0.0) - spent_before if processor else 0.0  # pages sent before it failed
            conn.execute(
                "UPDATE jobs SET status='failed', error=?, cost=cost+?, finished_at=datetime('now') WHERE id=?",
                (str(e)[:1000], spent, job["id"]),
            )
            conn.commit()
            gemini.say(f"failed: {e}", "ERR", job["item_id"])
            if isinstance(e, (errors.APIError, httpx.TransportError, anthropic.APIError)):
                self.api_failures += 1
                if self.api_failures >= gemini.MAX_API_FAILURES_IN_A_ROW:
                    self.paused_reason = (
                        f"{self.api_failures} jobs in a row failed with API errors (or network failures), which usually"
                        f" means a model's balance or quota (Gemini or Anthropic) is used up, or there is no network. Last error: {e}"
                    )
                    gemini.say(f"paused after {self.api_failures} API failures in a row", "WRN")
            return True
        self.api_failures = 0
        if self.on_done:
            try:
                self.on_done(conn, job["item_id"])
            except Exception:
                traceback.print_exc()
        return True

    def pause(self, reason: str) -> None:
        """Stop taking new jobs; the one in progress finishes. Lasts until resume() or a restart."""
        self.paused_reason = reason

    def resume(self) -> None:
        self.paused_reason = None
        self.api_failures = 0
