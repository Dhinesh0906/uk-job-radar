"""Find company job boards by asking each ATS platform directly, no website needed.

Companies House and the sponsor register don't list websites, and guessing domains misses
thousands of firms. Every supported platform instead answers "does board <slug> exist?", so we
try a few slug spellings of each company name on every platform.

A hit only counts when it is clearly the same company: the board's own display name matches
(Greenhouse, Workable, Teamtailor), or the board has at least one UK-located job. That stops a US
"Acme Inc" board being attached to "Acme Ltd" in Leeds.

Weak slugs (the first word alone, or a short/generic core name: "icon" for "Icon Clinical",
"mercury" for "Mercury Digital Assets") are only accepted when the board's display name equals
the company name exactly, because plenty of unrelated firms share a first word and a UK office.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Awaitable, Callable

import httpx

from backend.db import db_session, normalize_company_name, utcnow_iso
from backend.filter_rules import is_uk_location

_LEGAL_SUFFIXES = {"ltd", "limited", "plc", "llp", "inc", "uk", "co", "company", "the"}
_GENERIC_FIRST_TOKENS = {
    "global", "digital", "data", "tech", "smart", "cloud", "united", "british", "london", "first",
    "new", "advanced", "applied", "international", "national", "general", "royal", "open", "next",
    "blue", "green", "red", "black", "white", "north", "south", "east", "west", "city", "bright",
    "prime", "alpha", "pro", "star", "one", "super", "total", "true", "core", "pure", "quantum",
    "integrated", "velocity", "icon", "mercury", "apex", "summit", "vertex", "nexus", "fusion",
    "insight", "infinity", "pioneer", "phoenix", "eagle", "atlas", "matrix", "vision", "concept",
    "premier", "elite", "direct", "express", "connect", "innovate", "creative", "dynamic", "strategic",
}

# Words a registered name adds around the brand ("Snowflake Computing", "Plaid Financial",
# "Trainline.com"): a board named just the brand still means the same company.
_DESCRIPTOR_WORDS = {
    # Only words that never distinguish one business from another: "Genesis Communications" is
    # not the "Genesis" on Ashby, but "Snowflake Computing" is "Snowflake".
    "computing", "online", "enterprises", "enterprise", "international", "global", "europe", "european",
    "emea", "com", "io", "ai", "labs", "lab", "technology", "technologies", "tech", "software", "systems",
    "solutions", "services", "group", "holdings", "platform", "platforms", "expansion", "financial", "bank",
    "u", "k", "uk", "gb", "co",
}


def _load_dictionary() -> frozenset[str]:
    try:
        with open("/usr/share/dict/words", encoding="utf-8", errors="ignore") as f:
            return frozenset(w.strip().lower() for w in f if w.strip())
    except OSError:
        return frozenset()


_DICTIONARY = _load_dictionary()

PROBE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36",
    "Accept": "application/json, */*",
}


def slug_candidates(name: str, domain: str = "") -> list[tuple[str, bool]]:
    """Slug spellings to try, each flagged strong (full name / own website) or weak (needs exact name match)."""
    raw = (name or "").lower().replace("&", " and ")
    raw = re.sub(r"\([^)]*\)", " ", raw)
    tokens = [t for t in re.sub(r"[^a-z0-9\s]", " ", raw).split() if t and t not in _LEGAL_SUFFIXES]
    if not tokens:
        return []
    full_strong = len("".join(tokens)) >= 5 and not (len(tokens) == 1 and tokens[0] in _GENERIC_FIRST_TOKENS)
    cands: list[tuple[str, bool]] = []
    # The company's own domain label ("monzo" from monzo.com) identifies it far better than its name.
    host = re.sub(r"^https?://", "", (domain or "").lower()).split("/")[0].removeprefix("www.")
    label = host.split(".")[0] if host else ""
    if len(label) >= 3:
        cands.append((label, True))
    cands.append(("".join(tokens), full_strong))
    if len(tokens) > 1:
        cands.append(("-".join(tokens), full_strong))
    core = normalize_company_name(name).split()
    if core and core != tokens:
        core_slug = "".join(core)
        core_strong = len(core_slug) >= 5 and not (len(core) == 1 and core[0] in _GENERIC_FIRST_TOKENS)
        cands.append((core_slug, core_strong))
    if len(tokens) > 1 and len(tokens[0]) >= 4 and tokens[0] not in _GENERIC_FIRST_TOKENS:
        # An invented brand word ("trainline", "metaview") is distinctive; a dictionary word isn't.
        distinctive = len(tokens[0]) >= 5 and bool(_DICTIONARY) and tokens[0] not in _DICTIONARY
        cands.append((tokens[0], distinctive))
    out: list[tuple[str, bool]] = []
    for slug, strong in cands:
        if 3 <= len(slug) <= 40 and slug not in [o[0] for o in out]:
            out.append((slug, strong))
    return out[:5]


def _names_match(company_name: str, board_name: str, *, exact: bool = False) -> bool:
    a, b = normalize_company_name(company_name), normalize_company_name(board_name)
    if not a or not b:
        return False
    if a == b or a.replace(" ", "") == b.replace(" ", ""):
        return True
    a_tok, b_tok = a.split(), b.split()
    if len(a_tok) > len(b_tok) and a_tok[: len(b_tok)] == b_tok and set(a_tok[len(b_tok):]) <= _DESCRIPTOR_WORDS:
        return True
    return not exact and min(len(a), len(b)) >= 5 and (a in b or b in a)


def _any_uk(locations: list[str]) -> bool:
    return any(loc and is_uk_location(loc) for loc in locations)


# Each checker returns True (board exists and belongs to this company), or False.
# strict=True (weak slug): only an exact display-name match counts; platforms without a
# display name can't confirm identity, so they return False.
Checker = Callable[[httpx.AsyncClient, str, str, bool], Awaitable[bool]]


async def _greenhouse(client: httpx.AsyncClient, slug: str, name: str, strict: bool = False) -> bool:
    r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
    if r.status_code != 200:
        return False
    if _names_match(name, r.json().get("name") or "", exact=strict):
        return True
    if strict:
        return False
    jr = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    return jr.status_code == 200 and _any_uk([(j.get("location") or {}).get("name", "") for j in jr.json().get("jobs", [])])


async def _workable(client: httpx.AsyncClient, slug: str, name: str, strict: bool = False) -> bool:
    r = await client.get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
    if r.status_code != 200:
        return False
    data = r.json()
    if _names_match(name, data.get("name") or "", exact=strict):
        return True
    return not strict and _any_uk([", ".join(x for x in (j.get("city"), j.get("country")) if x) for j in data.get("jobs", [])])


async def _lever(client: httpx.AsyncClient, slug: str, name: str, strict: bool = False) -> bool:
    if strict:
        return False
    r = await client.get(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if r.status_code != 200 or not isinstance(r.json(), list):
        return False
    return _any_uk([(j.get("categories") or {}).get("location", "") for j in r.json()])


async def _ashby(client: httpx.AsyncClient, slug: str, name: str, strict: bool = False) -> bool:
    r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    if r.status_code != 200:
        return False
    if strict:
        # The API has no company name, but the hosted board page is titled "<Company> Jobs".
        page = await client.get(f"https://jobs.ashbyhq.com/{slug}")
        m = re.search(r"<title>([^<]*?)\s+Jobs</title>", page.text) if page.status_code == 200 else None
        return bool(m) and _names_match(name, m.group(1), exact=True)
    return _any_uk([j.get("location") or "" for j in r.json().get("jobs", [])])


async def _smartrecruiters(client: httpx.AsyncClient, slug: str, name: str, strict: bool = False) -> bool:
    if strict:
        return False
    # Answers 200 for any slug, so require real postings.
    r = await client.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings", params={"limit": 100})
    if r.status_code != 200 or not int(r.json().get("totalFound") or 0):
        return False
    return _any_uk([
        ", ".join(x for x in ((j.get("location") or {}).get("city"), (j.get("location") or {}).get("country")) if x)
        for j in r.json().get("content", [])
    ])


async def _recruitee(client: httpx.AsyncClient, slug: str, name: str, strict: bool = False) -> bool:
    if strict:
        return False
    r = await client.get(f"https://{slug}.recruitee.com/api/offers/")
    if r.status_code != 200:
        return False
    return _any_uk([o.get("location") or o.get("country") or "" for o in r.json().get("offers", [])])


async def _bamboohr(client: httpx.AsyncClient, slug: str, name: str, strict: bool = False) -> bool:
    if strict:
        return False
    # Unknown subdomains redirect to bamboohr.com instead of returning 404.
    r = await client.get(f"https://{slug}.bamboohr.com/careers/list")
    if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
        return False
    return _any_uk([
        ", ".join(x for x in ((j.get("location") or {}).get("city"), (j.get("location") or {}).get("state"), (j.get("location") or {}).get("country")) if x)
        for j in r.json().get("result", [])
    ])


async def _pinpoint(client: httpx.AsyncClient, slug: str, name: str, strict: bool = False) -> bool:
    if strict:
        return False
    r = await client.get(f"https://{slug}.pinpointhq.com/postings.json")
    if r.status_code != 200:
        return False
    return _any_uk([(j.get("location") or {}).get("name", "") for j in r.json().get("data", [])])


async def _teamtailor(client: httpx.AsyncClient, slug: str, name: str, strict: bool = False) -> bool:
    r = await client.get(f"https://{slug}.teamtailor.com/jobs.rss")
    if r.status_code != 200 or "<rss" not in r.text[:500]:
        return False
    title = re.search(r"<channel>\s*<title>([^<]*)</title>", r.text)
    if title and _names_match(name, title.group(1), exact=strict):
        return True
    return not strict and _any_uk(re.findall(r"<tt:country>([^<]*)</tt:country>", r.text) + re.findall(r"<tt:city>([^<]*)</tt:city>", r.text))


async def _breezy(client: httpx.AsyncClient, slug: str, name: str, strict: bool = False) -> bool:
    if strict:
        return False
    r = await client.get(f"https://{slug}.breezy.hr/json")
    if r.status_code != 200 or not isinstance(r.json(), list):
        return False
    locs = []
    for j in r.json():
        loc = j.get("location") or {}
        country = loc.get("country") or {}
        locs.append(", ".join(x for x in (loc.get("city"), country.get("name") if isinstance(country, dict) else country) if x))
    return _any_uk(locs)


# (ats_type, checker, slug stored for the fetcher)
PLATFORMS: list[tuple[str, Checker, Callable[[str], str]]] = [
    ("greenhouse", _greenhouse, lambda s: s),
    ("ashby", _ashby, lambda s: s),
    ("lever", _lever, lambda s: s),
    ("workable", _workable, lambda s: s),
    ("smartrecruiters", _smartrecruiters, lambda s: s),
    ("teamtailor", _teamtailor, lambda s: f"{s}.teamtailor.com"),
    ("recruitee", _recruitee, lambda s: s),
    ("bamboohr", _bamboohr, lambda s: s),
    ("pinpoint", _pinpoint, lambda s: s),
    ("breezy", _breezy, lambda s: s),
]


async def _probe_company(client: httpx.AsyncClient, comp: dict[str, Any], sems: dict[str, asyncio.Semaphore]) -> dict[str, str] | None:
    for slug, strong in slug_candidates(comp["name"], comp.get("domain") or ""):
        for ats_type, checker, store in PLATFORMS:
            async with sems[ats_type]:
                try:
                    if await checker(client, slug, comp["name"], not strong):
                        return {"ats_type": ats_type, "ats_slug": store(slug)}
                except Exception:
                    continue
    return None


async def run_slug_probe(*, batch_size: int = 2000, per_platform_concurrency: int = 10, sponsors_only: bool = True) -> dict[str, int]:
    """Probe the next batch of companies without a known job board; returns hit counts per platform."""
    with db_session() as conn:
        rows = conn.execute(
            f"""
            SELECT id, name, domain, is_uk_sponsor FROM companies
            WHERE slug_probed_at IS NULL
              AND ats_type IN ('unknown', 'custom', '')
              {"AND (is_uk_sponsor = 1 OR company_number IS NULL OR sponsor_country != '')" if sponsors_only else ""}
            ORDER BY company_number IS NULL DESC, is_uk_sponsor DESC, sponsor_country != '' DESC, id DESC
            LIMIT ?
            """,
            (batch_size,),
        ).fetchall()
    targets = [dict(r) for r in rows]
    if not targets:
        return {"processed": 0, "found": 0}

    sems = {p[0]: asyncio.Semaphore(per_platform_concurrency) for p in PLATFORMS}
    results: list[tuple[int, dict[str, str] | None]] = []
    company_sem = asyncio.Semaphore(per_platform_concurrency * 4)
    async with httpx.AsyncClient(headers=PROBE_HEADERS, timeout=10.0, follow_redirects=False) as client:
        async def _worker(comp: dict[str, Any]) -> None:
            async with company_sem:
                results.append((comp["id"], await _probe_company(client, comp, sems)))

        await asyncio.gather(*(_worker(c) for c in targets))

    now = utcnow_iso()
    stats: dict[str, int] = {"processed": len(results), "found": 0}
    with db_session() as conn:
        for cid, hit in results:
            if hit:
                stats["found"] += 1
                stats[hit["ats_type"]] = stats.get(hit["ats_type"], 0) + 1
                conn.execute(
                    """
                    UPDATE companies SET ats_type = ?, ats_slug = ?, discover_status = 'ats_found',
                        priority_tier = 1, slug_probed_at = ?
                    WHERE id = ?
                    """,
                    (hit["ats_type"], hit["ats_slug"], now, cid),
                )
            else:
                conn.execute("UPDATE companies SET slug_probed_at = ? WHERE id = ?", (now, cid))
    return stats
