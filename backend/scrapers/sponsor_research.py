"""Discover early-career UK vacancies on public employer boards."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
import csv
import re
from urllib.parse import urlsplit

import httpx

from backend.db import db_session, get_meta, normalize_company_name, set_meta, utcnow_iso
from backend.filter_rules import evaluate_job_deterministically
from backend.registry_builder import SPONSORS_CSV
from backend.scrapers.ats import JSON_ATS_TYPES
from backend.scrapers.community_feeds import public_job
from backend.scrapers.posting import HTTP_HEADERS, publication_is_stale, verify_posting
from backend.scrapers.search_index import indexed_search
from backend.scrapers.vacancy_identity import (
    PREFERRED_PLATFORMS, employers_match, junior_title, platform_for, posting_key, public_url,
)

_QUERY_CURSOR = "sponsor_research_query_cursor"
_SEARCH_PLATFORMS = PREFERRED_PLATFORMS | {"workday"}
_QUERIES = (
    ("site:job-boards.greenhouse.io", "graduate software engineer", "London UK"),
    ("site:jobs.ashbyhq.com", "junior data engineer", "UK"),
    ("site:jobs.eu.lever.co", "junior software engineer", "UK"),
    ("site:apply.workable.com", "junior software developer", "United Kingdom"),
    ("site:job-boards.eu.greenhouse.io", "graduate machine learning engineer", "UK"),
    ("site:myworkdayjobs.com", "technology graduate programme", "United Kingdom"),
    ("site:jobs.ashbyhq.com", "graduate AI engineer", "London Cambridge"),
    ("site:pinpointhq.com", "software engineering graduate programme", "United Kingdom"),
    ("site:jobs.smartrecruiters.com", "graduate software engineer", "United Kingdom"),
    ("site:jobs.lever.co", "software engineer new grad", "London"),
    ("site:teamtailor.com", "graduate software developer", "United Kingdom"),
    ("site:myworkdayjobs.com", "graduate software engineer", "United Kingdom"),
    ("site:recruitee.com", "graduate developer", "United Kingdom"),
    ("site:job-boards.greenhouse.io", "junior software engineer", "(Manchester OR Bristol OR Edinburgh) UK"),
    ("site:jobs.ashbyhq.com", "junior software engineer", "UK London"),
    ("site:apply.workable.com", "graduate data engineer", "UK"),
    ("site:pinpointhq.com", "graduate data scientist", "UK"),
    ("site:jobs.smartrecruiters.com", "junior data engineer", "UK"),
    ("site:job-boards.greenhouse.io", "associate software engineer", "(Belfast OR Glasgow) UK"),
    ("site:jobs.ashbyhq.com", "graduate software engineer", "(Bristol OR Oxford OR Cambridge) UK"),
    ("site:pinpointhq.com", "technology graduate scheme", "UK"),
    ("site:jobs.lever.co", "graduate data scientist", "United Kingdom"),
    ("site:myworkdayjobs.com", "data science graduate programme", "United Kingdom"),
    ("site:apply.workable.com", "entry level software engineer", "UK"),
    ("site:job-boards.eu.greenhouse.io", "software engineer new grad", "UK 2027"),
    ("site:jobs.ashbyhq.com", "junior machine learning engineer", "UK"),
    ("site:jobs.eu.lever.co", "graduate backend developer", "London UK"),
    ("site:recruitee.com", "junior AI engineer", "UK"),
    ("site:bamboohr.com", "graduate software engineer", "UK"),
    ("site:breezy.hr", "junior software developer", "UK"),
    ("site:teamtailor.com", "junior data analyst", "United Kingdom"),
)


@lru_cache(maxsize=1)
def sponsor_register_names() -> frozenset[str]:
    if not SPONSORS_CSV.is_file():
        return frozenset()
    with SPONSORS_CSV.open(encoding="utf-8-sig", errors="replace", newline="") as handle:
        return frozenset(
            name for row in csv.DictReader(handle)
            if "Skilled Worker" in (row.get("Route") or "")
            if (name := _sponsor_name(row.get("Organisation Name") or ""))
        )


def _sponsor_name(name: str) -> str:
    words = re.sub(r"[^\w\s]", " ", name.casefold().replace("&", " and ")).split()
    while len(words) > 1 and words[-1] in {"limited", "ltd", "plc", "llp", "uk"}:
        words.pop()
    return " ".join(words)


def _account(url: str) -> str:
    parts = urlsplit(url)
    platform = platform_for(url)
    if platform in {"pinpoint", "recruitee", "bamboohr", "breezy"}:
        candidate = (parts.hostname or "").split(".")[0]
    elif platform == "teamtailor":
        candidate = parts.hostname or ""
    elif platform == "workday":
        candidate = (parts.hostname or "").split(".")[0]
    else:
        candidate = parts.path.strip("/").split("/", 1)[0]
    return candidate.lower() if re.fullmatch(r"[A-Za-z0-9._-]+", candidate) else ""


def _employer_name(brand: str, account: str, registered_names: list[str], sponsors: frozenset[str]) -> str:
    if _sponsor_name(brand) in sponsors:
        return brand
    # Some public ATS APIs only return the board slug as the employer name.
    if not brand or not account or normalize_company_name(brand) not in {
        normalize_company_name(account), normalize_company_name(account.split(".")[0]),
    }:
        return ""
    candidates = [name for name in registered_names if _sponsor_name(name) in sponsors and employers_match(name, brand)]
    return min(candidates, key=len) if len({_sponsor_name(name) for name in candidates}) == 1 else ""


async def find_sponsor_vacancies(query_budget: int = 8) -> tuple[list[dict], dict]:
    sponsors = sponsor_register_names()
    if not sponsors:
        return [], {"queries": 0, "verified": 0, "errors": 1, "reason": "Sponsor register unavailable"}
    with db_session() as conn:
        cursor = int(get_meta(conn, _QUERY_CURSOR, "0")) % len(_QUERIES)
        boards: dict[tuple[str, str], list[str]] = {}
        for row in conn.execute("""SELECT name, ats_type, ats_slug, workday_site_url FROM companies
                                   WHERE ats_slug != '' OR workday_site_url != ''"""):
            account = _account(row["workday_site_url"]) if row["ats_type"] == "workday" else row["ats_slug"].lower()
            if account:
                boards.setdefault((row["ats_type"], account), []).append(row["name"])
        known = {row[0] for row in conn.execute("SELECT posting_key FROM jobs WHERE vacancy_state='open' AND posting_key!=''")}
    plan = [_QUERIES[(cursor + step) % len(_QUERIES)] for step in range(min(query_budget, len(_QUERIES)))]
    counts: Counter = Counter()
    now = datetime.now(timezone.utc)

    async with httpx.AsyncClient(headers=HTTP_HEADERS, limits=httpx.Limits(max_connections=14)) as client:
        search_slots = asyncio.Semaphore(4)

        async def search(spec: tuple[str, str, str]):
            query = " ".join(spec)
            async with search_slots:
                try:
                    results = await asyncio.wait_for(indexed_search(client, query), timeout=20)
                except (TimeoutError, httpx.HTTPError):
                    counts["errors"] += 1
                    return query, []
                if not results:
                    counts["empty_queries"] += 1
                return query, results

        candidates = {}
        for query, results in await asyncio.gather(*(search(spec) for spec in plan)):
            for hit in results:
                url = public_url(hit.get("url", ""))
                key, platform = posting_key(url), platform_for(url)
                if platform in _SEARCH_PLATFORMS and key and key not in known and is_vacancy_path(url):
                    candidates.setdefault(key, (url, query, platform))
        counts["candidates"] = len(candidates)
        slots = asyncio.Semaphore(8)

        async def verify(candidate: tuple[str, str, str]) -> dict | None:
            url, query, platform = candidate
            async with slots:
                try:
                    vacancy = await asyncio.wait_for(verify_posting(client, url), timeout=22)
                except (TimeoutError, ValueError, httpx.HTTPError, TypeError):
                    counts["errors"] += 1
                    return None
            if vacancy.state != "open" or vacancy.scope != "uk":
                counts[vacancy.state if vacancy.state != "open" else vacancy.scope] += 1
                return None
            if publication_is_stale(vacancy.posted_at, now):
                counts["stale_publication"] += 1
                return None
            if platform_for(vacancy.url) not in _SEARCH_PLATFORMS or not is_vacancy_path(vacancy.url):
                counts["unverified_destination"] += 1
                return None
            account = _account(vacancy.url)
            brand = _employer_name(vacancy.company, account, boards.get((platform, account), []), sponsors)
            if not brand:
                counts["no_register_match"] += 1
                return None
            if not junior_title(vacancy.title):
                counts["not_early_career"] += 1
                return None
            decision = evaluate_job_deterministically(company_name=brand, title=vacancy.title,
                                                        location=vacancy.location, description=vacancy.description,
                                                        is_uk_sponsor_company=True)
            if not decision.matched or decision.work_authorisation_signal == "explicit_no":
                counts[decision.reject_reason or "role_refuses_sponsorship"] += 1
                return None
            return public_job(brand, vacancy.title, vacancy.location, vacancy.url, "sponsor_research",
                              posted_at=vacancy.posted_at, description=vacancy.description,
                              external_id=vacancy.external_id, verified_vacancy=True,
                              vacancy_evidence=f"{vacancy.evidence} · Skilled Worker register match",
                              resolved_via="sponsor_index_research", is_uk_sponsor_company=True,
                              research_board=(platform_for(vacancy.url), account) if account else None)

        # Sites can return aliases for the same requisition, so bound by unique candidate identities.
        ordered = sorted(candidates.values(), key=lambda value: value[2] not in PREFERRED_PLATFORMS)
        jobs = await asyncio.gather(*(verify(value) for value in ordered[:36]))
    verified = {posting_key(job["apply_url"]): job for job in jobs if job is not None}
    return list(verified.values()), {"queries": len(plan), "verified": len(verified), **counts,
                                    "next_cursor": (cursor + len(plan)) % len(_QUERIES)}


def is_vacancy_path(url: str) -> bool:
    path = urlsplit(url).path
    return bool(re.search(
        r"/(?:jobs?|postings|careers|positions|o|p|j|view)/[^/]+|/[^/]+/[a-f0-9-]{36}(?:/|$)"
        r"|/[^/]+/\d{10,}(?:[-/]|$)", path, re.I,
    ))


def save_research_cursor(conn, stats: dict) -> None:
    if "next_cursor" in stats:
        set_meta(conn, _QUERY_CURSOR, str(stats["next_cursor"]))


def save_research_boards(conn, items: list[dict]) -> int:
    added = 0
    for item in items:
        board = item.get("research_board")
        if not board or board[0] not in JSON_ATS_TYPES:
            continue
        platform, account = board
        item["newly_registered"] = False
        company_ids = (platform, account)
        existing = conn.execute("SELECT id FROM companies WHERE ats_type=? AND lower(ats_slug)=? ORDER BY id LIMIT 1",
                                company_ids).fetchone()
        if not existing:
            inserted = conn.execute(
                """INSERT INTO companies(company_number,name,name_norm,ats_type,ats_slug,discover_status,
                          is_uk_sponsor,sponsor_route,priority_tier,created_at)
                   VALUES(?,?,?,?,?,'ats_found',1,'Skilled Worker',1,?) ON CONFLICT(company_number) DO NOTHING""",
                (f"RESEARCH_{platform}_{account}", item["company_name"], normalize_company_name(item["company_name"]),
                 platform, account, utcnow_iso()),
            ).rowcount
            item["newly_registered"] = bool(inserted)
            added += inserted
            existing = conn.execute("SELECT id FROM companies WHERE ats_type=? AND lower(ats_slug)=? ORDER BY id LIMIT 1",
                                    company_ids).fetchone()
        if existing:
            item["company_id"] = existing["id"]
    return added
