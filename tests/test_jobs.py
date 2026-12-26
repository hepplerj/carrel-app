import json

import httpx
import pytest
from conftest import make_item, make_page
from google.genai import errors

from carrel import entities, jobs, pages, versions

FLASH, PRO = "gemini-3.8-flash", "gemini-3.1-pro-preview"
METADATA = {"title": "Gemini's title", "date": "1993-02-03", "author": "Jim Darlington",
            "recipient": "", "publication": "", "doc_type": "letter",
            "people": ["Mandy Arnie"], "organization": ["Inyan Kara Grazing Association"],
            "locations": [], "overview": "Darlington sends grazing fee figures."}


class StubProcessor:
    """Stands in for GeminiDocumentProcessor: same attributes, no network."""
    model_name = FLASH

    def __init__(self, page_models=(FLASH,), error=None):
        self.page_models, self.error = list(page_models), error
        self.input_tokens = self.output_tokens = 0
        self.cost = 0.0

    def transcribe(self, parts):
        if self.error:
            raise self.error
        self.last_page_models = list(self.page_models)
        self.input_tokens += 1000
        self.output_tokens += 300
        self.cost += 0.002
        return "<!-- page 1 -->\n\nDear Mandy:"

    def extract_metadata(self, text):
        self.input_tokens += 200
        self.output_tokens += 50
        self.cost += 0.001
        return dict(METADATA)

    def estimated_cost(self):
        return self.cost


@pytest.fixture(autouse=True)
def no_files(monkeypatch):
    monkeypatch.setattr(pages, "to_part", lambda row: row["path"])


def queued_item(conn, **fields):
    item_id = make_item(conn, **fields)
    make_page(conn, item_id, "/scans/IMG_8233.jpeg")
    conn.execute("INSERT INTO jobs (item_id) VALUES (?)", (item_id,))  # enqueue() would refuse the stub path
    conn.commit()
    return item_id


def job_row(conn, item_id):
    return conn.execute("SELECT * FROM jobs WHERE item_id=? ORDER BY id DESC", (item_id,)).fetchone()


def quota_error():
    return errors.ClientError(
        429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})


def test_enqueue_skips_items_already_waiting(conn):
    item_id = make_item(conn)
    assert jobs.enqueue(conn, [item_id, item_id]) == 1
    assert jobs.busy(conn, item_id)


def test_run_fills_only_empty_fields_and_suggests_entities(conn):
    item_id = queued_item(conn, title="Letter from Darlington to Wallop", date="")
    entities.link(conn, item_id, "person", "Mandy Arney", "tropy", accepted=True)
    conn.execute("UPDATE entities SET aliases='[\"Mandy Arnie\"]'")
    conn.commit()
    assert jobs.Worker(None, lambda model: StubProcessor()).step(conn) is True
    item = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    assert item["title"] == "Letter from Darlington to Wallop"  # existing values win
    assert (item["date"], item["creator"]) == ("1993-02-03", "Jim Darlington")
    assert json.loads(item["gemini_fields"]) == ["creator", "date"]
    assert item["summary"] == "Darlington sends grazing fee figures."
    linked = {(r["name"], r["accepted"]) for r in entities.for_item(conn, item_id)}
    assert linked == {("Mandy Arney", 1), ("Inyan Kara Grazing Association", 0)}
    assert job_row(conn, item_id)["status"] == "done"


def test_provenance_per_run(conn):
    stub = StubProcessor(page_models=(FLASH, PRO))
    first, second = queued_item(conn), queued_item(conn)
    worker = jobs.Worker(None, lambda model: stub)
    worker.step(conn)
    worker.step(conn)
    a = versions.current_transcription(conn, first)
    b = versions.current_transcription(conn, second)
    assert json.loads(b["page_models"]) == [FLASH, PRO]
    assert (b["input_tokens"], b["output_tokens"]) == (1200, 350)  # this run only
    assert b["cost"] == pytest.approx(0.003)
    assert (b["origin"], b["metadata_model"]) == ("gemini", FLASH)
    assert b["pipeline_version"]
    assert (a["prompt_id"], a["metadata_prompt_id"]) == (b["prompt_id"], b["metadata_prompt_id"])
    assert conn.execute("SELECT count(*) FROM prompts").fetchone()[0] == 2
    prompt = conn.execute("SELECT text FROM prompts WHERE id=?", (b["metadata_prompt_id"],)).fetchone()[0]
    assert "{doc_types}" not in prompt
    assert job_row(conn, second)["cost"] == pytest.approx(0.003)


def test_pipeline_version_is_the_commit_a_docker_image_carries(monkeypatch):
    monkeypatch.setenv("CARREL_VERSION", "abc1234")
    assert jobs.pipeline_version.__wrapped__() == "abc1234"


def test_failure_is_recorded_and_nothing_written(conn):
    item_id = queued_item(conn)
    worker = jobs.Worker(None, lambda model: StubProcessor(error=RuntimeError("page 1: RECITATION")))
    worker.step(conn)
    job = job_row(conn, item_id)
    assert job["status"] == "failed" and "RECITATION" in job["error"]
    assert versions.current_transcription(conn, item_id) is None
    assert worker.paused_reason is None  # not an account problem
    jobs.retry(conn, job["id"])
    assert job_row(conn, item_id)["status"] == "queued"


def test_three_api_failures_in_a_row_pause_the_queue(conn):
    for _ in range(4):
        queued_item(conn)
    worker = jobs.Worker(None, lambda model: StubProcessor(error=quota_error()))
    for _ in range(3):
        worker.step(conn)
    assert "API errors" in worker.paused_reason
    assert worker.step(conn) is False
    assert conn.execute("SELECT count(*) FROM jobs WHERE status='queued'").fetchone()[0] == 1
    worker.resume()
    assert worker.paused_reason is None


def test_recover_requeues_running_jobs(conn):
    item_id = make_item(conn)
    jobs.enqueue(conn, [item_id])
    conn.execute("UPDATE jobs SET status='running'")
    conn.commit()
    assert jobs.recover(conn) == 1
    assert job_row(conn, item_id)["status"] == "queued"


def test_on_done_is_called_and_its_errors_contained(conn):
    item_id = queued_item(conn)
    seen = []

    def on_done(c, done_id):
        seen.append(done_id)
        raise OSError("vault folder unavailable")

    assert jobs.Worker(None, lambda model: StubProcessor(), on_done=on_done).step(conn) is True
    assert seen == [item_id]
    assert job_row(conn, item_id)["status"] == "done"


def test_missing_api_key_pauses_and_leaves_the_job_queued(conn, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    item_id = queued_item(conn)
    worker = jobs.Worker(None)
    assert worker.step(conn) is False
    assert job_row(conn, item_id)["status"] == "queued"
    assert "GEMINI_API_KEY is not set" in worker.paused_reason


def test_three_network_failures_in_a_row_pause_the_queue(conn):
    for _ in range(4):
        queued_item(conn)
    worker = jobs.Worker(None, lambda model: StubProcessor(error=httpx.ConnectError("offline")))
    for _ in range(3):
        worker.step(conn)
    assert worker.paused_reason and worker.step(conn) is False
    assert conn.execute("SELECT count(*) FROM jobs WHERE status='queued'").fetchone()[0] == 1


def test_run_loop_survives_step_errors(tmp_path, monkeypatch):
    worker = jobs.Worker(tmp_path / "w.db", poll=0.01)
    calls = []

    def step(conn):
        calls.append(conn)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        worker.stopping.set()
        return False

    monkeypatch.setattr(worker, "step", step)
    worker.run()  # returns only if the loop survived the error and honored stopping
    assert len(calls) >= 2


def test_has_missing_files_and_enqueue_skips_such_items(conn, tmp_path):
    from conftest import make_image
    ok, bad, none = make_item(conn), make_item(conn), make_item(conn)
    make_page(conn, ok, make_image(tmp_path / "ok.png"))
    make_page(conn, bad, make_image(tmp_path / "ok2.png"))
    make_page(conn, bad, tmp_path / "gone.png")
    assert not jobs.has_missing_files(conn, ok) and not jobs.has_missing_files(conn, none)
    assert jobs.has_missing_files(conn, bad)
    assert jobs.enqueue(conn, [ok, bad]) == 1
    assert jobs.busy(conn, ok) and not jobs.busy(conn, bad)


def test_partial_run_is_done_with_a_note(conn):
    from carrel import gemini
    item_id = queued_item(conn)
    processor = StubProcessor(page_models=(FLASH, gemini.DECLINED, FLASH, gemini.DECLINED))
    jobs.run_job(conn, job_row(conn, item_id), processor)
    job = job_row(conn, item_id)
    assert job["status"] == "done" and job["error"] == "Gemini declined pages 2, 4"


def test_jobs_run_with_the_model_picked_for_them(conn):
    a, b = queued_item(conn), queued_item(conn)
    conn.execute("UPDATE jobs SET model='claude-sonnet-5-5' WHERE item_id=?", (b,))
    conn.commit()
    made = []
    worker = jobs.Worker(None, lambda model: made.append(model) or StubProcessor(page_models=(model,)))
    worker.step(conn)
    worker.step(conn)
    assert made == [FLASH, "claude-sonnet-5-5"]  # one processor per model, kept between jobs
    assert json.loads(versions.current_transcription(conn, b)["page_models"]) == ["claude-sonnet-5-5"]


def test_retry_with_another_model(conn):
    item_id = queued_item(conn)
    conn.execute("UPDATE jobs SET status='failed', error='x'")
    conn.commit()
    jobs.retry(conn, job_row(conn, item_id)["id"], model="claude-opus-5-5")
    job = job_row(conn, item_id)
    assert (job["status"], job["model"]) == ("queued", "claude-opus-5-5")
    jobs.retry(conn, job["id"])  # not failed: nothing happens


def test_missing_anthropic_key_names_it(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(jobs.MissingApiKey, match="ANTHROPIC_API_KEY"):
        jobs.processor_for("claude-haiku-5-5")


def test_fill_declined_pages_only(conn):
    from carrel import gemini
    item_id = queued_item(conn)
    make_page(conn, item_id, "/scans/IMG_8234.jpeg")
    make_page(conn, item_id, "/scans/IMG_8235.jpeg")
    versions.add_transcription(
        conn, item_id, f"<!-- page 1 -->\n\nOne\n\n<!-- page 2 -->\n\n{gemini.DECLINED_PAGE}\n\n<!-- page 3 -->\n\nThree\n",
        origin="gemini", page_models=[FLASH, gemini.DECLINED, FLASH], metadata_model=FLASH)
    conn.execute("UPDATE jobs SET model='claude-sonnet-5-5', only_declined=1 WHERE item_id=?", (item_id,))
    conn.commit()
    sent = []
    stub = StubProcessor(page_models=("claude-sonnet-5-5",))
    stub.model_name = "claude-sonnet-5-5"
    original = stub.transcribe
    stub.transcribe = lambda parts: sent.extend(parts) or original(parts)
    jobs.Worker(None, lambda model: stub).step(conn)
    v = versions.current_transcription(conn, item_id)
    assert sent == ["/scans/IMG_8234.jpeg"]  # only page 2 went to the model
    assert v["text"] == "<!-- page 1 -->\n\nOne\n\n<!-- page 2 -->\n\nDear Mandy:\n\n<!-- page 3 -->\n\nThree\n"
    assert json.loads(v["page_models"]) == [FLASH, "claude-sonnet-5-5", FLASH]
    assert v["metadata_model"] == FLASH  # metadata untouched
    assert job_row(conn, item_id)["error"] == "Filled page 2 with claude-sonnet-5-5"


def test_fill_declined_keeps_text_above_page_one(conn):
    from carrel import gemini
    item_id = queued_item(conn)
    versions.add_transcription(conn, item_id, f"[cover sheet, typed by hand]\n\n<!-- page 1 -->\n\n{gemini.DECLINED_PAGE}\n",
                               origin="user", page_models=[gemini.DECLINED])
    conn.execute("UPDATE jobs SET only_declined=1 WHERE item_id=?", (item_id,))
    conn.commit()
    jobs.Worker(None, lambda model: StubProcessor()).step(conn)
    assert versions.current_transcription(conn, item_id)["text"] == (
        "[cover sheet, typed by hand]\n\n<!-- page 1 -->\n\nDear Mandy:\n")


def test_try_prints_text_cost_and_scores_without_saving(conn, monkeypatch, capsys, tmp_path):
    from carrel import cer, cli
    item_id = queued_item(conn)
    monkeypatch.setattr(jobs, "processor_for", lambda model: StubProcessor())
    monkeypatch.setattr(cer, "REFS", tmp_path)
    (tmp_path / f"{item_id}-letter.md").write_text("Dear Mandy:")
    assert cli.try_model(conn, item_id, "") == 0
    out = capsys.readouterr().out
    assert "Dear Mandy:" in out and "$0.0020" in out and "0.00%" in out
    assert versions.current_transcription(conn, item_id) is None


def test_skipped_pages_stay_in_place_but_are_never_sent(conn):
    from carrel import gemini
    item_id = queued_item(conn)  # page 1: /scans/IMG_8233.jpeg
    make_page(conn, item_id, "/scans/IMG_8234.jpeg")
    conn.execute("UPDATE pages SET skip=1 WHERE item_id=? AND position=1", (item_id,))
    conn.commit()
    sent = []
    stub = StubProcessor()
    original = stub.transcribe
    stub.transcribe = lambda parts: sent.extend(parts) or original(parts)
    jobs.Worker(None, lambda model: stub).step(conn)
    v = versions.current_transcription(conn, item_id)
    assert sent == ["/scans/IMG_8234.jpeg"]
    assert v["text"] == f"<!-- page 1 -->\n\n{gemini.SKIPPED_PAGE}\n\n<!-- page 2 -->\n\nDear Mandy:\n"
    assert json.loads(v["page_models"]) == [gemini.SKIPPED, FLASH]
    conn.execute("UPDATE pages SET skip=1 WHERE item_id=?", (item_id,))
    conn.execute("INSERT INTO jobs (item_id) VALUES (?)", (item_id,))
    conn.commit()
    jobs.Worker(None, lambda model: stub).step(conn)
    assert "every page of this item is set to skip" in job_row(conn, item_id)["error"]


def test_console_logs_start_finish_and_failure(conn):
    from carrel import gemini
    gemini.CONSOLE.clear()
    ok = queued_item(conn, title="Letter from Darlington")
    bad = queued_item(conn)
    worker = jobs.Worker(None, lambda model: StubProcessor())
    worker.step(conn)
    worker.processors[FLASH].error = RuntimeError("page 1: RECITATION")
    worker.step(conn)
    lines = [(level, item_id, text) for _, level, item_id, text in gemini.CONSOLE]
    assert lines[0] == ("INF", ok, f"Letter from Darlington · {FLASH}, 1 page")
    assert lines[1] == ("INF", ok, "done, $0.0030")
    assert lines[-1] == ("ERR", bad, "failed: page 1: RECITATION")
