"""Async direct scrapers for Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Teamtailor,
BambooHR, Pinpoint, Recruitee, Personio, Breezy, and Rippling public job boards."""

from __future__ import annotations

import asyncio
import html
import re
import xml.etree.ElementTree as ET
from typing import Any

import httpx
from bs4 import BeautifulSoup

from backend.filter_rules import classify_role_cluster

DEFAULT_HEADERS = {
    "User-Agent": "UKJobRadar/1.0 (+local-personal-search)",
    "Accept": "application/json",
}


class BoardGone(Exception):
    """The company's board no longer exists on this platform (it moved ATS or closed it)."""


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = html.unescape(raw)
    if "<" in text:
        soup = BeautifulSoup(text, "lxml")
        text = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


async def _fetch_greenhouse(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    slug = company["ats_slug"]
    r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true", timeout=15.0)
    if r.status_code in (404, 410):
        raise BoardGone(slug)
    r.raise_for_status()
    jobs = []
    items = r.json()["jobs"]
    if not isinstance(items, list):
        raise ValueError("Greenhouse did not return a job list")
    # Hard requirements ("We can only hire U.K. citizens") sometimes live only in the application
    # form, so pull question labels for the few postings that could actually match.
    question_text: dict[str, str] = {}

    async def _questions(job_id: str) -> None:
        try:
            q = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}?questions=true", timeout=15.0)
            if q.status_code == 200:
                question_text[job_id] = " ".join(x.get("label") or "" for x in q.json().get("questions", []))
        except Exception:
            pass

    candidates = [str(i.get("id")) for i in items if classify_role_cluster(i.get("title") or "")[0]]
    await asyncio.gather(*(_questions(jid) for jid in candidates[:25]))
    for item in items:
        loc = (item.get("location") or {}).get("name", "")
        jobs.append({
            "external_id": f"gh_{item.get('id', '')}",
            "company_id": company["id"],
            "company_name": company["name"],
            "title": (item.get("title") or "").strip(),
            "location": loc.strip(),
            "apply_url": item.get("absolute_url") or "",
            "description": " ".join(
                x for x in (strip_html(item.get("content") or ""), question_text.get(str(item.get("id")), "")) if x
            ),
            "posted_at": item.get("first_published") or "",
            "source": "greenhouse",
            "is_uk_sponsor_company": bool(company.get("is_uk_sponsor")),
            "default_uk_location": False,
        })
    return jobs


async def _fetch_lever(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    slug = company["ats_slug"]
    r = await client.get(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=15.0)
    if r.status_code == 404:  # EU-hosted Lever accounts use a separate API host
        r = await client.get(f"https://api.eu.lever.co/v0/postings/{slug}?mode=json", timeout=15.0)
    if r.status_code in (404, 410):
        raise BoardGone(slug)
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        raise ValueError("Lever did not return a job list")
    jobs = []
    for item in data:
        cats = item.get("categories") or {}
        locations = cats.get("allLocations") or []
        loc = " | ".join(locations) or cats.get("location") or ""
        if item.get("country") and len(locations) <= 1:
            loc = ", ".join(filter(None, (loc, item["country"])))
        jobs.append({
            "external_id": f"lv_{item.get('id', '')}",
            "company_id": company["id"],
            "company_name": company["name"],
            "title": (item.get("text") or "").strip(),
            "location": (loc or "").strip(),
            "apply_url": item.get("hostedUrl") or item.get("applyUrl") or "",
            "description": strip_html(item.get("descriptionPlain") or item.get("description") or ""),
            "posted_at": "",
            "source": "lever",
            "is_uk_sponsor_company": bool(company.get("is_uk_sponsor")),
            "default_uk_location": False,
        })
    return jobs


async def _fetch_ashby(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    slug = company["ats_slug"]
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    r = await client.get(url, timeout=15.0)
    r.raise_for_status()
    jobs = []
    items = r.json()["jobs"]
    if not isinstance(items, list):
        raise ValueError("Ashby did not return a job list")
    for item in items:
        loc = item.get("location") or ""
        if not loc and item.get("address"):
            postal = item["address"].get("postalAddress") or {}
            loc = ", ".join(x for x in (postal.get("addressLocality"), postal.get("addressCountry")) if x)
        addr = ((item.get("address") or {}).get("postalAddress") or {}).get("addressCountry")
        primary = ", ".join(filter(None, (loc, addr))) if addr and addr.lower() not in loc.lower() else loc
        loc = " | ".join(filter(None, [primary] + [entry.get("location") for entry in item.get("secondaryLocations") or []]))
        jobs.append({
            "external_id": f"ab_{item.get('id', '')}",
            "company_id": company["id"],
            "company_name": company["name"],
            "title": (item.get("title") or "").strip(),
            "location": loc.strip(),
            "apply_url": item.get("jobUrl") or item.get("applyUrl") or "",
            "description": strip_html(item.get("descriptionPlain") or item.get("descriptionHtml") or ""),
            "posted_at": item.get("publishedAt") or "",
            "source": "ashby",
            "is_uk_sponsor_company": bool(company.get("is_uk_sponsor")),
            "default_uk_location": False,
        })
    return jobs


async def _fetch_smartrecruiters(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    slug = company["ats_slug"]
    content: list[dict[str, Any]] = []
    for offset in range(0, 1000, 100):
        r = await client.get(
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
            params={"limit": 100, "offset": offset},
            timeout=15.0,
        )
        if r.status_code != 200:
            break
        data = r.json()
        page = data.get("content", [])
        content.extend(page)
        if len(page) < 100 or offset + 100 >= int(data.get("totalFound") or 0):
            break
    jobs = []
    for item in content:
        loc_obj = item.get("location") or {}
        loc = ", ".join(x for x in (loc_obj.get("city"), loc_obj.get("country")) if x)
        posting_id = item.get("id") or ""
        jobs.append({
            "external_id": f"sr_{posting_id}",
            "company_id": company["id"],
            "company_name": company["name"],
            "title": (item.get("name") or "").strip(),
            "location": loc.strip(),
            "apply_url": f"https://jobs.smartrecruiters.com/{slug}/{posting_id}",
            "description": "",
            "posted_at": item.get("releasedDate") or "",
            "source": "smartrecruiters",
            "is_uk_sponsor_company": bool(company.get("is_uk_sponsor")),
            "default_uk_location": False,
        })
    return jobs


async def _fetch_workable(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    slug = company["ats_slug"]
    url = f"https://apply.workable.com/api/v3/accounts/{slug}/jobs"
    results: list[dict[str, Any]] = []
    token = ""
    for _ in range(10):
        body: dict[str, Any] = {"query": "", "location": [], "department": [], "worktype": []}
        if token:
            body["token"] = token
        r = await client.post(url, json=body, timeout=15.0)
        if r.status_code != 200:
            break
        data = r.json()
        results.extend(data.get("results", []))
        token = data.get("nextPage") or ""
        if not token:
            break
    jobs = []
    for item in results:
        loc_obj = item.get("location") or {}
        loc = ", ".join(x for x in (loc_obj.get("city"), loc_obj.get("country")) if x)
        shortcode = item.get("shortcode") or ""
        jobs.append({
            "external_id": f"wk_{shortcode}",
            "company_id": company["id"],
            "company_name": company["name"],
            "title": (item.get("title") or "").strip(),
            "location": loc.strip(),
            "apply_url": item.get("url") or f"https://apply.workable.com/{slug}/j/{shortcode}/",
            "description": "",
            "posted_at": item.get("published") or "",
            "source": "workable",
            "is_uk_sponsor_company": bool(company.get("is_uk_sponsor")),
            "default_uk_location": False,
        })
    return jobs


def _job(company: dict[str, Any], source: str, ext_id: str, title: str, location: str, url: str,
         description: str = "", posted_at: str = "") -> dict[str, Any]:
    return {
        "external_id": f"{source}_{ext_id}",
        "company_id": company["id"],
        "company_name": company["name"],
        "title": (title or "").strip(),
        "location": (location or "").strip(),
        "apply_url": url or "",
        "description": description,
        "posted_at": posted_at or "",
        "source": source,
        "is_uk_sponsor_company": bool(company.get("is_uk_sponsor")),
        "default_uk_location": False,
    }


async def _fetch_teamtailor(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    # ats_slug holds the career-site host (e.g. "acme.teamtailor.com" or a custom "careers.acme.co.uk")
    host = company["ats_slug"]
    r = await client.get(f"https://{host}/jobs.rss", timeout=15.0, headers={"Accept": "application/rss+xml"})
    if r.status_code != 200 or "<rss" not in r.text[:500]:
        return []
    ns = {"tt": "https://teamtailor.com/locations"}
    root = ET.fromstring(r.content)
    jobs = []
    for item in root.iter("item"):
        locs = []
        for loc in item.findall(".//tt:location", ns):
            parts = [loc.findtext("tt:city", "", ns), loc.findtext("tt:country", "", ns)]
            locs.append(", ".join(p for p in parts if p) or loc.findtext("tt:name", "", ns))
        remote = (item.findtext("remoteStatus") or "").strip()
        location = " | ".join(l for l in locs if l) or (f"Remote ({remote})" if remote else "")
        link = item.findtext("link") or ""
        jobs.append(_job(company, "teamtailor", item.findtext("guid") or link, item.findtext("title") or "",
                         location, link, strip_html(item.findtext("description") or ""), item.findtext("pubDate") or ""))
    return jobs


async def _fetch_bamboohr(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    slug = company["ats_slug"]
    r = await client.get(f"https://{slug}.bamboohr.com/careers/list", timeout=15.0, follow_redirects=False)
    if r.status_code in (404, 410):
        raise BoardGone(slug)
    r.raise_for_status()
    jobs = []
    for item in r.json().get("result", []):
        loc = item.get("location") or {}
        location = ", ".join(x for x in (loc.get("city"), loc.get("state"), loc.get("country")) if x)
        if item.get("isRemote") and not location:
            location = "Remote"
        jid = str(item.get("id") or "")
        jobs.append(_job(company, "bamboohr", jid, item.get("jobOpeningName") or "", location,
                         f"https://{slug}.bamboohr.com/careers/{jid}"))
    return jobs


async def _fetch_pinpoint(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    slug = company["ats_slug"]
    r = await client.get(f"https://{slug}.pinpointhq.com/postings.json", timeout=15.0)
    if r.status_code != 200:
        return []
    jobs = []
    for item in r.json().get("data", []):
        loc = item.get("location") or {}
        desc = " ".join(strip_html(item.get(k) or "") for k in ("description", "key_responsibilities", "skills_knowledge_expertise"))
        jobs.append(_job(company, "pinpoint", str(item.get("id") or ""), item.get("title") or "",
                         loc.get("name") or loc.get("city") or "", item.get("url") or "", desc.strip()))
    return jobs


async def _fetch_recruitee(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    slug = company["ats_slug"]
    r = await client.get(f"https://{slug}.recruitee.com/api/offers/", timeout=15.0)
    if r.status_code != 200:
        return []
    jobs = []
    for item in r.json().get("offers", []):
        location = item.get("location") or ", ".join(x for x in (item.get("city"), item.get("country")) if x)
        desc = strip_html((item.get("description") or "") + " " + (item.get("requirements") or ""))
        jobs.append(_job(company, "recruitee", str(item.get("id") or ""), item.get("title") or "", location,
                         item.get("careers_url") or "", desc, item.get("published_at") or ""))
    return jobs


async def _fetch_personio(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    host = company["ats_slug"]  # e.g. "acme.jobs.personio.com" / ".de"
    r = await client.get(f"https://{host}/xml", timeout=15.0)
    if r.status_code != 200 or "<workzag-jobs" not in r.text[:300]:
        return []
    root = ET.fromstring(r.content)
    jobs = []
    for pos in root.iter("position"):
        jid = pos.findtext("id") or ""
        offices = [o.text or "" for o in pos.iter("office")] or [pos.findtext("office") or ""]
        desc = " ".join(strip_html(v.text or "") for v in pos.iter("value"))
        jobs.append(_job(company, "personio", jid, pos.findtext("name") or "", " | ".join(o for o in offices if o),
                         f"https://{host}/job/{jid}", desc, pos.findtext("createdAt") or ""))
    return jobs


async def _fetch_breezy(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    slug = company["ats_slug"]
    r = await client.get(f"https://{slug}.breezy.hr/json", timeout=15.0)
    if r.status_code != 200:
        return []
    data = r.json()
    if not isinstance(data, list):
        return []
    jobs = []
    for item in data:
        loc = item.get("location") or {}
        country = (loc.get("country") or {}).get("name") if isinstance(loc.get("country"), dict) else loc.get("country")
        location = ", ".join(x for x in (loc.get("city"), country) if x)
        if loc.get("is_remote") and not location:
            location = "Remote"
        jobs.append(_job(company, "breezy", str(item.get("id") or ""), item.get("name") or "", location,
                         item.get("url") or "", "", item.get("published_date") or ""))
    return jobs


async def _fetch_rippling(client: httpx.AsyncClient, company: dict[str, Any]) -> list[dict[str, Any]]:
    slug = company["ats_slug"]
    items: list[dict[str, Any]] = []
    for page in range(0, 10):
        r = await client.get(f"https://ats.rippling.com/api/v2/board/{slug}/jobs", params={"page": page}, timeout=15.0)
        if r.status_code != 200:
            break
        data = r.json()
        items.extend(data.get("items", []))
        if page + 1 >= int(data.get("totalPages") or 1):
            break
    jobs = []
    for item in items:
        locs = item.get("locations") or []
        location = " | ".join(
            ", ".join(x for x in (l.get("city"), l.get("country")) if x) or (l.get("name") or "") for l in locs
        )
        jobs.append(_job(company, "rippling", str(item.get("id") or ""), item.get("name") or "", location,
                         item.get("url") or ""))
    return jobs


_FETCHERS = {
    "greenhouse": _fetch_greenhouse,
    "lever": _fetch_lever,
    "ashby": _fetch_ashby,
    "smartrecruiters": _fetch_smartrecruiters,
    "workable": _fetch_workable,
    "teamtailor": _fetch_teamtailor,
    "bamboohr": _fetch_bamboohr,
    "pinpoint": _fetch_pinpoint,
    "recruitee": _fetch_recruitee,
    "personio": _fetch_personio,
    "breezy": _fetch_breezy,
    "rippling": _fetch_rippling,
}

JSON_ATS_TYPES = tuple(_FETCHERS)


async def fetch_all_json_ats_boards(
    companies: list[dict[str, Any]],
    *,
    concurrency: int = 16,
) -> tuple[list[dict[str, Any]], dict[int, int], int]:
    """Fetch every company on a supported public job-board platform concurrently."""
    sem = asyncio.Semaphore(concurrency)
    all_jobs: list[dict[str, Any]] = []
    per_company_counts: dict[int, int] = {}
    errors = 0

    async with httpx.AsyncClient(headers=DEFAULT_HEADERS, follow_redirects=True) as client:
        async def _worker(comp: dict[str, Any]) -> None:
            nonlocal errors
            fetcher = _FETCHERS.get(comp.get("ats_type", ""))
            if not fetcher or not comp.get("ats_slug"):
                return
            async with sem:
                try:
                    found = await fetcher(client, comp)
                    per_company_counts[comp["id"]] = len(found)
                    all_jobs.extend(found)
                except BoardGone:
                    per_company_counts[comp["id"]] = -1  # orchestrator queues it for re-discovery
                except Exception:
                    errors += 1

        await asyncio.gather(*(_worker(c) for c in companies))

    return all_jobs, per_company_counts, errors
