"""Async Workday CXS JSON adapter for UK graduate, junior, software, AI, and data roles."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from backend.filter_rules import classify_role_cluster, is_uk_location
from backend.scrapers.ats import strip_html

WORKDAY_QUERIES = (
    "graduate",
    "early careers",
    "junior",
    "associate",
    "software engineer",
    "software developer",
    "developer",
    "engineer",
    "machine learning",
    "ai",
    "data",
    "python",
)
WORKDAY_PAGE_SIZE = 20  # CXS API maximum
WORKDAY_MAX_PAGES_PER_QUERY = 5
_MULTI_LOCATION_PAT = re.compile(r"^\d+\s+locations?$", re.I)

WORKDAY_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Content-Type": "application/json",
}


def _build_detail_url(api_url: str, external_path: str) -> str:
    # api_url: https://arm.wd1.myworkdayjobs.com/wday/cxs/arm/Arm_Careers/jobs
    base = api_url.removesuffix("/jobs")
    return f"{base}{external_path}"


async def _fetch_workday_detail(client: httpx.AsyncClient, api_url: str, external_path: str) -> tuple[str, str]:
    """Return (description, full location list) for one posting."""
    if not external_path:
        return "", ""
    try:
        r = await client.get(_build_detail_url(api_url, external_path), timeout=12.0)
        if r.status_code != 200:
            return "", ""
        info = r.json().get("jobPostingInfo") or {}
        locs = [info.get("location") or "", *(info.get("additionalLocations") or [])]
        return strip_html(info.get("jobDescription") or ""), " | ".join(l for l in locs if l)
    except Exception:
        return "", ""


async def _scrape_workday_company(client: httpx.AsyncClient, comp: dict[str, Any]) -> list[dict[str, Any]]:
    api_url = (comp.get("workday_api_url") or "").strip()
    site_url = (comp.get("workday_site_url") or "").strip()
    if not api_url or "/wday/cxs/" not in api_url:
        return []

    parsed = urlparse(api_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    seen_paths: set[str] = set()
    matched_raw: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    base_site = site_url.rstrip("/") if site_url else origin

    def _skip(ext: str, title: str, loc: str, posted: str, reason: str) -> None:
        skipped.append({
            "external_id": f"wd_{ext.split('_')[-1] or ext}",
            "company_id": comp["id"],
            "company_name": comp["name"],
            "title": title,
            "location": loc,
            "apply_url": f"{base_site}{ext}" if ext.startswith("/") else f"{base_site}/{ext}",
            "description": "",
            "posted_at": posted,
            "source": "workday",
            "is_uk_sponsor_company": bool(comp.get("is_uk_sponsor")),
            "default_uk_location": False,
            "prefilter_reject": reason,
        })

    for q in WORKDAY_QUERIES:
        for page in range(WORKDAY_MAX_PAGES_PER_QUERY):
            payload = {"appliedFacets": {}, "limit": WORKDAY_PAGE_SIZE, "offset": page * WORKDAY_PAGE_SIZE, "searchText": q}
            try:
                r = await client.post(api_url, json=payload, timeout=14.0)
                if r.status_code != 200:
                    break
                data = r.json()
                postings = data.get("jobPostings") or []
            except Exception:
                break

            for p in postings:
                ext = p.get("externalPath") or ""
                title = (p.get("title") or "").strip()
                loc = (p.get("locationsText") or "").strip()
                if not title or ext in seen_paths:
                    continue
                seen_paths.add(ext)
                role_ok, reason = classify_role_cluster(title)
                if not role_ok:
                    _skip(ext, title, loc, p.get("postedOn") or "", "role_mismatch" if reason == "other" else reason)
                    continue
                # "3 Locations" hides the list; resolve it from the detail call below.
                if loc and not _MULTI_LOCATION_PAT.match(loc) and not is_uk_location(loc, default_uk=False):
                    _skip(ext, title, loc, p.get("postedOn") or "", "non_uk_location")
                    continue
                matched_raw.append({
                    "external_path": ext,
                    "title": title,
                    "location": loc,
                    "posted_at": p.get("postedOn") or "",
                })
            await asyncio.sleep(0.15)
            if page == 0:  # CXS only reports the total on the first page
                total = int(data.get("total") or 0)
            if len(postings) < WORKDAY_PAGE_SIZE or (page + 1) * WORKDAY_PAGE_SIZE >= total:
                break

    # Fetch full description only for matched UK candidate roles so we catch sponsorship/assessment notes
    results: list[dict[str, Any]] = []
    for item in matched_raw[:60]:
        ext = item["external_path"]
        desc, full_loc = await _fetch_workday_detail(client, api_url, ext)
        if full_loc:
            item["location"] = full_loc
        if not is_uk_location(item["location"], default_uk=False):
            reason = "unverified_employer_link" if not item["location"] or _MULTI_LOCATION_PAT.match(item["location"]) else "non_uk_location"
            _skip(ext, item["title"], item["location"], item["posted_at"], reason)
            continue
        apply_url = f"{base_site}{ext}" if ext.startswith("/") else f"{base_site}/{ext}"
        results.append({
            "external_id": f"wd_{ext.split('_')[-1] or ext}",
            "company_id": comp["id"],
            "company_name": comp["name"],
            "title": item["title"],
            "location": item["location"],
            "apply_url": apply_url,
            "description": desc,
            "posted_at": item["posted_at"],
            "source": "workday",
            "is_uk_sponsor_company": bool(comp.get("is_uk_sponsor")),
            "default_uk_location": False,
        })
    return results + skipped


async def fetch_all_workday_boards(
    companies: list[dict[str, Any]],
    *,
    concurrency: int = 8,
) -> tuple[list[dict[str, Any]], dict[int, int], int]:
    sem = asyncio.Semaphore(concurrency)
    all_jobs: list[dict[str, Any]] = []
    per_company_counts: dict[int, int] = {}
    errors = 0

    async with httpx.AsyncClient(headers=WORKDAY_HEADERS, follow_redirects=True) as client:
        async def _worker(comp: dict[str, Any]) -> None:
            nonlocal errors
            async with sem:
                try:
                    found = await _scrape_workday_company(client, comp)
                    per_company_counts[comp["id"]] = sum(1 for j in found if not j.get("prefilter_reject"))
                    all_jobs.extend(found)
                except Exception:
                    errors += 1

        await asyncio.gather(*(_worker(c) for c in companies))

    return all_jobs, per_company_counts, errors
