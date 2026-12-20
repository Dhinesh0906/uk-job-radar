"""Job boards for the countries beyond the UK (TARGET_COUNTRIES): Japan (TokyoDev, Japan Dev), relocation /
visa-sponsorship boards (Relocate.me, Landing.jobs), Singapore's official portal (MyCareersFuture), Canada's
official Job Bank, and Berlin Startup Jobs. Each returns feed items in the common shape; the role and location
filters, de-duplication and link resolution downstream are the same as for the UK feeds."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

_LOG = logging.getLogger("uk_radar.intl_boards")
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/131 Safari/537.36", "Accept-Language": "en-GB,en;q=0.9"}
TECH_QUERIES = ("junior software engineer", "graduate software engineer", "junior developer", "software engineer",
                "junior data engineer", "machine learning engineer", "ai engineer", "python developer")


def _item(source: str, ext: str, company: str, title: str, location: str, url: str, description: str = "",
          posted: str = "") -> dict[str, Any]:
    return {"external_id": f"{source}_{ext}", "company_id": None, "company_name": company.strip(),
            "title": re.sub(r"\s+", " ", title).strip(), "location": location.strip(), "apply_url": url,
            "description": description, "posted_at": posted, "source": source,
            "is_uk_sponsor_company": False, "default_uk_location": False}


def _slug_name(slug: str) -> str:
    return " ".join(w.capitalize() for w in re.split(r"[-_]", slug) if w)


async def fetch_tokyodev(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    r = await client.get("https://www.tokyodev.com/jobs", timeout=25)
    soup = BeautifulSoup(r.text, "lxml")
    out, seen = [], set()
    for a in soup.select('a[href^="/companies/"]'):
        m = re.match(r"^/companies/([^/]+)/jobs/([^/?#]+)", a["href"])
        title = a.get_text(" ", strip=True)
        if not m or not title or a["href"] in seen:
            continue
        seen.add(a["href"])
        out.append(_item("tokyodev", m.group(2), _slug_name(m.group(1)), title, "Tokyo, Japan",
                         urljoin("https://www.tokyodev.com", a["href"])))
    return out


async def fetch_japandev(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    r = await client.get("https://japan-dev.com/jobs", timeout=25)
    soup = BeautifulSoup(r.text, "lxml")
    out, seen = [], set()
    for a in soup.select('a[href^="/jobs/"]'):
        m = re.match(r"^/jobs/([^/]+)/([^/?#]+)", a["href"])
        title = a.get_text(" ", strip=True)
        if not m or not title or a["href"] in seen:
            continue
        seen.add(a["href"])
        out.append(_item("japandev", m.group(2), _slug_name(m.group(1)), title, "Tokyo, Japan",
                         urljoin("https://japan-dev.com", a["href"])))
    return out


async def fetch_relocate_me(client: httpx.AsyncClient, *, pages: int = 30) -> list[dict[str, Any]]:
    """Relocate.me lists only jobs that come with relocation support. Paths: /country/city/company/slug-id."""
    out, seen = [], set()
    for page in range(1, pages + 1):
        try:
            r = await client.get("https://relocate.me/search", params={"page": page}, timeout=25)
        except httpx.HTTPError:
            break
        soup = BeautifulSoup(r.text, "lxml")
        found = 0
        for a in soup.select("a[href]"):
            href = a["href"].replace("https://relocate.me", "")
            m = re.match(r"^/([a-z-]+)/([a-z-]+)/([a-z0-9-]+)/([a-z0-9-]+-\d+)$", href)
            if not m or m.group(1) == "remote" or href in seen:
                continue
            seen.add(href)
            found += 1
            country, city = (w.replace("-", " ").title() for w in m.group(1, 2))
            title = re.sub(r"\s+in\s+[^,]+$", "", a.get_text(" ", strip=True))
            out.append(_item("relocate_me", m.group(4), _slug_name(m.group(3)), title, f"{city}, {country}",
                             "https://relocate.me" + href, "Relocation support offered (Relocate.me listing)."))
        if not found:
            break
        await asyncio.sleep(0.4)
    return out


async def fetch_landing_jobs(client: httpx.AsyncClient, *, max_items: int = 1500) -> list[dict[str, Any]]:
    out, offset = [], 0
    while offset < max_items:
        r = await client.get("https://landing.jobs/api/v1/jobs", params={"offset": offset, "limit": 50}, timeout=25)
        rows = r.json() if r.status_code == 200 else []
        if not rows:
            break
        for j in rows:
            locs = j.get("locations") or []
            loc = ", ".join(filter(None, [(locs[0].get("city") if locs else ""), (locs[0].get("country_name") or
                                          locs[0].get("country_code") if locs else "")])) or ("Remote" if j.get("remote") else "")
            company = re.sub(r"^https?://landing\.jobs/at/([^/]+)/.*$", r"\1", j.get("url") or "")
            desc = BeautifulSoup((j.get("role_description") or "") + (j.get("main_requirements") or ""), "lxml").get_text(" ", strip=True)
            if j.get("relocation_paid"):
                desc = "Relocation paid. " + desc
            out.append(_item("landing_jobs", str(j.get("id")), _slug_name(company), j.get("title") or "", loc,
                             j.get("url") or "", desc[:6000], j.get("published_at") or ""))
        offset += len(rows)
        if len(rows) < 50:
            break
    return out


async def fetch_mycareersfuture(client: httpx.AsyncClient, *, pages: int = 6) -> list[dict[str, Any]]:
    """Singapore's official job portal (public JSON API)."""
    out, seen = [], set()
    for q in TECH_QUERIES:
        for page in range(pages):
            try:
                r = await client.get("https://api.mycareersfuture.gov.sg/v2/jobs",
                                     params={"search": q, "limit": 100, "page": page}, timeout=25)
                rows = r.json().get("results") or []
            except Exception:
                break
            for j in rows:
                if j.get("uuid") in seen:
                    continue
                seen.add(j.get("uuid"))
                years = j.get("minimumYearsExperience") or 0
                if isinstance(years, (int, float)) and years > 2:
                    continue   # the posting itself asks for 3+ years
                company = ((j.get("postedCompany") or {}).get("name") or "").title()
                desc = BeautifulSoup(j.get("description") or "", "lxml").get_text(" ", strip=True)
                out.append(_item("mycareersfuture", j.get("uuid", ""), company, j.get("title") or "", "Singapore",
                                 (j.get("metadata") or {}).get("jobDetailsUrl") or "", desc[:6000],
                                 (j.get("metadata") or {}).get("newPostingDate") or ""))
            if len(rows) < 100:
                break
    return out


async def fetch_jobbank_canada(client: httpx.AsyncClient, *, pages: int = 6) -> list[dict[str, Any]]:
    """Canada's official Job Bank search results (title, employer, city, province)."""
    out, seen = [], set()
    for q in ("junior software developer", "software developer", "software engineer", "data engineer",
              "machine learning engineer", "web developer"):
        for page in range(1, pages + 1):
            try:
                r = await client.get("https://www.jobbank.gc.ca/jobsearch/jobsearch",
                                     params={"searchstring": q, "sort": "D", "page": page}, timeout=25)
            except httpx.HTTPError:
                break
            soup = BeautifulSoup(r.text, "lxml")
            cards = soup.select("article")
            for card in cards:
                a = card.select_one('a[href*="/jobsearch/jobposting/"]')
                if not a:
                    continue
                jid = re.search(r"jobposting/(\d+)", a["href"])
                if not jid or jid.group(1) in seen:
                    continue
                seen.add(jid.group(1))
                title = (card.select_one(".noctitle") or a).get_text(" ", strip=True)
                title = re.sub(r"^(New|Verified)\s+", "", title)
                company = (card.select_one(".business") or BeautifulSoup("", "lxml")).get_text(" ", strip=True)
                loc = (card.select_one(".location") or BeautifulSoup("", "lxml")).get_text(" ", strip=True)
                loc = re.sub(r"^Location\s*", "", loc)
                salary = (card.select_one(".salary") or BeautifulSoup("", "lxml")).get_text(" ", strip=True)
                out.append(_item("jobbank_ca", jid.group(1), company or "Employer", title, f"{loc}, Canada",
                                 f"https://www.jobbank.gc.ca/jobsearch/jobposting/{jid.group(1)}", salary))
            if not cards:
                break
    return out


async def fetch_berlinstartupjobs(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    out = []
    for feed in ("https://berlinstartupjobs.com/engineering/feed/", "https://berlinstartupjobs.com/feed/"):
        try:
            r = await client.get(feed, timeout=25)
        except httpx.HTTPError:
            continue
        soup = BeautifulSoup(r.text, "xml")
        for it in soup.select("item"):
            raw = (it.title.get_text() if it.title else "")
            title, _, company = raw.partition("//")
            link = it.link.get_text() if it.link else ""
            desc = BeautifulSoup(it.description.get_text() if it.description else "", "lxml").get_text(" ", strip=True)
            out.append(_item("berlinstartupjobs", link.rstrip("/").rsplit("/", 1)[-1], company or "Berlin startup",
                             title, "Berlin, Germany", link, desc[:4000]))
        if out:
            break
    return out


_YC_CITIES = {
    "london": "London, United Kingdom", "manchester": "Manchester, United Kingdom", "edinburgh": "Edinburgh, United Kingdom",
    "cambridge-uk": "Cambridge, United Kingdom", "dublin": "Dublin, Ireland", "berlin": "Berlin, Germany",
    "munich": "Munich, Germany", "hamburg": "Hamburg, Germany", "amsterdam": "Amsterdam, Netherlands",
    "paris": "Paris, France", "barcelona": "Barcelona, Spain", "madrid": "Madrid, Spain", "lisbon": "Lisbon, Portugal",
    "stockholm": "Stockholm, Sweden", "copenhagen": "Copenhagen, Denmark", "helsinki": "Helsinki, Finland",
    "oslo": "Oslo, Norway", "zurich": "Zurich, Switzerland", "warsaw": "Warsaw, Poland", "prague": "Prague, Czech Republic",
    "milan": "Milan, Italy", "vienna": "Vienna, Austria", "toronto": "Toronto, Canada", "vancouver": "Vancouver, Canada",
    "montreal": "Montreal, Canada", "singapore": "Singapore", "kuala-lumpur": "Kuala Lumpur, Malaysia",
    "sydney": "Sydney, Australia", "melbourne": "Melbourne, Australia", "auckland": "Auckland, New Zealand",
    "tokyo": "Tokyo, Japan", "seoul": "Seoul, South Korea", "dubai": "Dubai",
}


async def fetch_yc_jobs(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    """Y Combinator startups' jobs (ycombinator.com/jobs), one city page per target city."""
    out, seen = [], set()
    for slug, location in _YC_CITIES.items():
        try:
            r = await client.get(f"https://www.ycombinator.com/jobs/location/{slug}", timeout=25)
        except httpx.HTTPError:
            continue
        if r.status_code != 200:
            continue
        for href, inner in re.findall(r'<a[^>]+href="(/companies/[^/"]+/jobs/[^"]+)"[^>]*>(.*?)</a>', r.text, re.S):
            title = re.sub(r"<[^>]+>", " ", inner)
            m = re.match(r"^/companies/([^/]+)/jobs/([^/?#]+)", href)
            if not m or not title.strip() or href in seen:
                continue
            seen.add(href)
            out.append(_item("yc_jobs", m.group(2), _slug_name(m.group(1)), title, location,
                             "https://www.ycombinator.com" + href, "Y Combinator-backed startup."))
        await asyncio.sleep(0.3)
    return out


_KR_PLACES = {"서울": "Seoul", "경기": "Gyeonggi", "인천": "Incheon", "부산": "Busan", "대전": "Daejeon", "대구": "Daegu",
              "광주": "Gwangju", "울산": "Ulsan", "세종": "Sejong", "강원": "Gangwon", "충북": "Chungbuk", "충남": "Chungnam",
              "전북": "Jeonbuk", "전남": "Jeonnam", "경북": "Gyeongbuk", "경남": "Gyeongnam", "제주": "Jeju"}


async def fetch_wanted_kr(client: httpx.AsyncClient, *, max_items: int = 3000) -> list[dict[str, Any]]:
    """Wanted (wanted.co.kr), Korea's main tech job platform: developer jobs, kept only when the title is
    written in English (a strong sign the role works in English; the candidate doesn't speak Korean)."""
    headers = {**HEADERS, "Accept": "application/json", "Referer": "https://www.wanted.co.kr/wdlist/518"}
    out, offset = [], 0
    while offset < max_items:
        try:
            r = await client.get("https://www.wanted.co.kr/api/v4/jobs", headers=headers, timeout=25,
                                 params={"country": "kr", "tag_type_ids": 518, "job_sort": "job.latest_order",
                                         "locations": "all", "years": -1, "limit": 100, "offset": offset})
        except httpx.HTTPError:
            break
        if r.status_code != 200:
            break
        rows = r.json().get("data") or []
        for j in rows:
            title = j.get("position") or ""
            if not re.fullmatch(r"[\x00-\x7f–—’]+", title):
                continue
            company = (j.get("company") or {}).get("name") or ""
            english = re.search(r"\(([A-Za-z0-9 .&,'-]+)\)", company)   # "에스에이피(SAP)" -> "SAP"
            if english:
                company = english.group(1)
            place = _KR_PLACES.get(((j.get("address") or {}).get("location") or "").strip(), "Seoul")
            out.append(_item("wanted_kr", str(j.get("id")), company, title, f"{place}, South Korea",
                             f"https://www.wanted.co.kr/wd/{j.get('id')}"))
        offset += len(rows)
        if len(rows) < 100:
            break
        await asyncio.sleep(0.5)
    return out


FETCHERS = {
    "tokyodev": fetch_tokyodev, "japandev": fetch_japandev, "relocate_me": fetch_relocate_me,
    "landing_jobs": fetch_landing_jobs, "mycareersfuture": fetch_mycareersfuture,
    "jobbank_ca": fetch_jobbank_canada, "berlinstartupjobs": fetch_berlinstartupjobs, "yc_jobs": fetch_yc_jobs,
    "wanted_kr": fetch_wanted_kr,
}
SOURCES = tuple(FETCHERS)
DOMAINS = ("tokyodev.com", "japan-dev.com", "relocate.me", "landing.jobs", "mycareersfuture.gov.sg",
           "jobbank.gc.ca", "berlinstartupjobs.com", "ycombinator.com", "wanted.co.kr")


async def fetch_all_intl_boards(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    results = await asyncio.gather(*(f(client) for f in FETCHERS.values()), return_exceptions=True)
    jobs: list[dict[str, Any]] = []
    for name, res in zip(FETCHERS, results):
        if isinstance(res, Exception):
            _LOG.warning("International board %s unavailable (%s)", name, type(res).__name__)
            continue
        jobs += res
    return jobs
