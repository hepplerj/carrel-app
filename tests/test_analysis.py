"""Correspondence network and terms over time."""

import json
import xml.etree.ElementTree as ET

from conftest import make_item

from carrel import analysis, db, versions


def letter(conn, sender, recipient, date, guessed=()):
    return make_item(conn, doc_type="letter", creator=sender, recipient=recipient, date=date,
                     gemini_fields=json.dumps(list(guessed)))


def test_network_weights_years_and_confirmation(conn):
    letter(conn, "Cecil Andrus", "Malcolm Wallop", "1979-02-01")
    letter(conn, "Cecil Andrus", "Malcolm Wallop", "1980-05", guessed=["recipient"])
    letter(conn, "Malcolm Wallop", "Cecil Andrus", "1980")
    letter(conn, "James Watt", "Orrin Hatch", "1983-01-01")
    make_item(conn, doc_type="newspaper", creator="AP", recipient="", date="1980")  # not a letter
    make_item(conn, doc_type="letter", creator="Someone", recipient="", date="1980")  # no recipient
    net = analysis.network(conn)
    first = net["links"][0]
    assert (first["source"], first["target"], first["weight"], first["confirmed"]) == ("Cecil Andrus", "Malcolm Wallop", 2, 1)
    assert net["letters"] == 4 and len(net["nodes"]) == 4
    assert {n["id"]: (n["sent"], n["received"]) for n in net["nodes"]}["Cecil Andrus"] == (2, 1)
    assert analysis.network(conn, 1980, 1980)["letters"] == 2
    assert analysis.network(conn, min_letters=2)["letters"] == 2


def test_network_exports(conn):
    letter(conn, 'Bill "Doc" Smith', "Ann Lee, Esq.", "1981-03-02")
    net = analysis.network(conn)
    csv = analysis.network_csv(net)
    assert csv.splitlines()[1].startswith('"Bill ""Doc"" Smith","Ann Lee, Esq.",1,1,1981-03-02,1981-03-02,')
    root = ET.fromstring(analysis.network_gexf(net))  # well-formed, with escaped labels
    ns = {"g": "http://gexf.net/1.3"}
    assert {n.get("label") for n in root.iterfind(".//g:node", ns)} == {'Bill "Doc" Smith', "Ann Lee, Esq."}
    assert root.find(".//g:edge", ns).get("weight") == "1"


def test_terms_over_time_counts_phrases_per_year_and_normalizes(conn):
    texts = {"1979": ["the Sagebrush Rebellion began", "nothing here"],
             "1980": ["Sagebrush Rebellion grows", "the sagebrush rebellion, again", "grazing fees rose"]}
    for year, docs in texts.items():
        for t in docs:
            versions.add_transcription(conn, make_item(conn, date=f"{year}-01-01"), t, origin="user")
    result = analysis.terms_over_time(conn, ["Sagebrush Rebellion", "grazing fees", "!!"])
    rebellion, fees = result["series"]  # a term with no words is dropped
    assert rebellion["total"] == 3
    assert {y["year"]: (y["count"], y["per100"]) for y in rebellion["years"]} == {"1979": (1, 50.0), "1980": (2, 66.67)}
    assert fees["total"] == 1
    assert "\"grazing fees\",1980,1,33.33,3" in analysis.terms_csv(result)
    assert analysis.terms_over_time(conn, ["Sagebrush Rebellion"], 1980, 1980)["series"][0]["total"] == 2  # range applies


def test_analysis_page_and_export_routes(conn, client):
    letter(conn, "Cecil Andrus", "Malcolm Wallop", "1979-02-01")
    versions.add_transcription(conn, make_item(conn, date="1979"), "Sagebrush Rebellion", origin="user")
    assert "Correspondence network" in client.get("/analysis").get_data(as_text=True)
    assert "2 people, 1 letters" in client.get("/analysis/network").get_data(as_text=True)
    assert "Sagebrush Rebellion: 1 document" in client.get("/analysis/terms?terms=Sagebrush+Rebellion").get_data(as_text=True)
    assert "<h3>Analytics</h3>" in client.get("/").get_data(as_text=True)
    r = client.get("/analysis/network.gexf?from=1979&to=1979")
    assert r.headers["Content-Disposition"].endswith('carrel-correspondence-1979-1979.gexf"')
    data = json.loads(client.get("/analysis/network.json").get_data(as_text=True))
    assert data["range"] == [1979, 1979] and data["links"][0]["letters"][0]["date"] == "1979-02-01"
    assert client.get("/analysis/network.svg").status_code == 404
    assert "Sagebrush Rebellion" in client.get("/analysis/terms.csv?terms=Sagebrush+Rebellion").get_data(as_text=True)


def test_people_mentioned_together(conn, client):
    from carrel import entities
    a = make_item(conn, title="Ranch letter", doc_type="letter", date="1979-05-01",
                  creator="Claude Olson", recipient="Fred Dressler")
    b = make_item(conn, title="Grazing story", doc_type="newspaper", date="1980-02-02")
    c = make_item(conn, title="Undated memo", doc_type="memorandum")
    olson = entities.get_or_create(conn, "person", "Claude E. Olson")
    conn.execute("UPDATE entities SET aliases='[\"Claude Olson\"]' WHERE id=?", (olson,))
    for item in (b, c):
        entities.suggest(conn, item, "person", "Claude E. Olson")
        entities.suggest(conn, item, "person", "Fred Dressler")
    entities.suggest(conn, b, "person", "Jack Milburn")
    conn.commit()
    net = analysis.comentions(conn, min_shared=2, focus="claude olson")  # aliases and case resolve
    assert net["focus"] == "Claude E. Olson"
    [link] = net["links"]
    assert (link["source"], link["target"], link["weight"]) == ("Claude E. Olson", "Fred Dressler", 3)
    assert link["confirmed"] == 1  # only the letter, where both were named by the catalog
    assert {n["id"] for n in net["nodes"]} == {"Claude E. Olson", "Fred Dressler"}
    assert len(analysis.comentions(conn, start=1979, end=1980, min_shared=1)["links"]) == 3  # undated memo left out
    html = client.get("/analysis/people?person=Claude+E.+Olson").get_data(as_text=True)
    assert "<strong>Claude E. Olson</strong> and the 1 person who shares" in html
    assert "Nobody called" in client.get("/analysis/people?person=Nobody+Here").get_data(as_text=True)
    csv = client.get("/analysis/people.csv?person=Claude+E.+Olson").get_data(as_text=True)
    assert csv.splitlines()[1].startswith("Claude E. Olson,Fred Dressler,3,1,")
    assert "undirected" in client.get("/analysis/people.gexf").get_data(as_text=True)



def test_people_mentioned_with_organizations(conn, client):
    from carrel import entities
    a = make_item(conn, title="Ranch letter", doc_type="letter", date="1979-05-01", creator="Claude Olson")
    b = make_item(conn, title="Grazing story", doc_type="newspaper", date="1980-02-02")
    for item in (a, b):
        entities.suggest(conn, item, "organization", "Bureau of Land Management")
    entities.suggest(conn, b, "person", "Claude Olson")
    entities.suggest(conn, b, "person", "Fred Dressler")
    conn.commit()
    net = analysis.comentions(conn, min_shared=1, orgs=True)
    assert {(l["source"], l["target"], l["weight"]) for l in net["links"]} == {
        ("Claude Olson", "Bureau of Land Management", 2), ("Fred Dressler", "Bureau of Land Management", 1)}
    assert {n["id"]: n["kind"] for n in net["nodes"]}["Bureau of Land Management"] == "organization"
    net = analysis.comentions(conn, min_shared=2, focus="bureau of land management", orgs=True)
    assert net["focus"] == "Bureau of Land Management" and len(net["links"]) == 1
    html = client.get("/analysis/organizations?person=Bureau+of+Land+Management&min=1").get_data(as_text=True)
    assert "People mentioned with organizations" in html and "<strong>Bureau of Land Management</strong>" in html
    csv = client.get("/analysis/organizations.csv?min=1").get_data(as_text=True)
    assert csv.splitlines()[1].startswith("Claude Olson,Bureau of Land Management,2,")
    assert "People mentioned with organizations" in client.get("/analysis").get_data(as_text=True)

def test_term_context_lists_each_use_with_its_surroundings(conn):
    item = make_item(conn, title="Hearing", date="1979-06-02")
    versions.add_transcription(conn, item, "Ranchers said grazing\nfees were too high. Later, Grazing fees again.", origin="user")
    db.reindex(conn, item)
    other = make_item(conn, title="Other year", date="1980-01-01")
    versions.add_transcription(conn, other, "grazing fees", origin="user")
    db.reindex(conn, other)
    [doc] = analysis.term_context(conn, "grazing fees", 1979)
    assert (doc["title"], doc["uses"]) == ("Hearing", 2)
    assert doc["hits"][0] == {"before": "Ranchers said", "match": "grazing fees",
                              "after": "were too high. Later, Grazing fees again."}
    assert doc["hits"][1]["match"] == "Grazing fees"
    assert analysis.term_context(conn, "", 1979) == []


def test_term_context_page_shows_every_use(conn, client):
    item = make_item(conn, title="Hearing", date="1979-06-02")
    versions.add_transcription(conn, item, "grazing fees, more words. " * 8, origin="user")
    db.reindex(conn, item)
    assert len(analysis.term_context(conn, "grazing fees", 1979)[0]["hits"]) == 6  # the agent's short answer
    html = client.get("/analysis/terms/context?term=grazing+fees&year=1979").get_data(as_text=True)
    assert html.count("<mark>") == 8
