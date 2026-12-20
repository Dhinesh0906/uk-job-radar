"""Live UK job feeds: Adzuna UK, Reed.co.uk (optional key), Jooble, Gradcracker, Bright Network,
Arbeitnow, and 2027 UK grad GitHub repos."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from backend.scrapers.ats import strip_html
from backend.scrapers.community_feeds import (
    clean_apply_url as _clean_apply_url,
    fetch_github_job_lists,
    fetch_kvanta,
    fetch_open_to_juniors,
    fetch_warwick,
)
from backend.scrapers.indexed_leads import fetch_indexed_hiring_leads

_LOG = logging.getLogger(__name__)

ADZUNA_QUERIES = (
    "graduate software engineer",
    "junior software engineer",
    "graduate developer",
    "junior developer",
    "graduate ai engineer",
    "junior ai engineer",
    "applied ai engineer",
    "junior python developer",
    "python developer",
    "graduate data engineer",
    "junior data engineer",
    "junior backend engineer",
    "software engineer",
    "technology graduate programme",
    "graduate scheme technology",
    "associate software engineer",
    "entry level software engineer",
    "junior full stack developer",
    "graduate machine learning engineer",
    "junior machine learning engineer",
    "machine learning engineer graduate",
    "llm engineer",
    "generative ai engineer",
    "graduate data scientist",
    "junior data scientist",
    "junior analytics engineer",
    "graduate cloud engineer",
    "graduate software developer",
    "junior software developer",
    "graduate computer vision engineer",
    "junior computer vision engineer",
    "graduate quantitative developer",
    "junior devops engineer",
    "graduate devops engineer",
    "junior platform engineer",
    "graduate backend developer",
    "junior ai developer",
    "graduate technology analyst",
    "junior test automation engineer",
    "graduate embedded software engineer",
    "junior cloud engineer",
    "graduate research engineer",
    "visa sponsorship graduate software",
)

JOOBLE_QUERIES = (
    "graduate software engineer",
    "junior software engineer",
    "junior software developer",
    "graduate developer",
    "junior python developer",
    "graduate ai engineer",
    "junior ai engineer",
    "junior machine learning engineer",
    "graduate data engineer",
    "junior data engineer",
    "graduate data scientist",
    "technology graduate scheme",
    "graduate software developer",
    "junior devops engineer",
    "graduate computer vision",
    "graduate quantitative developer",
    "junior backend developer",
)

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-GB,en;q=0.9",
}

GRADCRACKER_SEARCH_URL = "https://www.gradcracker.com/search/computing-technology/graduate-jobs"
BRIGHTNETWORK_SEARCH_URLS = (
    "https://www.brightnetwork.co.uk/graduate-jobs/technology/",
    "https://www.brightnetwork.co.uk/graduate-jobs/data-science-analytics/",
)

REED_QUERIES = (
    "graduate software engineer",
    "junior software developer",
    "graduate ai",
    "junior python",
    "graduate data engineer",
    "junior data engineer",
    "junior ai engineer",
    "graduate machine learning",
    "junior backend developer",
    "technology graduate scheme",
)

# Community-maintained new-grad lists whose "Apply" links go straight to the employer's ATS.
SIMPLIFY_NEWGRAD_URL = "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/README.md"
SPEEDYAPPLY_INTL_URL = "https://raw.githubusercontent.com/speedyapply/2026-SWE-College-Jobs/main/NEW_GRAD_INTL.md"
_UK_ROW = re.compile(r"\b(London|UK|United Kingdom|England|Scotland|Wales|Edinburgh|Manchester|Bristol|Cambridge|"
                     r"Oxford|Leeds|Belfast|Glasgow|Reading|Birmingham)\b")


async def fetch_adzuna_uk(client: httpx.AsyncClient, *, max_pages_per_query: int = 4) -> list[dict[str, Any]]:
    app_id = os.getenv("ADZUNA_APP_ID", "").strip()
    app_key = os.getenv("ADZUNA_APP_KEY", "").strip()
    if not app_id or not app_key:
        return []

    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for q in ADZUNA_QUERIES:
        for page in range(1, max_pages_per_query + 1):
            url = f"https://api.adzuna.com/v1/api/jobs/gb/search/{page}"
            try:
                r = await client.get(
                    url,
                    params={
                        "app_id": app_id,
                        "app_key": app_key,
                        "what": q,
                        "results_per_page": 50,
                        "max_days_old": 21,
                        "sort_by": "date",
                    },
                    timeout=18.0,
                )
                if r.status_code != 200:
                    break
                results = r.json().get("results") or []
                if not results:
                    break
                for item in results:
                    jid = str(item.get("id") or "")
                    if jid in seen_ids:
                        continue
                    seen_ids.add(jid)
                    comp = ((item.get("company") or {}).get("display_name") or "").strip()
                    loc = ((item.get("location") or {}).get("display_name") or "United Kingdom").strip()
                    if not comp:
                        continue
                    out.append({
                        "external_id": f"adz_{jid}",
                        "company_id": None,
                        "company_name": comp,
                        "title": strip_html(item.get("title") or ""),
                        "location": loc,
                        "apply_url": item.get("redirect_url") or "",
                        "description": strip_html(item.get("description") or ""),
                        "posted_at": item.get("created") or "",
                        "source": "adzuna_uk",
                        "is_uk_sponsor_company": False,
                        "default_uk_location": True,
                    })
            except Exception:
                break
    return out


async def fetch_reed_uk(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    api_key = os.getenv("REED_API_KEY", "").strip()
    if not api_key:
        return []
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for q in REED_QUERIES:
        try:
            r = await client.get(
                "https://www.reed.co.uk/api/1.0/search",
                params={"keywords": q, "resultsToTake": 50},
                auth=(api_key, ""),
                timeout=18.0,
            )
            if r.status_code != 200:
                continue
            for item in r.json().get("results") or []:
                jid = str(item.get("jobId") or "")
                if jid in seen_ids:
                    continue
                seen_ids.add(jid)
                out.append({
                    "external_id": f"reed_{jid}",
                    "company_id": None,
                    "company_name": (item.get("employerName") or "").strip(),
                    "title": (item.get("jobTitle") or "").strip(),
                    "location": (item.get("locationName") or "United Kingdom").strip(),
                    "apply_url": item.get("jobUrl") or "",
                    "description": strip_html(item.get("jobDescription") or ""),
                    "posted_at": item.get("date") or "",
                    "source": "reed_uk",
                    "is_uk_sponsor_company": False,
                    "default_uk_location": True,
                })
        except Exception:
            continue
    return out


async def fetch_jooble_uk(client: httpx.AsyncClient, *, max_pages_per_query: int = 3) -> list[dict[str, Any]]:
    api_key = os.getenv("JOOBLE_API_KEY", "").strip()
    if not api_key:
        return []
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for q in JOOBLE_QUERIES:
        for page in range(1, max_pages_per_query + 1):
            try:
                r = await client.post(
                    f"https://jooble.org/api/{api_key}",
                    json={"keywords": q, "location": "United Kingdom", "page": str(page)},
                    timeout=20.0,
                )
                if r.status_code != 200:
                    break
                items = r.json().get("jobs") or []
                if not items:
                    break
                for item in items:
                    jid = str(item.get("id") or "")
                    if not jid or jid in seen_ids:
                        continue
                    seen_ids.add(jid)
                    comp = (item.get("company") or "").strip()
                    if not comp:
                        continue
                    out.append({
                        "external_id": f"jooble_{jid}",
                        "company_id": None,
                        "company_name": comp,
                        "title": strip_html(item.get("title") or ""),
                        "location": (item.get("location") or "United Kingdom").strip(),
                        "apply_url": item.get("link") or "",
                        "description": strip_html(item.get("snippet") or ""),
                        "posted_at": item.get("updated") or "",
                        "source": "jooble",
                        "is_uk_sponsor_company": False,
                        "default_uk_location": True,
                    })
            except Exception:
                break
    return out


def _slug_to_company(slug: str) -> str:
    words = [w for w in slug.split("-") if w]
    return " ".join(w.upper() if len(w) <= 3 else w.capitalize() for w in words)


def _labelled_fields(text_parts: list[str]) -> dict[str, str]:
    """Gradcracker cards read 'Deadline | Ongoing | Location | Leeds | ...' -> {label: value}."""
    fields: dict[str, str] = {}
    for i, part in enumerate(text_parts[:-1]):
        if part in ("Deadline", "Salary", "Location", "Degree required", "Starting"):
            fields[part] = text_parts[i + 1]
    return fields


async def fetch_gradcracker(client: httpx.AsyncClient, *, max_pages: int = 12) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        try:
            r = await client.get(GRADCRACKER_SEARCH_URL, params={"page": page}, headers=BROWSER_HEADERS, timeout=25.0)
            if r.status_code != 200:
                break
        except Exception:
            break
        soup = BeautifulSoup(r.text, "lxml")
        new_on_page = 0
        for a in soup.find_all("a", href=True):
            href = a["href"]
            m = re.search(r"/hub/(\d+)/([a-z0-9-]+)/graduate-job/(\d+)/", href)
            title = a.get_text(" ", strip=True)
            if not m or not title or title.lower() == "view job" or m.group(1) == "9000001":
                continue
            if m.group(3) in seen:
                continue
            seen.add(m.group(3))
            new_on_page += 1
            card = a
            for _ in range(4):  # link -> h2 -> title row -> details column holding the labelled fields
                card = card.parent or card
            parts = [p.strip() for p in card.get_text("|", strip=True).split("|") if p.strip()]
            fields = _labelled_fields(parts)
            location = fields.get("Location", "")
            if location.lower() in ("various locations", "various", "nationwide", ""):
                location = "United Kingdom (various)"
            out.append({
                "external_id": f"gc_{m.group(3)}",
                "company_id": None,
                "company_name": _slug_to_company(m.group(2)),
                "title": title,
                "location": location,
                "apply_url": urljoin("https://www.gradcracker.com", href),
                "description": " | ".join(f"{k}: {v}" for k, v in fields.items()),
                "posted_at": "",
                "source": "gradcracker",
                "is_uk_sponsor_company": False,
                "default_uk_location": True,
            })
        if new_on_page == 0:
            break
        await asyncio.sleep(0.4)
    return out


def _parse_brightnetwork_cards(html_text: str, seen: set[str]) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html_text, "lxml")
    out: list[dict[str, Any]] = []
    for a in soup.find_all("a", href=True):
        m = re.match(r"^/graduate-jobs/([a-z0-9-]+)/([a-z0-9-]+)(?:\?|$)", a["href"])
        title = a.get_text(" ", strip=True)
        # Each card links twice (logo + title); only the title link carries text.
        if not m or m.group(2).startswith("in-") or not title:
            continue
        path = f"/graduate-jobs/{m.group(1)}/{m.group(2)}"
        if path in seen:
            continue
        card = a
        parts: list[str] = []
        for _ in range(6):
            if card.parent is None:
                break
            card = card.parent
            parts = [p.strip() for p in card.get_text("|", strip=True).split("|") if p.strip()]
            if title in parts and len(parts) >= parts.index(title) + 3:
                break
        idx = parts.index(title) if title in parts else -1
        after = parts[idx + 1:] if idx >= 0 else []
        seen.add(path)
        out.append({
            "external_id": f"bn_{m.group(1)}_{m.group(2)}",
            "company_id": None,
            "company_name": after[0] if after else _slug_to_company(m.group(1)),
            "title": title,
            "location": after[1] if len(after) > 1 else "",
            "apply_url": f"https://www.brightnetwork.co.uk{path}",
            "description": " | ".join(after[2:5]),
            "posted_at": "",
            "source": "brightnetwork",
            "is_uk_sponsor_company": False,
            "default_uk_location": True,
        })
    return out


async def fetch_brightnetwork(client: httpx.AsyncClient, *, max_city_pages: int = 40) -> list[dict[str, Any]]:
    """Bright Network blocks its search endpoint for scripts, but the sector landing page and its
    per-city sub-pages ("/graduate-jobs/technology/in-bristol/") are plain HTML listings."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for base_url in BRIGHTNETWORK_SEARCH_URLS:
        try:
            r = await client.get(base_url, headers=BROWSER_HEADERS, timeout=25.0)
            if r.status_code != 200:
                continue
        except Exception:
            continue
        out.extend(_parse_brightnetwork_cards(r.text, seen))
        city_paths = sorted(set(re.findall(r'href="(/graduate-jobs/[a-z0-9-]+/in-[a-z0-9-]+/)"', r.text)))
        for path in city_paths[:max_city_pages]:
            try:
                rc = await client.get(f"https://www.brightnetwork.co.uk{path}", headers=BROWSER_HEADERS, timeout=25.0)
                if rc.status_code == 200:
                    out.extend(_parse_brightnetwork_cards(rc.text, seen))
            except Exception:
                pass
            await asyncio.sleep(0.4)
    return out


def parse_simplify_newgrad(markdown: str) -> list[dict[str, Any]]:
    """SimplifyJobs README: HTML table rows; "↳" rows continue the previous company."""
    out: list[dict[str, Any]] = []
    company = ""
    for row in re.findall(r"<tr>(.*?)</tr>", markdown, re.S):
        cells = re.findall(r"<td>(.*?)</td>", row, re.S)
        if len(cells) < 4:
            continue
        name = re.sub(r"^[^\w(]+", "", re.sub(r"<[^>]+>", "", cells[0])).strip()  # drop "🔥 " badges
        if name and name != "↳":
            company = name
        location = re.sub(r"<br\s*/?>", " | ", cells[2])
        location = re.sub(r"<[^>]+>", " ", location).strip()
        if "🔒" in row or not _UK_ROW.search(location):
            continue
        links = re.findall(r'href="(https?://[^"]+)"', cells[3])
        apply = next((l for l in links if "simplify.jobs" not in l), "")
        title = re.sub(r"<[^>]+>", "", cells[1]).strip()
        if not (company and title and apply):
            continue
        out.append({
            "external_id": "",
            "company_id": None,
            "company_name": company,
            "title": title,
            "location": location,
            "apply_url": _clean_apply_url(apply),
            "description": "Listed in SimplifyJobs New-Grad-Positions.",
            "posted_at": "",
            "source": "github_newgrad",
            "is_uk_sponsor_company": False,
            "default_uk_location": False,
        })
    return out


def parse_speedyapply_intl(markdown: str) -> list[dict[str, Any]]:
    """speedyapply NEW_GRAD_INTL.md: | Company | Position | Location | Posting | Age |"""
    out: list[dict[str, Any]] = []
    for line in markdown.splitlines():
        if not line.startswith("|") or line.startswith(("| Company", "|---", "| ---")):
            continue
        cols = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cols) < 4 or not _UK_ROW.search(cols[2]) or "🔒" in line:
            continue
        company = re.sub(r"^[^\w(]+", "", re.sub(r"<[^>]+>", "", cols[0])).strip(" *")
        link = re.search(r'href="(https?://[^"]+)"', cols[3])
        if not (company and cols[1] and link):
            continue
        out.append({
            "external_id": "",
            "company_id": None,
            "company_name": company,
            "title": re.sub(r"<[^>]+>", "", cols[1]).strip(),
            "location": cols[2],
            "apply_url": _clean_apply_url(link.group(1)),
            "description": "Listed in speedyapply new-grad (international) list.",
            "posted_at": "",
            "source": "github_newgrad",
            "is_uk_sponsor_company": False,
            "default_uk_location": False,
        })
    return out


async def fetch_github_newgrad_lists(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for url, parser in ((SIMPLIFY_NEWGRAD_URL, parse_simplify_newgrad), (SPEEDYAPPLY_INTL_URL, parse_speedyapply_intl)):
        try:
            r = await client.get(url, timeout=30.0)
            if r.status_code == 200:
                out.extend(parser(r.text))
        except Exception:
            continue
    return out


async def fetch_arbeitnow_uk(client: httpx.AsyncClient, *, max_pages: int = 10) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        try:
            r = await client.get(f"https://www.arbeitnow.com/api/job-board-api?page={page}", timeout=15.0)
            if r.status_code != 200:
                break
            data = r.json().get("data") or []
            if not data:
                break
            for item in data:
                loc = (item.get("location") or "").strip()
                tags = " ".join(item.get("tags") or []).lower()
                from backend.geo import in_target_region
                if not in_target_region(loc) and "uk" not in loc.lower() and "visa" not in tags:
                    continue
                out.append({
                    "external_id": f"arb_{item.get('slug', '')}",
                    "company_id": None,
                    "company_name": (item.get("company_name") or "").strip(),
                    "title": (item.get("title") or "").strip(),
                    "location": loc or "United Kingdom",
                    "apply_url": item.get("url") or "",
                    "description": strip_html(item.get("description") or ""),
                    "posted_at": str(item.get("created_at") or ""),
                    "source": "arbeitnow",
                    "is_uk_sponsor_company": False,
                    "default_uk_location": False,
                })
        except Exception:
            break
    return out


# Adzuna also runs these countries (target countries it covers); English tech queries work in all of them.
ADZUNA_INTL = {"de": "Germany", "nl": "Netherlands", "fr": "France", "es": "Spain", "it": "Italy", "pl": "Poland",
               "be": "Belgium", "at": "Austria", "ch": "Switzerland", "sg": "Singapore", "ca": "Canada",
               "au": "Australia", "nz": "New Zealand"}
ADZUNA_INTL_QUERIES = (
    "graduate software engineer", "junior software engineer", "junior developer", "junior python developer",
    "graduate data engineer", "junior data scientist", "junior machine learning engineer", "ai engineer",
    "entry level software developer", "junior backend developer",
)


from backend.scrapers.intl_boards import fetch_all_intl_boards  # noqa: E402


async def fetch_adzuna_intl(client: httpx.AsyncClient, *, max_pages_per_query: int = 2) -> list[dict[str, Any]]:
    from backend.geo import target_countries
    app_id = os.getenv("ADZUNA_APP_ID", "").strip()
    app_key = os.getenv("ADZUNA_APP_KEY", "").strip()
    if not app_id or not app_key:
        return []
    wanted = {cc: name for cc, name in ADZUNA_INTL.items() if cc.upper() in target_countries()}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cc, country in wanted.items():
        for q in ADZUNA_INTL_QUERIES:
            for page in range(1, max_pages_per_query + 1):
                try:
                    r = await client.get(f"https://api.adzuna.com/v1/api/jobs/{cc}/search/{page}", params={
                        "app_id": app_id, "app_key": app_key, "what": q, "results_per_page": 50,
                        "max_days_old": 21, "sort_by": "date"}, timeout=18.0)
                    if r.status_code != 200:
                        break
                    results = r.json().get("results") or []
                except Exception:
                    break
                if not results:
                    break
                for item in results:
                    jid = str(item.get("id") or "")
                    comp = ((item.get("company") or {}).get("display_name") or "").strip()
                    if not jid or jid in seen or not comp:
                        continue
                    seen.add(jid)
                    loc = ((item.get("location") or {}).get("display_name") or "").strip()
                    if country.lower() not in loc.lower():
                        loc = f"{loc}, {country}" if loc else country   # so the location filter knows the country
                    out.append({
                        "external_id": f"adz{cc}_{jid}", "company_id": None, "company_name": comp,
                        "title": strip_html(item.get("title") or ""), "location": loc,
                        "apply_url": item.get("redirect_url") or "", "description": strip_html(item.get("description") or ""),
                        "posted_at": item.get("created") or "", "source": f"adzuna_{cc}",
                        "is_uk_sponsor_company": False, "default_uk_location": False,
                    })
    return out


async def fetch_all_uk_feeds() -> tuple[list[dict[str, Any]], dict[str, int]]:
    counts: dict[str, int] = {}
    all_jobs: list[dict[str, Any]] = []
    async with httpx.AsyncClient(headers={"User-Agent": "UKJobRadar/1.0"}, follow_redirects=True) as client:
        fetchers = {
            "adzuna_uk": fetch_adzuna_uk(client),
            "adzuna_intl": fetch_adzuna_intl(client),
            "intl_boards": fetch_all_intl_boards(client),
            "reed_uk": fetch_reed_uk(client),
            "jooble": fetch_jooble_uk(client),
            "gradcracker": fetch_gradcracker(client),
            "brightnetwork": fetch_brightnetwork(client),
            "arbeitnow": fetch_arbeitnow_uk(client),
            "github_job_lists": fetch_github_job_lists(client),
            "github_newgrad": fetch_github_newgrad_lists(client),
            "kvanta_uk": fetch_kvanta(client),
            "warwick_tracker": fetch_warwick(client),
            "open_to_juniors": fetch_open_to_juniors(client),
            "indexed_hiring": fetch_indexed_hiring_leads(client),
        }
        results = await asyncio.gather(*fetchers.values(), return_exceptions=True)
        for name, res in zip(fetchers, results):
            if isinstance(res, Exception):
                _LOG.warning("UK job feed %s unavailable (%s)", name, type(res).__name__)
                counts[name] = -1
                continue
            jobs = res if isinstance(res, list) else []
            if name in ("intl_boards", "adzuna_intl"):
                for job in jobs:
                    counts[job["source"]] = counts.get(job["source"], 0) + 1
            elif name == "indexed_hiring":
                counts.update({source: sum(job["source"] == source for job in jobs)
                               for source in ("instagram", "web_hiring", "web_jobs")})
            else:
                counts[name] = len(jobs)
            all_jobs.extend(jobs)
    return all_jobs, counts
