"""Nested topic models: text prep, nesting, a stored run and the prototype page."""

import json

import pytest
from conftest import make_item

from carrel import entities, gemini, topics, versions

pytest.importorskip("sklearn")

GRAZING = "grazing cattle range forage permit allotment livestock fee rancher pasture " * 30
WATER = "irrigation reservoir canal dam diversion wetland drainage aquifer basin river " * 30


def corpus(conn, n=40):
    for i in range(n):
        body = GRAZING if i % 2 else WATER
        item = make_item(conn, date=f"{1970 + i % 10}-01-01")
        versions.add_transcription(conn, item, f"<!-- page 1 -->\n\n[handwritten: note] Dear Senator,\n{body}\nSincerely, Ronald Reagan",
                                   origin="gemini")
    return item


def test_passages_drop_markup_and_boilerplate_but_keep_names(conn):
    item = corpus(conn, 2)
    entities.suggest(conn, item, "person", "Ronald Reagan")
    entities.suggest(conn, item - 1, "person", "Ronald Reagan")
    versions.add_transcription(conn, item, f"<!-- page 1 -->\n\n{gemini.SKIPPED_PAGE}\n\nRonald Reagan wrote about grazing permits " + GRAZING,
                               origin="gemini")
    text = " ".join(c["text"] for c in topics.passages(conn))
    for gone in ("handwritten", "dear", "senator", "sincerely", "skipped", "page"):
        assert gone not in text.split()
    assert "grazing" in text and "permits" in text and "reagan" in text.split()


def test_run_nests_finer_topics_and_is_stored(conn, client):
    corpus(conn)
    run_id = topics.run(conn, scales=(2, 4), seed=3)
    run = topics.latest(conn)
    assert run["settings"]["people"] == "kept"
    assert run["id"] == run_id and run["settings"]["scales"] == [2, 4] and run["documents"] == 40
    trunk, branch = run["levels"]
    assert len(trunk) == 2 and len(branch) == 4
    assert {t["parent"] for t in branch} <= {t["id"] for t in trunk}
    words = [set(t["words"][:5]) for t in trunk]
    assert any({"grazing", "cattle"} & w for w in words) and any({"irrigation", "reservoir"} & w for w in words)
    assert abs(sum(t["share"] for t in trunk) - 1) < 0.01
    html = client.get("/analysis/topics").get_data(as_text=True)
    assert "heat-cell" in html and "0 of 4 named" in html and "whose papers" in html and "view=topic" in html
    assert "heat-cell" in client.get("/analysis/topics?view=time").get_data(as_text=True)  # the old address still works
    assert json.loads(client.get("/analysis/topics.json").get_data(as_text=True))["id"] == run_id
    with pytest.raises(ValueError, match="too few"):
        topics.run(conn, scales=(2, 400))


def test_topics_page_before_any_run(client):
    assert "just topics" in client.get("/analysis/topics").get_data(as_text=True)
    assert client.get("/analysis/topics.json").status_code == 404


def test_over_time_weights_bins_by_passages_and_marks_thin_and_flat():
    run = {"passages_per_year": {"1950": 300, "1951": 100, "1956": 50, "1980": 400},
           "levels": [[{"id": "0.0", "parent": None, "share": 1.0, "words": ["land"]}],
                      [{"id": "1.0", "parent": "0.0", "share": 0.1, "words": ["fees"], "by_year": {"1950": 0.1, "1951": 0.5, "1956": 0.9, "1980": 0.1}},
                       {"id": "1.1", "parent": "0.0", "share": 0.2, "words": ["prose"], "by_year": {"1950": 0.2, "1951": 0.2, "1980": 0.2}}]]}
    t = topics.over_time(run)
    assert [(b["label"], b["passages"], b["thin"]) for b in t["bins"]] == [
        ("1950–54", 400, False), ("1955–59", 50, True), ("1960–64", 0, True), ("1965–69", 0, True),
        ("1970–74", 0, True), ("1975–79", 0, True), ("1980–84", 400, False)]
    fees, prose = t["groups"][0]["rows"]
    assert fees["cells"][0] == pytest.approx((300 * 0.1 + 100 * 0.5) / 400) and fees["cells"][2] is None
    assert fees["peak"] == "1950–54" and not fees["flat"]  # the 0.9 sits in a thin bin, so it can't be the peak
    assert prose["flat"] and t["top"] == pytest.approx(0.2)


def test_one_topic_shows_passages_as_written_and_keeps_a_name(conn, client):
    corpus(conn)
    run_id = topics.run(conn, scales=(2, 4), seed=3)
    run = topics.latest(conn)
    bough = run["levels"][1][0]
    assert bough["near"][0]["id"] == bough["parent"] and len(bough["near"]) == 2
    assert bough["passages"] and len({p["item"] for p in bough["passages"]}) == len(bough["passages"])  # one passage each here
    assert abs(sum(c["share"] for c in bough["collections"]) - 1) < 0.01
    text = topics.passage_text(conn, bough["passages"][0])
    assert text.split()[0] in (GRAZING + WATER).split() and "[" not in text and "<!--" not in text  # as written, markup out
    assert any("," in p for p in (topics.passage_text(conn, q) for q in bough["passages"]))  # punctuation kept: "Sincerely,"
    html = client.get(f"/analysis/topics?view=topic&id={bough['id']}").get_data(as_text=True)
    assert "<mark>" in html and "Where it sits" in html
    r = client.post(f"/analysis/topics/{run_id}/{bough['id']}/name", data={"name": "Range fights"})
    assert r.status_code == 303
    html = client.get("/analysis/topics").get_data(as_text=True)
    assert "Range fights" in html and "1 of 4 named" in html
    client.post(f"/analysis/topics/{run_id}/{bough['id']}/name", data={"name": ""})
    assert topics.names(conn, run_id) == {}
    assert client.get("/analysis/topics?view=topic&id=9.9").status_code == 404


def test_overview_switches_between_the_finer_models(conn, client):
    corpus(conn)
    topics.run(conn, scales=(2, 4, 6), seed=3)
    html = client.get("/analysis/topics?level=2").get_data(as_text=True)
    assert "0 of 6 named" in html and "with 2, 4 and 6 topics" in html
    assert "0 of 4 named" in client.get("/analysis/topics?level=9").get_data(as_text=True)  # out of range: the middle model
    broad = client.get("/analysis/topics?level=0").get_data(as_text=True)
    assert "0 of 2 named" in broad and "broad topic</span>" not in broad and broad.count('class="heat-label') == 3  # 2 rows + the strip


def test_words_broken_at_line_ends_are_rejoined(conn):
    item = make_item(conn, date="1950-01-01")
    versions.add_transcription(conn, item, "the annual conven- \ntion of stockmen, a well-known meet-\n ing; Grazing-\nFees stay " + GRAZING, origin="gemini")
    [p] = topics.passages(conn)
    assert "convention" in p["text"].split() and "meeting" in p["text"].split()
    assert "tion" not in p["text"].split() and "grazing" in p["text"].split()  # a capital after the break isn't joined
    assert "convention" in topics.passage_text(conn, {**p, "item": item})
