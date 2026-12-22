"""The read-only MCP tools (carrel/agent.py), on a small database."""
import sqlite3
from array import array

import pytest
from conftest import make_item

from carrel import agent, db, entities, versions


@pytest.fixture
def ro(conn, tmp_path):
    letter = make_item(conn, title="Letter from Barrett to Krug", date="1947-05-02", creator="Frank Barrett",
                       recipient="J. A. Krug", collection="Frank Barrett Papers")
    versions.add_transcription(conn, letter, "The so-called land grab is a myth. Pool-hall conservationists say otherwise.",
                               origin="gemini", page_models=["gemini-3.8-flash"])
    clip = make_item(conn, title="Howls of Land Grab", date="1947-06-01", doc_type="newspaper", publisher="Denver Post")
    versions.add_transcription(conn, clip, "Howls of land grab greet the stockmen's proposal.", origin="user", reviewed=True)
    versions.save_notes(conn, clip, "### Content\nThe phrase spreads.")
    entities.link(conn, letter, "person", "Frank Barrett", "user", True)
    entities.link(conn, clip, "person", "Frank Barrett", "gemini", False)
    entities.link(conn, clip, "place", "Wyoming", "user", True)
    vec = lambda *v: array("f", v).tobytes()
    conn.executemany("INSERT INTO passage_vectors (item_id, version_id, n, text, embedding) VALUES (?, 0, 0, ?, ?)",
                     [(letter, "land grab myth", vec(1, 0)), (clip, "howls of land grab", vec(0.6, 0.8))])
    conn.execute("INSERT INTO analysis_notes (title, path, text, hash, vector) VALUES ('Land grab rhetoric', 'x', 'How the phrase moves', 'h', ?)",
                 (vec(0, 1),))
    conn.commit()
    agent._passages = None
    yield agent.connect(tmp_path / "carrel.db"), letter, clip


@pytest.fixture
def hq(conn, tmp_path):
    hearing = make_item(conn, title="Garrison hearing", date="1957-03-01")
    versions.add_transcription(conn, hearing, "<!-- page 1 -->\n\nThe Garrison Diversion will water the  prairie.\n\n"
                               "<!-- page 2 -->\n\nSenator Young and Governor Guy spoke for the project.",
                               origin="gemini", page_models=["gemini-3.8-flash", "gemini-3.8-flash"])
    protest = make_item(conn, title="Garrison protest", date="1977-08-10", creator="William Guy")
    versions.add_transcription(conn, protest, "Farmers call Garrison a boondoggle. Senator Young disagreed.",
                               origin="user", reviewed=True)
    cut = make_item(conn, title="Garrison again", date="1977-09-01")
    versions.add_transcription(conn, cut, "Garrison Garrison Garrison funding cut.", origin="user", reviewed=True)
    blank = make_item(conn, title="Photograph", date="1960-01-01")
    entities.link(conn, hearing, "person", "Milton Young", "user", True)
    entities.link(conn, hearing, "person", "William Guy", "gemini", False)
    entities.link(conn, protest, "person", "Milton Young", "user", True)
    conn.commit()
    yield agent.connect(tmp_path / "carrel.db"), hearing, protest, cut, blank


def test_tools(ro):
    c, letter, clip = ro
    assert agent.overview(c)["sources"] == 2 and agent.overview(c)["reviewed"] == 1
    found = agent.search(c, "land grab")
    assert found["matches"] == 2 and "«land» «grab»" in found["results"][0]["snippet"].lower()
    assert agent.search(c, "land grab", reviewed_only=True)["results"][0]["id"] == clip
    assert agent.search(c, '"pool-hall (conservationists')["matches"] == 1  # bad FTS syntax: words instead
    # Words FTS5 can't read bare are quoted, keeping the operators; the agent is told.
    either = agent.search(c, "so-called OR stockmen's")
    assert either["matches"] == 2 and '"so-called" OR "stockmen\'s"' in either["note"]
    assert agent.search(c, "“land grab” OR “public domain”")["matches"] == 2  # curly quotes are phrases
    assert agent.search(c, "“grab land”")["matches"] == 0
    assert "can't start with NOT" in agent.search(c, "NOT stockmen")["note"]
    assert "note" not in agent.search(c, "(land OR howls) AND grab")
    card = agent.search(c, "Krug")["results"][0]
    assert (card["link"], card["transcription"]) == (f"http://127.0.0.1:5055/items/{letter}", "unreviewed LLM transcription")

    assert [r["id"] for r in agent.similar(c, note="land grab rhetoric")["results"]] == [clip, letter]
    assert [r["id"] for r in agent.similar(c, item_id=letter)["results"]] == [clip]
    assert "GEMINI_API_KEY" in agent.similar(c, text="rhetoric")["error"]
    assert agent.similar(c, text="x", embed=lambda texts, task: [array("f", [1, 0])])["results"][0]["id"] == letter
    # Words find only the letter, meaning ranks the clipping first; fused, both show, the letter (found both ways) on top.
    fused = agent.search(c, "myth", by_meaning=True, embed=lambda texts, task: [array("f", [0.6, 0.8])])
    assert [(r["id"], r["found_by"]) for r in fused["results"]] == [(letter, ["words", "meaning"]), (clip, ["meaning"])]
    assert fused["matches"] == 1 and "score" not in fused["results"][0] and fused["results"][1]["passage"]
    assert "GEMINI_API_KEY" in agent.search(c, "myth", by_meaning=True)["note"]
    assert [r["id"] for r in agent.similar(c, note="land grab rhetoric", doc_type="newspaper")["results"]] == [clip]

    item = agent.read(c, clip, max_chars=10)
    assert item["transcription"] == "Howls of l" and item["truncated"] and item["notes"].startswith("### Content")
    assert item["tags"]["person"] == {"accepted": [], "suggested": ["Frank Barrett"]}

    kwic = agent.keyword_in_context(c, "land grab")
    assert kwic["documents"] == 2 and kwic["uses"][0]["context"].startswith("The so-called «land grab» is a myth")
    who = agent.entity(c, "barrett")
    assert who["sources"] == 2 and who["years"] == ["1947", "1947"] and who["alongside"][0]["name"] == "Wyoming"
    assert agent.analysis_notes(c, query="phrase")["notes"][0]["title"] == "Land grab rhetoric"
    assert agent.analysis_notes(c, title="land grab rhetoric")["text"] == "How the phrase moves"


def test_never_writes(ro):
    c, letter, _ = ro
    with pytest.raises(sqlite3.OperationalError):
        c.execute("DELETE FROM items WHERE id=?", (letter,))


def test_tools_one_call_at_a_time(ro):
    # The server runs calls on worker threads; unlocked, these fail or come back empty on the shared connection.
    from concurrent.futures import ThreadPoolExecutor
    c, _, _ = ro
    search = next(t for t in agent.tools(c) if t.__name__ == "search")
    queries = ["land grab", "so-called OR stockmen's", "“land grab”", "(land OR howls) AND grab"] * 25
    with ThreadPoolExecutor(16) as pool:
        found = list(pool.map(search, queries))
    assert all(f["matches"] == f["shown"] == 2 for f in found)


def test_verify(hq):
    c, hearing, protest, cut, blank = hq
    ok = agent.verify(c, hearing, "Senator Young and Governor Guy spoke")
    assert ok == {"verified": True, "page": 2, "occurrences": 1, "link": f"http://127.0.0.1:5055/items/{hearing}?page=2",
                  "transcription": "unreviewed LLM transcription"}
    assert agent.verify(c, hearing, "will water the prairie")["page"] == 1           # two spaces in the text
    assert agent.verify(c, hearing, "“The Garrison Diversion”")["verified"] is False  # quote marks aren't in the text
    across = agent.verify(c, hearing, "the prairie. Senator Young")                   # runs over the page break
    assert across["verified"] and across["page"] == 1
    assert agent.verify(c, protest, "Farmers call Garrison a boondoggle.")["transcription"] == "reviewed"
    assert agent.verify(c, cut, "Garrison")["occurrences"] == 3
    wrong = agent.verify(c, hearing, "Senator Young and Governor Guy spoke against the project")
    assert wrong["verified"] is False and "Governor Guy spoke for the project" in wrong["closest"]
    assert agent.verify(c, hearing, "senator young")["verified"] is False             # case counts
    split = agent.verify(c, hearing, "The Garrison Diversion … the project")
    assert split["verified"] is False and "each part" in split["note"]
    assert "error" in agent.verify(c, 9999, "x") and "error" in agent.verify(c, blank, "x")
    assert "error" in agent.verify(c, hearing, "  ")
    assert "verify" in [t.__name__ for t in agent.tools(c)]


def test_search_by_date_covers_every_year(hq):
    c, hearing, protest, cut, blank = hq
    found = agent.search(c, "garrison", order="date", limit=2)
    assert found["by_year"] == [{"year": "1957", "matches": 1}, {"year": "1977", "matches": 2}]
    assert [r["id"] for r in found["results"]] == [hearing, cut]   # the best of each year, in date order
    assert found["matches"] == 3 and "«Garrison»" in found["results"][0]["snippet"]
    assert [r["id"] for r in agent.search(c, "garrison", order="date", limit=1)["results"]] == [hearing, cut]
    assert [r["id"] for r in agent.search(c, "garrison", order="date", limit=10)["results"]] == [hearing, protest, cut]
    assert [r["id"] for r in agent.search(c, "garrison", order="date", start_year=1970)["results"]] == [protest, cut]
    assert "words only" in agent.search(c, "garrison", order="date", by_meaning=True)["note"]
    assert "by_year" not in agent.search(c, "garrison")


def test_named(hq):
    c, hearing, protest, cut, blank = hq
    who = agent.named(c, "garrison")
    assert who["sources"] == 3
    assert who["names"] == [{"kind": "person", "name": "Milton Young", "sources": 2, "accepted": 2},
                            {"kind": "person", "name": "William Guy", "sources": 1, "accepted": 0}]
    assert who["wrote_or_received"] == [{"name": "William Guy", "wrote": 1, "received": 0}]
    assert agent.named(c, "garrison", start_year=1970)["names"][0]["sources"] == 1
    assert agent.named(c, "garrison", kind="place")["names"] == []
    assert agent.named(c, "zzz") == {"sources": 0, "names": [], "wrote_or_received": []}
    assert agent.named(c)["sources"] == 4   # no query: every source the filters leave


def test_together(hq):
    c, hearing, protest, cut, blank = hq
    both = agent.together(c, ["Young", "Guy"])
    assert both["sources"] == 2 and [r["id"] for r in both["results"]] == [hearing, protest]
    assert both["results"][0]["found"] == {"Young": ["tag", "text"], "Guy": ["tag", "text"]}
    assert both["results"][0]["pages_with_all"] == [2]
    assert both["results"][1]["found"] == {"Young": ["tag", "text"], "Guy": ["creator or recipient"]}
    assert both["results"][1]["pages_with_all"] == []            # Guy wrote it; the text never names him
    assert agent.together(c, ["Garrison", "boondoggle"])["results"][0]["found"]["boondoggle"] == ["text"]
    assert "nobody's tag" in agent.together(c, ["Garrison", "boondoggle"])["note"]
    assert agent.together(c, ["O'Mahoney", "Young"])["results"] == []   # an apostrophe is no syntax error
    assert agent.together(c, ["Young", "Guy"], start_year=1970)["sources"] == 1
    assert "error" in agent.together(c, ["Young"])


def test_the_workflow_names_real_tools_and_is_served_as_written(hq, monkeypatch, tmp_path):
    import re
    text = agent.workflow()
    assert text and not text.startswith("---")                    # the body, without the skill's frontmatter
    names = {t.__name__ for t in agent.tools(hq[0])}
    assert set(re.findall(r"`(\w+)\(", text)) <= names             # every tool it tells the agent to call exists
    assert {"verify", "named", "together"} <= set(re.findall(r"`(\w+)\(", text))
    assert "verify" in agent.INSTRUCTIONS
    monkeypatch.setattr(agent, "WORKFLOW", tmp_path / "no-such-file.md")
    assert agent.workflow() == ""                                  # the server then runs without the prompt


def test_verify_passes_nothing_that_is_not_there_as_written(hq, conn):
    c, hearing, protest, cut, blank = hq
    # Words slipped in as a tag or a comment are not stripped from the quote.
    assert agent.verify(c, hearing, "Senator Young and <never> Governor Guy spoke")["verified"] is False
    assert agent.verify(c, hearing, "Senator Young and <!-- not --> Governor Guy spoke")["verified"] is False
    ledger = make_item(conn, title="Ledger", date="1950-01-01")
    versions.add_transcription(conn, ledger, "Cattle < 5 head.\nMany words between.\nSheep > 9 head, the <u>so-called</u> surplus.",
                               origin="ocr")
    conn.commit()
    assert agent.verify(c, ledger, "Cattle 9 head")["verified"] is False       # a stray < swallows nothing
    assert agent.verify(c, ledger, "Cattle < 5 head. Many words between.")["verified"]
    ok = agent.verify(c, ledger, "the so-called surplus")                        # the transcriptions' own tags are markup
    assert ok["verified"] and ok["transcription"] == "unreviewed OCR, not a transcription"


def test_together_matches_whole_names(hq, conn):
    c, hearing, protest, cut, blank = hq
    piece = make_item(conn, title="Youngster piece", date="1980-01-01")
    versions.add_transcription(conn, piece, "<!-- page 1 -->\n\nA youngster met Governor Guy.\n\n<!-- page 2 -->\n\nSenator Young arrived.",
                               origin="user", reviewed=True)
    other = make_item(conn, title="Guyer letter", date="1981-01-01", creator="Tom Youngblood")
    versions.add_transcription(conn, other, "Nothing of either man here.", origin="user", reviewed=True)
    entities.link(conn, other, "person", "H. B. Guyer", "user", True)
    conn.commit()
    both = agent.together(c, ["young", "Guy"])
    assert [r["id"] for r in both["results"]] == [hearing, protest, piece]       # not Guyer's and Youngblood's letter
    assert both["results"][2]["pages_with_all"] == []                            # a youngster is not Young


def test_a_value_the_tools_do_not_know_is_an_error(hq):
    c = hq[0]
    assert "person" in agent.named(c, "garrison", kind="people")["error"]
    assert "date" in agent.search(c, "garrison", order="newest")["error"]
