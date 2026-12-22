from carrel import analysis, entities, places
from tests.conftest import make_item

US = [  # id, name, asciiname, alternates, lat, lon, class, code, country, cc2, admin1, …, population
    ("1", "North Dakota", "North Dakota", "", "47.5", "-100.5", "A", "ADM1", "US", "", "ND"),
    ("2", "Wyoming", "Wyoming", "", "43", "-107.5", "A", "ADM1", "US", "", "WY"),
    ("3", "Bismarck", "Bismarck", "", "46.8", "-100.8", "P", "PPLA", "US", "", "ND", "", "", "", "73000"),
    ("4", "Bismarck", "Bismarck", "", "38.6", "-90.6", "P", "PPL", "US", "", "MO", "", "", "", "1500"),
    ("5", "Jamestown", "Jamestown", "", "46.9", "-98.7", "P", "PPLA2", "US", "", "ND", "", "", "", "15000"),
    ("6", "Jamestown", "Jamestown", "", "42.1", "-79.2", "P", "PPL", "US", "", "NY", "", "", "", "29000"),
    ("7", "Stutsman County", "Stutsman County", "", "47", "-98.9", "A", "ADM2", "US", "", "ND"),
    ("8", "Cody", "Cody", "", "44.5", "-109", "P", "PPLA2", "US", "", "WY", "", "", "", "10000"),
    ("9", "Spring Creek", "Spring Creek", "", "44", "-104", "H", "STM", "US", "", "SD"),
    ("10", "Spring Creek", "Spring Creek", "", "41", "-110", "H", "STM", "US", "", "UT"),
    ("11", "West", "West", "", "31.8", "-97.1", "P", "PPL", "US", "", "TX", "", "", "", "2800"),
]


def gazetteer(folder):
    rows = ["\t".join(r + ("",) * (19 - len(r))) for r in US]
    (folder / "US.txt").write_text("\n".join(rows) + "\n")
    (folder / "cities15000.txt").write_text("")
    (folder / "countryInfo.txt").write_text("#ISO\nUS\tUSA\t840\tUS\tUnited States\tWashington\t9629091\t327167434\t"
                                            "NA\t.us\tUSD\tDollar\t1\t\t\ten-US\t6252001\tCA,MX\t\n")
    return folder


def test_dry_run_resolves_names_by_state_hints_and_counties(conn, tmp_path):
    tags = {"letter": ["Bismarck, N.D.", "N.D.", "Jamestown"], "cody": ["Cody, Wyo.", "Wyoming"],
            "other": ["Stutsman", "Spring Creek", "West", "USA", "Nowhere"]}
    for title, names in tags.items():
        item = make_item(conn, title=title)
        for n in names:
            entities.link(conn, item, "place", n, "gemini", False)
    conn.commit()
    got = {r.name: (r.how, r.place and (r.place.name, places.where(r.place)))
           for r in places.geocode(conn, gazetteer(tmp_path))}
    assert got == {
        "Bismarck, N.D.": ("qualified", ("Bismarck", "ND")), "N.D.": ("state", ("North Dakota", "ND")),
        "Jamestown": ("hinted", ("Jamestown", "ND")),  # North Dakota is on the same item
        "Cody, Wyo.": ("qualified", ("Cody", "WY")), "Wyoming": ("state", ("Wyoming", "WY")),
        "Stutsman": ("unique", ("Stutsman County", "ND")), "Spring Creek": ("ambiguous", None),
        "West": ("region", None), "USA": ("country", ("United States", "US")), "Nowhere": ("not found", None)}


def test_split_reads_trailing_states():
    assert places.split("Billings (Mont.)") == ("billings", "MT")
    assert places.split("Salt Lake City UT") == ("salt lake city", "UT")
    assert places.split("Washington, D. C.") == ("washington", "DC")
    assert places.split("West Virginia") == ("west virginia", "")
    assert places.split("St. Paul, Minn.") == ("saint paul", "MN")
    assert places.split("Grand Forks") == ("grand forks", "")


def test_apply_saves_confident_matches_for_the_map(conn, client, tmp_path):
    for title, names in {"a": ["Cody, Wyo.", "Wyoming"], "b": ["Cody", "Wyoming"], "c": ["Spring Creek"]}.items():
        item = make_item(conn, title=title, date="1979-05-01")
        for n in names:
            entities.link(conn, item, "place", n, "gemini", False)
    conn.commit()
    results = places.geocode(conn, gazetteer(tmp_path))
    assert {r.name: r.confident for r in results} == {
        "Cody, Wyo.": True, "Wyoming": True, "Cody": False, "Spring Creek": False}  # "Cody": Wyoming on only 1 item
    assert places.save(conn, results) == 2
    data = analysis.place_map(conn, 1970, 1990)
    assert [(p["name"], p["names"], len(p["items"])) for p in data["places"]] == [("Cody, WY", ["Cody, Wyo."], 1)]
    assert [(s["name"], len(s["items"])) for s in data["states"]] == [("Wyoming", 2)]
    assert analysis.place_map(conn, 1990, 2000)["places"] == []
    html = client.get("/analysis/places").get_data(as_text=True)
    assert "Cody, WY" in html and "states-albers-10m.json" in html


def test_apply_keeps_names_already_placed_unless_redone_or_renamed(conn, tmp_path):
    item = make_item(conn, title="a")
    cody = entities.link(conn, item, "place", "Cody, Wyo.", "gemini", False)
    entities.link(conn, item, "place", "Wyoming", "gemini", False)
    conn.commit()
    folder = gazetteer(tmp_path)
    assert places.save(conn, places.geocode(conn, folder)) == 2
    conn.execute("UPDATE entities SET lat=1, geo_name='By hand' WHERE id=?", (cody,))
    conn.commit()
    assert places.save(conn, places.geocode(conn, folder)) == 0  # both placed: kept
    assert entities.get(conn, cody)["geo_name"] == "By hand"
    entities.rename(conn, cody, "Cody, Wyoming")
    assert entities.get(conn, cody)["lat"] is None  # renamed: placed again next time
    assert places.save(conn, places.geocode(conn, folder)) == 1
    assert entities.get(conn, cody)["geo_name"] == "Cody, WY"
    assert places.save(conn, places.geocode(conn, folder), redo=True) == 2
