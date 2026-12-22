"""Geocode place names against a local GeoNames download (issue: places map). A dry run unless saved with `save`.

`just geonames` puts the files in data/geonames: US.txt (every named US place, river, county, …),
cities15000.txt (the world's larger towns), admin1CodesASCII.txt (states and provinces) and
countryInfo.txt. A name resolves when, after reading a trailing state ("Bismarck, N.D.",
"Billings (Mont.)", "Salt Lake City UT"), it matches one place, or one state's places, or the state
most named alongside it on the same items ("Jamestown" next to North Dakota), or one town much larger
than the rest ("Chicago"). Anything else is listed as ambiguous or not found.
"""

import csv
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
# Older and newspaper abbreviations (periods and spaces removed before lookup).
OLD = {
    "ala": "AL", "ariz": "AZ", "ark": "AR", "calif": "CA", "cal": "CA", "colo": "CO", "conn": "CT",
    "del": "DE", "fla": "FL", "ida": "ID", "ill": "IL", "ind": "IN", "ia": "IA", "kans": "KS", "kan": "KS",
    "ky": "KY", "md": "MD", "mass": "MA", "mich": "MI", "minn": "MN", "miss": "MS", "mo": "MO",
    "mont": "MT", "nebr": "NE", "neb": "NE", "nev": "NV", "nmex": "NM", "ndak": "ND", "nodak": "ND",
    "sdak": "SD", "sodak": "SD", "okla": "OK", "ore": "OR", "oreg": "OR", "penn": "PA", "penna": "PA",
    "tenn": "TN", "tex": "TX", "va": "VA", "vt": "VT", "wash": "WA", "wis": "WI", "wisc": "WI",
    "wva": "WV", "wyo": "WY", "dc": "DC",
}
STATE_KEYS = {**{code.lower(): code for code in STATES}, **{n.lower(): c for c, n in STATES.items()}, **OLD}
PREFIXES = [(r"^st\.? ", "saint "), (r"^ste\.? ", "sainte "), (r"^ft\.? ", "fort "), (r"^mt\.? ", "mount ")]
DC = re.compile(r"(?i)^washington\W*d\W*c\W*$|^district of columbia$")
# Regions and directions: real places for the map's purposes, but not points ("West" is not West, Texas).
REGIONS = {"west", "east", "north", "south", "midwest", "the west", "american west", "america", "north america",
           "europe", "africa", "asia", "western states", "western united states", "dakotas", "the dakotas",
           "rockies", "rocky mountains", "great plains", "great basin", "great lakes", "red river valley",
           "pacific northwest", "northwest", "southwest", "intermountain west", "sagebrush country"}
# Feature classes, best first: towns, counties/states, then rivers, mountains, parks, buildings, …
CLASS_RANK = {"P": 0, "A": 1}


@dataclass
class Place:
    geonameid: str
    name: str
    lat: float
    lon: float
    fclass: str
    fcode: str
    country: str
    admin1: str
    population: int


@dataclass
class Result:
    entity_id: int
    name: str
    mentions: int
    how: str  # state | country | qualified | unique | hinted | largest | region | ambiguous | not found
    place: Place | None = None
    candidates: int = 0
    support: int = 0  # how many of the items with this name also name the place's state

    @property
    def confident(self) -> bool:
        """Safe to save without review: a state, a name with its state written in, or a match whose
        state the same items name at least twice. Countries wait (no coordinates yet)."""
        return self.how in ("state", "qualified") or (
            self.how in ("unique", "hinted", "largest") and self.support >= 2)


def key(text: str) -> str:
    """'St. Paul' -> 'saint paul': lower case, no periods, spelled-out prefixes, single spaces."""
    text = re.sub(r"\s+", " ", text.lower().replace(".", ". ")).strip()
    text = re.sub(r" co\.?$", " county", text)  # "Ventura Co."
    for pattern, full in PREFIXES:
        text = re.sub(pattern, full, text)
    text = re.sub(r"\s+", " ", re.sub(r"[.,'’]", "", text)).strip()
    return re.sub(r"^state of ", "", re.sub(r"\b(\w) (?=\w\b)", r"\1", text))  # initials: "u s" -> "us"


def state_code(text: str) -> str:
    return STATE_KEYS.get(re.sub(r"[\s.]", "", text.lower()), "") or STATE_KEYS.get(text.lower().strip(" ."), "")


def bare_state(name: str, base: str) -> str:
    """The state a name is on its own: "Wyoming", "Wyo.", "N.D.", "CA" (but not "in", "me", "or")."""
    code = state_code(base)
    return code if code and (len(base) > 2 or "." in name or name.isupper()) else ""


def split(name: str) -> tuple[str, str]:
    """'Bismarck, N.D.' / 'Billings (Mont.)' / 'Salt Lake City UT' -> ('bismarck', 'ND'); no state -> ''."""
    if DC.match(name.strip()):
        return "washington", "DC"
    if state_code(name):  # a state on its own ("West Virginia" is not West, Va.)
        return key(name), ""
    m = (re.match(r"^(.+?)\s*\(([^)]+)\)$", name) or re.match(r"^(.+?),\s*([^,]+)$", name)
         or re.match(r"^(.+?)\s+([A-Za-z]{2}|[A-Za-z. ]+\.)$", name))
    if m and (code := state_code(m.group(2))):
        return key(m.group(1)), code
    return key(name), ""


def load(folder: Path, wanted: set[str]) -> tuple[dict[str, list[Place]], dict[str, Place], dict[str, Place]]:
    """Places whose name is in `wanted`, plus US states and the world's countries by name."""
    by_name: dict[str, list[Place]] = defaultdict(list)
    states: dict[str, Place] = {}

    def take(row, country=None):
        p = Place(row[0], row[1], float(row[4]), float(row[5]), row[6], row[7], country or row[8], row[10],
                  int(row[14] or 0))
        if p.country == "US" and p.fcode == "ADM1":
            states[p.admin1] = p
        for n in {key(row[1]), key(row[2])} & wanted:
            by_name[n].append(p)

    with open(folder / "US.txt", encoding="utf-8") as f:
        for row in csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE):
            take(row)
    with open(folder / "cities15000.txt", encoding="utf-8") as f:
        for row in csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE):
            if row[8] != "US":
                take(row)
    countries = {}
    with open(folder / "countryInfo.txt", encoding="utf-8") as f:
        for line in f:
            if not line.startswith("#"):
                row = line.rstrip("\n").split("\t")
                # ponytail: no coordinates for countries yet; use the capital's when the map needs them.
                countries[key(row[4])] = Place(row[16], row[4], 0.0, 0.0, "A", "PCLI", row[0], "", int(row[7] or 0))
    us = countries.get("united states")
    countries.update({"united states of america": us, "us": us, "usa": us})
    return by_name, states, countries


def resolve(base: str, state: str, by_name, hints: Counter) -> tuple[str, Place | None, int]:
    found = by_name.get(base, [])
    if state:
        found = [p for p in found if p.country == "US" and p.admin1 == state]
    if any(p.fclass in CLASS_RANK for p in found):
        found = [p for p in found if p.fclass in CLASS_RANK]
    best = lambda ps: min(ps, key=lambda p: (CLASS_RANK.get(p.fclass, 9), -p.population))
    if not found:
        return "not found", None, 0
    if state:
        return "qualified", best(found), len(found)
    regions = {(p.country, p.admin1) for p in found}
    if len(regions) == 1:
        return "unique", best(found), len(found)
    by_state = Counter({p.admin1: hints[p.admin1] for p in found if p.country == "US" and hints[p.admin1]})
    ranked = by_state.most_common(2)
    if ranked and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]):
        return "hinted", best([p for p in found if p.country == "US" and p.admin1 == ranked[0][0]]), len(found)
    towns = [p for p in found if p.fclass == "P"]
    towns = sorted([p for p in towns if p.country == "US"] or towns, key=lambda p: -p.population)  # US first
    if towns and towns[0].population >= 50_000 and towns[0].population >= 5 * (towns[1].population if len(towns) > 1 else 0):
        return "largest", towns[0], len(found)
    return "ambiguous", None, len(found)


def geocode(conn, folder: Path) -> list[Result]:
    """Every place name in Carrel, resolved or not. Reads only; `save` stores the confident ones."""
    rows = conn.execute(
        "SELECT e.id, e.name, count(ie.item_id) FROM entities e JOIN item_entities ie ON ie.entity_id=e.id"
        " WHERE e.kind='place' GROUP BY e.id").fetchall()
    parts = {r[0]: split(r[1]) for r in rows}
    by_name, states, countries = load(folder, {k for base, _ in parts.values() for k in (base, base + " county")})

    # The states each item names, directly ("Wyoming") or in a qualified name ("Cody, Wyo."), as hints.
    names = {r[0]: r[1] for r in rows}
    own_state = {eid: s or bare_state(names[eid], b) for eid, (b, s) in parts.items()}
    tagged = conn.execute("SELECT ie.item_id, ie.entity_id FROM item_entities ie"
                          " JOIN entities e ON e.id=ie.entity_id WHERE e.kind='place'").fetchall()
    item_states = defaultdict(Counter)
    for item_id, eid in tagged:
        if own_state.get(eid):
            item_states[item_id][own_state[eid]] += 1
    hints = defaultdict(Counter)
    for item_id, eid in tagged:
        hints[eid].update(item_states[item_id].keys())

    results = []
    for eid, name, mentions in rows:
        base, state = parts[eid]
        if not state and (code := bare_state(name, base)) and code in states:
            results.append(Result(eid, name, mentions, "state", states[code], 1))
        elif not state and base in REGIONS:
            results.append(Result(eid, name, mentions, "region"))
        elif not state and base in countries and countries[base]:
            results.append(Result(eid, name, mentions, "country", countries[base], 1))
        else:
            how, place, n = resolve(base, state, by_name, hints[eid])
            if how in ("ambiguous", "not found"):  # "Stutsman" is Stutsman County
                county = resolve(base + " county", state, by_name, hints[eid])
                if county[1]:
                    how, place, n = county
            support = hints[eid][place.admin1] if place and place.country == "US" else 0
            results.append(Result(eid, name, mentions, how, place, n, support))
    return results


def placed(conn) -> set[int]:
    """Place names that already have coordinates: `save` leaves them alone unless asked to redo them."""
    return {r[0] for r in conn.execute("SELECT id FROM entities WHERE kind='place' AND lat IS NOT NULL")}


def save(conn, results: list[Result], redo: bool = False) -> int:
    """Store the confident matches on their entities; the rest are left unplaced. Names already placed
    keep their coordinates (new tags can tip a match elsewhere) unless `redo`."""
    keep = set() if redo else placed(conn)
    sure = [r for r in results if r.confident and r.entity_id not in keep]
    conn.executemany(
        "UPDATE entities SET lat=?, lon=?, geonameid=?, geo_name=?, geo_how=? WHERE id=?",
        [(r.place.lat, r.place.lon, r.place.geonameid,
          r.place.name if r.how == "state" else f"{r.place.name}, {where(r.place)}", r.how, r.entity_id) for r in sure])
    conn.commit()
    return len(sure)


def where(p: Place) -> str:
    return p.admin1 if p.country == "US" and p.admin1 else p.country


def report(results: list[Result]) -> str:
    total_names, total_tags = len(results), sum(r.mentions for r in results)
    if not total_tags:
        return "No place names are tagged on items yet."
    order = ["state", "country", "qualified", "unique", "hinted", "largest", "region", "ambiguous", "not found"]
    labels = {"state": "a US state", "country": "a country", "qualified": "town etc. with its state in the name",
              "unique": "only one match", "hinted": "picked by the states on the same items",
              "largest": "the one much larger town", "region": "a region, not a point (West, Dakotas)",
              "ambiguous": "AMBIGUOUS (several, no way to pick)",
              "not found": "NOT FOUND in GeoNames"}
    lines = [f"{total_names:,} place names, {total_tags:,} tags on items.", ""]
    resolved_names = resolved_tags = 0
    for how in order:
        group = [r for r in results if r.how == how]
        names, tags = len(group), sum(r.mentions for r in group)
        if how not in ("region", "ambiguous", "not found"):
            resolved_names, resolved_tags = resolved_names + names, resolved_tags + tags
        lines.append(f"  {names:>5,} names {names / total_names:>4.0%}  {tags:>6,} tags {tags / total_tags:>4.0%}  {labels[how]}")
    sure = [r for r in results if r.confident]
    lines.append(f"  confident (saved by --apply): {len(sure):,} names, {sum(r.mentions for r in sure):,} tags"
                 f" ({sum(r.mentions for r in sure) / total_tags:.0%})")
    lines.append(f"  resolved: {resolved_names:,} names ({resolved_names / total_names:.0%}),"
                 f" {resolved_tags:,} tags ({resolved_tags / total_tags:.0%})")
    same = defaultdict(list)
    for r in results:
        if r.place:
            same[r.place.geonameid].append(r)
    groups = sorted((g for g in same.values() if len(g) > 1), key=lambda g: -sum(r.mentions for r in g))
    lines += ["", f"{len(groups):,} places go by more than one name ({sum(len(g) for g in groups):,} names), e.g.:"]
    lines += [f"  {g[0].place.name}, {where(g[0].place)}: "
              + " | ".join(r.name for r in sorted(g, key=lambda r: -r.mentions)[:6]) for g in groups[:12]]
    for how in ("hinted", "largest", "ambiguous", "not found"):
        top = sorted((r for r in results if r.how == how), key=lambda r: -r.mentions)[:15]
        lines += ["", f"Most-tagged {labels[how].split(' (')[0].lower()}:"]
        lines += [f"  {r.mentions:>4} {r.name}" + (f" -> {r.place.name}, {where(r.place)}" if r.place else "")
                  + (f" ({r.candidates} candidates)" if r.how == "ambiguous" else "") for r in top]
    return "\n".join(lines)


def write_csv(results: list[Result], path: Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["entity_id", "name", "tags", "how", "candidates", "geonameid", "place", "state", "country",
                    "feature", "lat", "lon"])
        for r in sorted(results, key=lambda r: -r.mentions):
            p = r.place
            w.writerow([r.entity_id, r.name, r.mentions, r.how, r.candidates] +
                       ([p.geonameid, p.name, p.admin1, p.country, p.fcode, p.lat, p.lon] if p else [""] * 7))
