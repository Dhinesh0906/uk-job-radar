"""Which countries the job search covers (beyond the UK) and how to recognise them in a location string.

TARGET_COUNTRIES (in .env, comma-separated ISO codes) controls it. Default: the UK plus the countries where an
Indian graduate can realistically get an employer-sponsored work visa — Ireland, the EU (Blue Card),
Switzerland, Singapore, Malaysia, Canada, Australia, New Zealand, Japan, South Korea and Dubai (only Dubai,
not the rest of the UAE — code DXB). Other countries (US, rest of the Gulf, other Asia)
are recognised only so their jobs are filtered out; add a code to TARGET_COUNTRIES to include one.
"""

from __future__ import annotations

import os
import re

DEFAULT_TARGETS = ("GB,IE,DE,NL,FR,ES,PT,PL,SE,DK,FI,NO,BE,AT,CH,CZ,IT,EE,LU,IS,GR,HU,RO,BG,HR,SI,SK,LT,LV,"
                   "MT,CY,RS,UA,BA,AL,MK,ME,MD,XK,LI,MC,AD,SM,TR,SG,MY,CA,AU,NZ,JP,KR,DXB")

# country code -> names + major tech cities (lower-case, matched as whole words)
_COUNTRY_WORDS: dict[str, tuple[str, ...]] = {
    "GB": ("united kingdom", "england", "scotland", "wales", "northern ireland"),
    "IE": ("ireland", "dublin", "cork", "galway", "limerick"),
    "DE": ("germany", "deutschland", "berlin", "munich", "münchen", "hamburg", "frankfurt", "cologne", "köln",
           "stuttgart", "düsseldorf", "dusseldorf", "leipzig", "dresden", "karlsruhe", "nuremberg", "nürnberg"),
    "NL": ("netherlands", "the netherlands", "holland", "amsterdam", "rotterdam", "utrecht", "eindhoven",
           "the hague", "den haag", "delft", "leiden", "groningen"),
    "FR": ("france", "paris", "lyon", "toulouse", "nice", "sophia antipolis", "grenoble", "nantes", "bordeaux"),
    "ES": ("spain", "españa", "madrid", "barcelona", "valencia", "málaga", "malaga", "seville"),
    "PT": ("portugal", "lisbon", "lisboa", "porto", "braga"),
    "PL": ("poland", "warsaw", "warszawa", "kraków", "krakow", "wrocław", "wroclaw", "gdańsk", "gdansk", "poznań", "poznan"),
    "SE": ("sweden", "stockholm", "gothenburg", "göteborg", "malmö", "malmo", "uppsala"),
    "DK": ("denmark", "copenhagen", "københavn", "aarhus"),
    "FI": ("finland", "helsinki", "espoo", "tampere", "oulu"),
    "NO": ("norway", "oslo", "bergen", "trondheim"),
    "BE": ("belgium", "brussels", "bruxelles", "antwerp", "ghent", "leuven"),
    "AT": ("austria", "vienna", "wien", "graz", "linz"),
    "CH": ("switzerland", "zurich", "zürich", "geneva", "genève", "basel", "lausanne", "bern", "zug"),
    "CZ": ("czech republic", "czechia", "prague", "praha", "brno"),
    "IT": ("italy", "milan", "milano", "rome", "roma", "turin", "torino", "bologna"),
    "EE": ("estonia", "tallinn", "tartu"),
    "LU": ("luxembourg",),
    "IS": ("iceland", "reykjavik", "reykjavík"),
    "GR": ("greece", "athens", "thessaloniki"),
    "HU": ("hungary", "budapest", "debrecen"),
    "RO": ("romania", "bucharest", "bucurești", "cluj", "cluj-napoca", "iasi", "iași", "timisoara", "timișoara"),
    "BG": ("bulgaria", "sofia", "plovdiv", "varna"),
    "HR": ("croatia", "zagreb", "split", "rijeka"),
    "SI": ("slovenia", "ljubljana", "maribor"),
    "SK": ("slovakia", "bratislava", "košice", "kosice"),
    "LT": ("lithuania", "vilnius", "kaunas"),
    "LV": ("latvia", "riga", "rīga"),
    "MT": ("malta", "valletta", "sliema"),
    "CY": ("cyprus", "nicosia", "limassol", "larnaca"),
    "RS": ("serbia", "belgrade", "novi sad"),
    "UA": ("ukraine", "kyiv", "kiev", "lviv", "kharkiv", "dnipro", "odesa"),
    "BA": ("bosnia", "bosnia and herzegovina", "sarajevo"),
    "AL": ("albania", "tirana"),
    "MK": ("north macedonia", "skopje"),
    "ME": ("montenegro", "podgorica"),
    "MD": ("moldova", "chișinău", "chisinau"),
    "XK": ("kosovo", "pristina", "prishtina"),
    "LI": ("liechtenstein", "vaduz"),
    "MC": ("monaco",),
    "AD": ("andorra",),
    "SM": ("san marino",),
    "TR": ("turkey", "türkiye", "turkiye", "istanbul", "ankara", "izmir"),
    "AE": ("united arab emirates", "uae", "abu dhabi", "sharjah", "ajman", "ras al khaimah", "fujairah"),
    # Dubai is its own target (the user wants Dubai, not the rest of the UAE)
    "DXB": ("dubai",),
    "QA": ("qatar", "doha"),
    "SA": ("saudi arabia", "ksa", "riyadh", "jeddah", "dammam", "neom", "khobar"),
    "BH": ("bahrain", "manama"),
    "OM": ("oman", "muscat"),
    "KW": ("kuwait",),
    "JP": ("japan", "tokyo", "osaka", "kyoto", "yokohama", "fukuoka", "nagoya"),
    "KR": ("south korea", "korea", "seoul", "busan", "pangyo", "seongnam", "gyeonggi", "bundang", "incheon", "daejeon", "suwon", "daegu", "gwangju", "ulsan", "yongin", "hwaseong", "gangnam"),
    "TW": ("taiwan", "taipei", "hsinchu", "taichung"),
    "HK": ("hong kong",),
    "AU": ("australia", "sydney", "melbourne", "brisbane", "perth", "adelaide", "canberra"),
    "NZ": ("new zealand", "auckland", "wellington", "christchurch"),
    "SG": ("singapore",),
    "MY": ("malaysia", "kuala lumpur", "penang", "cyberjaya", "johor bahru", "petaling jaya"),
    "CA": ("canada", "toronto", "vancouver", "montreal", "montréal", "ottawa", "calgary", "waterloo", "edmonton",
           "ontario", "british columbia", "quebec", "québec", "alberta"),
    "US": ("united states", "usa", "new york", "san francisco", "seattle", "boston", "austin", "chicago",
           "california", "texas", "washington, dc"),
}
# ISO codes written as the last part of a location ("Berlin, DE", "Remote - NL")
_CODE_TAIL = re.compile(r"(?:^|[,(/|\-–]\s*)([A-Z]{2})\s*\)?\s*$")
_ALIASES = {"UK": "GB", "DEU": "DE", "NLD": "NL", "IRL": "IE", "SGP": "SG", "MYS": "MY", "CAN": "CA", "USA": "US"}


def target_countries() -> set[str]:
    raw = os.getenv("TARGET_COUNTRIES", DEFAULT_TARGETS)
    return {c.strip().upper() for c in raw.split(",") if c.strip()}


def _patterns() -> dict[str, re.Pattern[str]]:
    return {code: re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", re.I)
            for code, words in _COUNTRY_WORDS.items()}


_PATS = _patterns()


def detect_countries(location: str, country_codes: tuple[str, ...] = ()) -> set[str]:
    """Country codes mentioned by a location string (plus any explicit codes the source gave)."""
    found = {_ALIASES.get(c.strip().upper(), c.strip().upper()) for c in country_codes if c and c.strip()}
    text = location or ""
    for code, pattern in _PATS.items():
        if pattern.search(text):
            found.add(code)
    # "Cambridge, MA" / "San Francisco, CA": a US state code decides the country (CA = California, not Canada)
    us_state = re.search(r",\s*(?:MA|NY|CA|WA|TX|IL|NJ|PA|GA|CO|NC|VA|FL|OR|MI|MN|AZ|UT|OH|MD|DC)\b", text)
    if us_state:
        found.add("US")
        found.discard("GB")
        found.discard("CA")
    elif (m := _CODE_TAIL.search(text.strip())) and m.group(1) in _COUNTRY_WORDS:
        found.add(m.group(1))
    if re.search(r",\s*(?:ON|BC|QC|AB)\b", text):
        found.add("CA")
        found.discard("GB")
    return found


def in_target_region(location: str, country_codes: tuple[str, ...] = ()) -> bool:
    """True when the job is in at least one target country (and not only in excluded ones)."""
    found = detect_countries(location, country_codes)
    return bool(found & target_countries())


def primary_country(location: str, country_codes: tuple[str, ...] = ()) -> str:
    found = detect_countries(location, country_codes)
    targets = target_countries()
    for code in ("GB", *sorted(targets - {"GB"})):
        if code in found:
            return code
    return next(iter(found), "")


def only_excluded_countries(location: str, country_codes: tuple[str, ...] = ()) -> bool:
    """The location names countries, and none of them is a target (e.g. "Cambridge, MA")."""
    found = detect_countries(location, country_codes)
    return bool(found) and not (found & target_countries())
