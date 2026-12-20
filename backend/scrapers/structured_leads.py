"""Find and verify early-career vacancies from structured public sources."""

from __future__ import annotations

import asyncio
import json
import re
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from backend.db import db_session, get_meta, set_meta
from backend.filter_rules import employer_location_scope, evaluate_job_deterministically, has_entry_level_requirements
from backend.scrapers.ats import JSON_ATS_TYPES
from backend.scrapers.community_feeds import public_job
from backend.scrapers.oracle import CAREER_SITES, EMPLOYING_ENTITY, application_url, request_oracle
from backend.scrapers.posting import HTTP_HEADERS, Posting, publication_is_stale, read_public_page, verify_posting
from backend.scrapers.sponsor_research import _account, _employer_name, _sponsor_name, sponsor_register_names
from backend.scrapers.vacancy_identity import (
    PREFERRED_PLATFORMS, employer_keys, employers_match, is_aggregator_url, junior_title,
    oracle_career_site, platform_for, posting_employer_matches, posting_key, public_url, titles_match,
)

SOURCES = {
    "sponsor_scout": "https://raw.githubusercontent.com/Advith023/sponsor-live-jobs/main/site/data/jobs.json",
    "oracle_careers": "https://docs.oracle.com/en/cloud/saas/human-resources/farws/api-recruiting-ce-job-requisitions.html",
    "ai_expat_jobs": "https://aiexpatjobs.com/data/jobs.json",
    "debut_uk": "https://debut.careers/graduate-jobs/",
    "bcu_graduate": "https://www.bcucompsoc.com/opportunities?type=GRADUATE",
    "gre_gradjobs": "https://www.gregradjobs.co.uk/",
}
_SOURCE_PAGES = {
    "sponsor_scout": "https://github.com/Advith023/sponsor-live-jobs",
    "ai_expat_jobs": "https://aiexpatjobs.com/",
    "debut_uk": "https://debut.careers/graduate-jobs/",
    "bcu_graduate": "https://www.bcucompsoc.com/opportunities?type=GRADUATE",
    "gre_gradjobs": "https://www.gregradjobs.co.uk/",
    "oracle_careers": "https://docs.oracle.com/en/cloud/saas/human-resources/farws/api-recruiting-ce-job-requisitions.html",
}
_SOURCE_FIELDS = {
    "sponsor_scout": ("t", "c", "l", "u", "sp", "p", "d"),
    "ai_expat_jobs": ("title", "company", "location", "apply", "company", "firstSeen", "description"),
}
_MAX_FEED_BYTES = 15_000_000
_BOARD_CURSOR = "structured_board_cursor"
_BOARD_TECH = re.compile(
    r"\b(?:software|\w+ developer|data (?:engineer|analyst|scientist)|machine learning|"
    r"artificial intelligence|ai engineer|cloud engineer|platform engineer|technology graduate)\b", re.I,
)
_COMMERCIAL_TITLE = re.compile(r"\b(?:marketing|sales|recruiter|recruitment|human resources)\b", re.I)


@dataclass(frozen=True)
class Lead:
    source: str
    title: str
    company: str
    location: str
    url: str
    register_name: str
    surfaced_at: str
    description: str
    origin_url: str = ""


def parse_feed(source: str, payload: dict) -> list[Lead]:
    fields = _SOURCE_FIELDS[source]
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError(f"Unrecognised {source} feed")
    leads = []
    for row in jobs:
        if not isinstance(row, dict):
            continue
        if source == "ai_expat_jobs" and "GB" not in (row.get("countries") or []) and "UK" not in (row.get("countries") or []):
            continue
        lead = Lead(source, *(str(row.get(field) or "").strip() for field in fields))
        if not lead.company or not lead.title or not public_url(lead.url) or is_aggregator_url(lead.url):
            continue
        if employer_location_scope(lead.location) != "uk":
            continue
        leads.append(lead)
    return leads


async def _fetch(client: httpx.AsyncClient, source: str) -> list[Lead]:
    if source == "oracle_careers":
        return await _fetch_oracle_careers(client)
    if source == "debut_uk":
        return await _fetch_debut(client)
    if source == "bcu_graduate":
        response = await read_public_page(client, SOURCES[source])
        if response is None or response.status_code != 200:
            raise ValueError("BCU Computing Society's listings were unavailable")
        return parse_bcu(response.content, datetime.now(timezone.utc).date().isoformat())
    if source == "gre_gradjobs":
        response = await read_public_page(client, SOURCES[source])
        if response is None or response.status_code != 200:
            raise ValueError("Greenwich GradJobs listings were unavailable")
        return parse_gre_gradjobs(response.content)
    data = bytearray()
    async with client.stream("GET", SOURCES[source], timeout=15) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > _MAX_FEED_BYTES:
                raise ValueError(f"{source} feed exceeded the size limit")
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise ValueError(f"Unrecognised {source} feed")
    return parse_feed(source, payload)


async def _fetch_oracle_careers(client: httpx.AsyncClient) -> list[Lead]:
    known_sites = {}
    for (host, site), company in CAREER_SITES.items():
        known_sites.setdefault(host, (site, company))
    with db_session() as conn:
        verified_oracle_jobs = conn.execute(
            """SELECT apply_url, company_name FROM jobs WHERE vacancy_state='open'
               AND posting_key LIKE 'oracle_hcm:%' ORDER BY is_uk_sponsor_company DESC, id DESC"""
        ).fetchall()
    for row in verified_oracle_jobs:
        site = oracle_career_site(row["apply_url"])
        if site:
            known_sites.setdefault(site[0], (site[1], row["company_name"]))

    async def one(host: str, site: str, company: str, term: str) -> list[Lead]:
        response = await request_oracle(client, host, "recruitingCEJobRequisitions",
                                        f"findReqs;siteNumber={site},keyword={term},limit=40,offset=0", "requisitionList")
        response.raise_for_status()
        searches = response.json()["items"]
        rows = searches[0]["requisitionList"]["items"] if searches else []
        results = []
        for row in rows:
            ident = str(row.get("Id") or "")
            location = row.get("PrimaryLocation") or ""
            country = row.get("PrimaryLocationCountry") or ""
            if not ident.isdecimal() or employer_location_scope(location, (country,) if country else ()) != "uk":
                continue
            results.append(Lead(
                "oracle_careers", row.get("Title") or "", company, location, application_url(host, site, ident),
                EMPLOYING_ENTITY.get(company, company), row.get("PostedDate") or "", "", application_url(host, site),
            ))
        return results

    runs = await asyncio.gather(*(
        one(host, site, company, term)
        for host, (site, company) in list(known_sites.items())[:8]
        for term in ("graduate", "junior")
    ), return_exceptions=True)
    if runs and all(isinstance(run, Exception) for run in runs):
        raise ValueError("Oracle career site searches were unavailable")
    return list(dict.fromkeys(lead for run in runs if isinstance(run, list) for lead in run))


def parse_bcu(html: bytes, today: str) -> list[Lead]:
    """Read the public page's serialized opportunities without visiting listing wrappers."""
    decoder = json.JSONDecoder()
    parts = []
    for script in BeautifulSoup(html, "lxml").find_all("script"):
        content = script.get_text()
        marker = re.match(r"\s*self\.__next_f\.push\(", content)
        if not marker:
            continue
        try:
            frame, _ = decoder.raw_decode(content, marker.end())
        except json.JSONDecodeError:
            continue
        if isinstance(frame, list) and len(frame) > 1 and frame[0] == 1 and isinstance(frame[1], str):
            parts.append(frame[1])
    payload = "".join(parts)
    job_rows = list(re.finditer(r'\{"id":"[\w-]+","title":', payload))
    if not job_rows:
        raise ValueError("Unrecognised BCU Computing Society listings")
    leads = []
    for marker in job_rows:
        try:
            row, _ = decoder.raw_decode(payload, marker.start())
        except json.JSONDecodeError:
            continue
        if row.get("type") != "GRADUATE" or row.get("status") != "OPEN":
            continue
        deadline = str(row.get("deadline") or "").removeprefix("$D")[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", deadline) and deadline < today:
            continue
        company = str((row.get("company") or {}).get("name") or "").strip()
        location = str(row.get("location") or "")
        url = next(
            (candidate for field in ("applyUrl", "sourceUrl") if (candidate := public_url(str(row.get(field) or "")))
             and not is_aggregator_url(candidate)),
            "",
        )
        if not company or company.casefold() == "unknown" or not url or employer_location_scope(location) != "uk":
            continue
        leads.append(Lead(
            "bcu_graduate", str(row.get("title") or ""), company, location, url, company,
            str(row.get("createdAt") or "").removeprefix("$D"), str(row.get("description") or ""),
        ))
    return leads


def parse_gre_gradjobs(html: bytes) -> list[Lead]:
    cards = BeautifulSoup(html, "lxml").select("article.scheme-card")
    if not cards:
        raise ValueError("Unrecognised Greenwich GradJobs listings")
    leads = []
    for card in cards:
        if any(badge.get_text(" ", strip=True).casefold() in {"closed", "expired", "not yet open"}
               for badge in card.select("span.badge")):
            continue
        employer, title = card.select_one(".card-title"), card.select_one(".card-subtitle")
        city = card.select_one("p.mb-1.small.text-muted")
        link = card.select_one("a.btn-primary[href]")
        if not all((employer, title, city, link)):
            continue
        company = employer.get_text(" ", strip=True)
        location = city.get_text(" ", strip=True)
        url = public_url(link["href"])
        if not url or is_aggregator_url(url) or employer_location_scope(location) != "uk":
            continue
        seen = card.select_one("time[datetime]")
        detail = card.select_one("a.btn-outline-primary[href]")
        leads.append(Lead(
            "gre_gradjobs", title.get_text(" ", strip=True), company, location, url, company,
            seen.get("datetime", "") if seen else "", "", detail["href"] if detail else SOURCES["gre_gradjobs"],
        ))
    return leads


async def _fetch_debut(client: httpx.AsyncClient) -> list[Lead]:
    root = SOURCES["debut_uk"]
    response = await read_public_page(client, root)
    if response is None or response.status_code != 200:
        raise ValueError("Debut listing page was unavailable")
    cards = BeautifulSoup(response.content, "lxml").select("article.gj-job")
    if not cards:
        raise ValueError("Unrecognised Debut listing page")
    today = datetime.now(timezone.utc).date().isoformat()
    leads = []
    for card in cards:
        title, employer = card.select_one("h3 a[href]"), card.select_one(".gj-empl")
        close = card.get("data-close") or ""
        if not title or not employer or (re.fullmatch(r"\d{4}-\d{2}-\d{2}", close) and close < today):
            continue
        detail = urljoin(root, title["href"])
        if urlsplit(detail).hostname != "debut.careers":
            continue
        company = employer.get_text(" ", strip=True)
        lead = Lead("debut_uk", title.get_text(" ", strip=True), company, card.get("data-loc") or "",
                    "", company, card.get("data-added") or "", "", detail)
        if _early_technical(lead):
            leads.append(lead)

    slots = asyncio.Semaphore(5)

    async def resolve(lead: Lead) -> Lead | None:
        async with slots:
            detail = await read_public_page(client, lead.origin_url)
        if detail is None or detail.status_code != 200:
            return None
        for anchor in BeautifulSoup(detail.content, "lxml").select("a[href]"):
            if not anchor.get_text(" ", strip=True).lower().startswith("apply on"):
                continue
            target = public_url(urljoin(lead.origin_url, anchor["href"]))
            if target and urlsplit(target).hostname != "debut.careers" and not is_aggregator_url(target):
                return Lead(lead.source, lead.title, lead.company, lead.location, target, lead.register_name,
                            lead.surfaced_at, lead.description, lead.origin_url)
        return None

    resolved = await asyncio.gather(*(resolve(lead) for lead in leads[:24]))
    return [lead for lead in resolved if lead is not None]


def _board_for(url: str) -> tuple[str, str]:
    return platform_for(url), _account(url)


def _licensed_name(lead: Lead, vacancy: Posting, sponsors: frozenset[str], board_names: list[str]) -> str:
    _, account = _board_for(vacancy.url)
    direct = _employer_name(vacancy.company, account, board_names, sponsors)
    if direct:
        return direct
    oracle_site = oracle_career_site(vacancy.url)
    oracle_brand = CAREER_SITES.get(oracle_site) if oracle_site else None
    documented_employer = EMPLOYING_ENTITY.get(oracle_brand or "", "")
    if documented_employer and employers_match(vacancy.company, oracle_brand) and _sponsor_name(documented_employer) in sponsors:
        return documented_employer
    if _sponsor_name(lead.register_name) in sponsors and employers_match(vacancy.company, lead.register_name):
        return lead.register_name
    return ""


def _same_employer(lead: Lead, vacancy: Posting) -> bool:
    same_name = posting_employer_matches(lead.company, vacancy.company, vacancy.url)
    if platform_for(vacancy.url) or not same_name:
        return same_name
    # A non-ATS URL needs corroboration from the employer's own domain.
    labels = (urlsplit(vacancy.url).hostname or "").split(".")
    return bool(employer_keys(vacancy.company) & set(labels))


def _early_technical(lead: Lead) -> bool:
    return (junior_title(lead.title) or has_entry_level_requirements(lead.description)) and evaluate_job_deterministically(
        company_name=lead.company, title=lead.title, location=lead.location, description=lead.description,
    ).matched


def save_structured_cursor(conn, stats: dict) -> None:
    if "next_board_cursor" in stats:
        set_meta(conn, _BOARD_CURSOR, stats["next_board_cursor"])
    checks = stats.pop("deferred_checks", {})
    if checks:
        conn.execute("DELETE FROM structured_vacancy_checks WHERE next_check_at <= ?",
                     (datetime.now(timezone.utc).isoformat(),))
        conn.executemany(
            """INSERT INTO structured_vacancy_checks(posting_key,next_check_at) VALUES(?,?)
               ON CONFLICT(posting_key) DO UPDATE SET next_check_at=excluded.next_check_at""",
            checks.items(),
        )


def early_career_board_jobs(items: list[dict]) -> list[dict]:
    now = datetime.now(timezone.utc)
    matches = []
    for item in items:
        title, description = item["title"], item.get("description") or ""
        if (not (junior_title(title) or has_entry_level_requirements(description))
                or employer_location_scope(item["location"]) != "uk"
                or publication_is_stale(item.get("posted_at") or "", now)):
            continue
        decision = evaluate_job_deterministically(
            company_name=item["company_name"], title=title, location=item["location"],
            description=description, is_uk_sponsor_company=True,
        )
        if decision.matched and decision.work_authorisation_signal != "explicit_no" and decision.grad_2027_fit != "mismatch":
            matches.append(item)
    return matches


async def find_structured_vacancies(*, job_budget: int = 48, board_budget: int = 14) -> tuple[list[dict], list[dict], dict]:
    sponsors = sponsor_register_names()
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=3)).isoformat()
    with db_session() as conn:
        cursor = get_meta(conn, _BOARD_CURSOR)
        known = {row[0] for row in conn.execute(
            """SELECT posting_key FROM jobs WHERE posting_key != '' AND (
                   vacancy_state='open' OR ((vacancy_state IN ('closed','non_uk','duplicate')
                       OR (vacancy_state='mismatch' AND posting_key NOT LIKE 'workday:%'))
                   AND vacancy_checked_at >= ?))""", (cutoff,),
        )}
        deferred = {row[0] for row in conn.execute(
            "SELECT posting_key FROM structured_vacancy_checks WHERE next_check_at > ?", (now.isoformat(),),
        )}
        boards: dict[tuple[str, str], list[str]] = {}
        for row in conn.execute("SELECT ats_type,ats_slug,name FROM companies WHERE ats_slug != ''"):
            boards.setdefault((row["ats_type"], row["ats_slug"].lower()), []).append(row["name"])

    async with httpx.AsyncClient(headers=HTTP_HEADERS, follow_redirects=True, limits=httpx.Limits(max_connections=12)) as client:
        results = await asyncio.gather(*(_fetch(client, source) for source in SOURCES), return_exceptions=True)
        counts = {"sources": {}, "checks": {}, "errors": 0}
        vacancy_candidates = {}
        board_candidates = {}
        for source, result in zip(SOURCES, results):
            if isinstance(result, Exception):
                counts["errors"] += 1
                counts["sources"][source] = -1
                continue
            counts["sources"][source] = len(result)
            for lead in sorted(result, key=lambda item: item.surfaced_at, reverse=True):
                key, board = posting_key(lead.url), _board_for(lead.url)
                if key and key not in known and key not in deferred and _early_technical(lead):
                    vacancy_candidates.setdefault(key, lead)
                if (board[0] in JSON_ATS_TYPES and board[1] and board not in boards
                        and _sponsor_name(lead.register_name) in sponsors
                        and _BOARD_TECH.search(lead.title) and not _COMMERCIAL_TITLE.search(lead.title)):
                    board_candidates.setdefault(board, lead)

        selections = list(vacancy_candidates.values())
        selections.sort(key=lambda lead: (
            _sponsor_name(lead.register_name) not in sponsors,
            lead.source != "oracle_careers" and platform_for(lead.url) not in PREFERRED_PLATFORMS,
        ))
        job_leads = selections[:job_budget]
        board_ids = sorted(("|".join(board), lead) for board, lead in board_candidates.items())
        offset = bisect_right([key for key, _ in board_ids], cursor)
        selected_boards = (board_ids[offset:] + board_ids[:offset])[:board_budget]
        board_leads = [lead for _, lead in selected_boards]
        if selected_boards:
            counts["next_board_cursor"] = selected_boards[-1][0]
        counts["job_candidates"] = len(vacancy_candidates)
        counts["board_candidates"] = len(board_candidates)
        counts["cooling_down"] = len(deferred)
        routine_retry = (now + timedelta(hours=48)).isoformat()
        transient_retry = (now + timedelta(hours=2)).isoformat()
        deferred_checks = {posting_key(lead.url): routine_retry for lead in job_leads}
        outcomes: Counter = Counter()
        slots = asyncio.Semaphore(8)

        async def verify(lead: Lead) -> tuple[Lead, Posting | None]:
            key = posting_key(lead.url)
            async with slots:
                try:
                    kwargs = {"company_hint": lead.company} if platform_for(lead.url) == "oracle_hcm" else {}
                    vacancy = await asyncio.wait_for(verify_posting(client, lead.url, **kwargs), timeout=20)
                except (TimeoutError, httpx.HTTPError, ValueError, TypeError):
                    outcomes["unavailable"] += 1
                    if key in deferred_checks:
                        deferred_checks[key] = transient_retry
                    return lead, None
            if vacancy.state != "open" or vacancy.scope != "uk":
                outcomes[vacancy.scope if vacancy.state == "open" else vacancy.state] += 1
                if vacancy.state == "transient" and key in deferred_checks:
                    deferred_checks[key] = transient_retry
                return lead, None
            same_requisition = bool(platform_for(lead.url) in {"workday", "oracle_hcm"}
                                    and key and key == posting_key(vacancy.url))
            if not _same_employer(lead, vacancy) or (not same_requisition and not titles_match(lead.title, vacancy.title)):
                outcomes["identity_mismatch"] += 1
                return lead, None
            if publication_is_stale(vacancy.posted_at, now):
                outcomes["stale_publication"] += 1
                return lead, None
            return lead, vacancy

        verified = dict(await asyncio.gather(*(verify(lead) for lead in dict.fromkeys(job_leads + board_leads))))

    jobs = {}
    new_boards = {}
    for lead, vacancy in verified.items():
        if vacancy is None:
            continue
        board = _board_for(vacancy.url)
        sponsor = _licensed_name(lead, vacancy, sponsors, boards.get(board, []))
        decision = evaluate_job_deterministically(
            company_name=vacancy.company, title=vacancy.title, location=vacancy.location,
            description=vacancy.description, is_uk_sponsor_company=bool(sponsor),
        )
        if sponsor and board[0] in JSON_ATS_TYPES and board[1] and board not in boards:
            new_boards.setdefault(board, {"company_name": sponsor, "research_board": board})
        if lead not in job_leads:
            continue
        if (not (junior_title(vacancy.title) or has_entry_level_requirements(vacancy.description))
                or not decision.matched or decision.grad_2027_fit == "mismatch"):
            outcomes["out_of_scope"] += 1
            continue
        if decision.work_authorisation_signal == "explicit_no":
            outcomes["role_refuses_sponsorship"] += 1
            continue
        key = posting_key(vacancy.url)
        if key in known:
            outcomes["already_known"] += 1
            continue
        evidence = vacancy.evidence + (f" · Skilled Worker register match ({sponsor})" if sponsor else "")
        jobs.setdefault(key, public_job(
            lead.company, vacancy.title, vacancy.location, vacancy.url, lead.source,
            posted_at=vacancy.posted_at, description=vacancy.description, external_id=vacancy.external_id,
            source_url=lead.origin_url or _SOURCE_PAGES[lead.source], verified_vacancy=True, vacancy_evidence=evidence,
            resolved_via="structured_feed_verification", is_uk_sponsor_company=bool(sponsor),
        ))
    counts["jobs_checked"] = len(job_leads)
    counts["boards_checked"] = len(board_leads)
    counts["checks"] = dict(outcomes)
    counts["verified"] = len(jobs)
    counts["verified_sponsors"] = sum(job["is_uk_sponsor_company"] for job in jobs.values())
    counts["deferred_checks"] = deferred_checks
    return list(jobs.values()), list(new_boards.values()), counts
