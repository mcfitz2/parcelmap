"""Offline geocoding of carrier scan locations ("SHENZHEN, CN", "CHICAGO, IL").

Uses the city list bundled with geonamescache, so where parcels go is never
sent to a geocoding service. City precision is all a scan event has anyway.
"""

import re
import unicodedata
from functools import lru_cache
from typing import NamedTuple

import geonamescache

AIRPORTS = {
    "ORD": ("chicago", "US"), "JFK": ("new york city", "US"), "EWR": ("newark", "US"), "LAX": ("los angeles", "US"),
    "SFO": ("san francisco", "US"), "ANC": ("anchorage", "US"), "MIA": ("miami", "US"), "DFW": ("dallas", "US"),
    "ATL": ("atlanta", "US"), "SEA": ("seattle", "US"), "CVG": ("cincinnati", "US"), "SDF": ("louisville", "US"),
    "MEM": ("memphis", "US"), "SZX": ("shenzhen", "CN"), "CAN": ("guangzhou", "CN"), "PVG": ("shanghai", "CN"),
    "PEK": ("beijing", "CN"), "HGH": ("hangzhou", "CN"), "XMN": ("xiamen", "CN"), "CGO": ("zhengzhou", "CN"),
    "HKG": ("hong kong", "HK"), "ICN": ("incheon", "KR"), "NRT": ("tokyo", "JP"), "TPE": ("taipei", "TW"),
    "SIN": ("singapore", "SG"), "LGG": ("liege", "BE"), "FRA": ("frankfurt am main", "DE"), "LHR": ("london", "GB"),
    "AMS": ("amsterdam", "NL"),
}  # fmt: skip

_NOISE = re.compile(
    r"\b(?:international|intl|distribution|sorting|sort|processing|logistics|network|regional|facility|center|centre|hub"
    r"|warehouse|airport|gateway|depot|station|terminal|post office|customs|city|shi|metro|district|province|port|isc"
    r"|carrier|usps|transit)\b",
    re.IGNORECASE,
)


class City(NamedTuple):
    name: str
    lat: float
    lon: float
    country: str
    state: str
    population: int


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).lower().strip()


@lru_cache(maxsize=1)
def _index():
    gc = geonamescache.GeonamesCache(min_city_population=5000)
    # Slim tuples: the library's own records take five times the memory.
    cities: dict[str, list[City]] = {}
    for c in gc.get_cities().values():
        own = _fold(c["name"])
        city = City(own, c["latitude"], c["longitude"], c["countrycode"], c["admin1code"], c["population"])
        for name in {own, *(_fold(a) for a in c["alternatenames"] if len(a) > 1)}:
            cities.setdefault(name, []).append(city)
    countries = {}
    for iso, c in gc.get_countries().items():
        for name in (iso, c["iso3"], c["name"]):
            countries[_fold(name)] = iso
    countries |= {"usa": "US", "united states of america": "US", "uk": "GB", "china": "CN", "中国": "CN", "mainland china": "CN",
                  "korea": "KR", "south korea": "KR", "hong kong": "HK"}  # fmt: skip
    states = {}
    for code, s in gc.get_us_states().items():
        states[code.lower()] = states[_fold(s["name"])] = code
    return cities, countries, states


def _names(token: str):
    """Spellings of one token to try as a city, most literal first."""
    yield token
    stripped = re.sub(r"\s+", " ", _NOISE.sub(" ", token)).strip()
    if stripped and stripped != token:
        yield stripped
    if token.endswith(("市", "区")):
        yield token[:-1]


@lru_cache(maxsize=4096)
def locate(text: str, country: str | None = None) -> tuple[float, float] | None:
    if not text or not text.strip():
        return None
    cities, countries, states = _index()
    if m := re.search(r"\b([A-Z]{3})\b", text):
        if m[1] in AIRPORTS and (len(text.strip()) <= 4 or re.search(r"airport|gateway|hub|isc", text, re.IGNORECASE)):
            name, country = AIRPORTS[m[1]]
            text = name
    text = re.sub(r"\b\d{4,}(?:-\d+)?\b", " ", text)  # postcodes
    tokens = [t for t in (_fold(t) for t in re.split(r"[,;/|()\[\]\n]|\s-\s", text)) if t]
    # "CHICAGO IL", "CHICAGO IL DISTRIBUTION CENTER": split the state off
    split = []
    for t in tokens:
        bare = re.sub(r"\s+", " ", _NOISE.sub(" ", t)).strip()
        if (m := re.fullmatch(r"(.+) ([a-z]{2})", bare)) and m[2] in states and t not in countries:
            split += [m[1], m[2]]
        else:
            split.append(t)
    tokens = split

    state = None
    named = []
    for i, t in enumerate(tokens):
        last = i == len(tokens) - 1
        if len(tokens) > 1 and i > 0 and t in states and (country in (None, "US")):
            state = states[t]
        elif t in countries and (last or len(t) > 3) and not (len(tokens) == 1 and t in cities):
            country = country or countries[t]
        else:
            named.append(t)

    def pick(name: str, cc: str | None, st: str | None):
        found = cities.get(name, [])
        if cc:
            found = [c for c in found if c.country == cc]
        if st:
            found = [c for c in found if c.country == "US" and c.state == st]
        if not cc and not st:
            found = [c for c in found if c.population >= 100_000]
        # Prefer the city whose own name it is over one that lists it as an alias.
        return max(found, key=lambda c: (c.name == name, c.population), default=None)

    attempts = [(None, state)] if state else []
    if state and state.lower() in countries:  # "TORONTO, CA": California or Canada
        attempts.append((countries[state.lower()], None))
    attempts += [(country, None)] if country else ([] if state else [(None, None)])
    for cc, st in attempts:
        for token in named:
            for name in _names(token):
                if c := pick(name, cc, st):
                    return c.lat, c.lon
    for t in (country or "").lower(), *tokens:  # city states
        if t in ("hk", "hong kong", "sg", "singapore", "mo", "macao"):
            if c := pick({"hk": "hong kong", "sg": "singapore", "mo": "macau", "macao": "macau"}.get(t, t), None, None):
                return c.lat, c.lon
    return None
