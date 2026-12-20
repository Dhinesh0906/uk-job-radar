"""Discovery step: sponsors whose careers page is their own site often embed or link a real job board
(Greenhouse, Workable, BambooHR, ...). Finding that board turns a page we can't read into a public JSON
feed the scanner already handles. Each found board is verified with the scanner's own fetcher first."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from backend.db import db_session, utcnow_iso
from backend.scrapers import ats

_PATTERNS = {
    "greenhouse": r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)",
    "lever": r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_-]+)",
    "ashby": r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)",
    "workable": r"apply\.workable\.com/([A-Za-z0-9_-]+)",
    "teamtailor": r"https?://([a-z0-9-]+)\.teamtailor\.com",
    "bamboohr": r"https?://([a-z0-9-]+)\.bamboohr\.com",
    "recruitee": r"https?://([a-z0-9-]+)\.recruitee\.com",
    "personio": r"https?://([a-z0-9-]+)\.jobs\.personio\.(?:de|com)",
    "smartrecruiters": r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)",
    "breezy": r"https?://([a-z0-9-]+)\.breezy\.hr",
    "pinpoint": r"https?://([a-z0-9-]+)\.pinpointhq\.com",
    "rippling": r"ats\.rippling\.com/([A-Za-z0-9_-]+)",
}
_NOT_SLUGS = {"embed", "js", "widget", "api", "assets", "www", "app", "static", "cdn", "jobs", "careers"}
_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/131 Safari/537.36", "Accept-Language": "en-GB,en;q=0.9"}


def find_board(html: str) -> tuple[str, str] | None:
    for kind, pattern in _PATTERNS.items():
        for match in re.finditer(pattern, html, re.I):
            slug = match.group(1).strip("/")
            if slug.lower() not in _NOT_SLUGS and len(slug) > 1:
                return kind, slug
    return None


def _ensure_column(conn) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(companies)")}
    if "embed_probed_at" not in cols:
        conn.execute("ALTER TABLE companies ADD COLUMN embed_probed_at TEXT")


async def _page(client: httpx.AsyncClient, url: str) -> str:
    try:
        r = await client.get(url, timeout=12.0)
        return r.text[:800_000] if r.status_code == 200 else ""
    except Exception:
        return ""


async def run_embedded_ats_probe(*, batch_size: int = 800, concurrency: int = 24) -> dict[str, int]:
    with db_session() as conn:
        _ensure_column(conn)
        rows = [dict(r) for r in conn.execute(
            """SELECT id, name, domain, careers_url FROM companies
               WHERE (is_uk_sponsor = 1 OR company_number IS NULL OR sponsor_country != '') AND embed_probed_at IS NULL
                 AND discover_status IN ('custom_careers', 'checked') AND ats_type IN ('unknown', 'custom', '')
                 AND (careers_url != '' OR domain != '')
               ORDER BY discover_status = 'custom_careers' DESC, id LIMIT ?""", (batch_size,))]
    stats = {"probed": 0, "found": 0, "verified": 0}
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(headers=_HEADERS, follow_redirects=True) as client:
        async def one(row: dict[str, Any]) -> None:
            async with sem:
                urls = [u for u in (row["careers_url"],) if u]
                if row["domain"]:
                    urls += [f"https://{row['domain']}/careers", f"https://{row['domain']}/jobs"]
                hit = None
                for url in dict.fromkeys(urls):
                    if hit := find_board(await _page(client, url)):
                        break
                verified = False
                if hit:
                    stats["found"] += 1
                    try:  # only keep boards the scanner can actually read
                        await ats._FETCHERS[hit[0]](client, {"id": row["id"], "name": row["name"],
                                                              "ats_type": hit[0], "ats_slug": hit[1]})
                        verified = True
                        stats["verified"] += 1
                    except Exception:
                        verified = False
                stats["probed"] += 1
                with db_session() as conn:
                    if verified:
                        conn.execute("""UPDATE companies SET ats_type=?, ats_slug=?, discover_status='ats_found',
                                        embed_probed_at=?, last_error='' WHERE id=?""",
                                     (hit[0], hit[1], utcnow_iso(), row["id"]))
                    else:
                        conn.execute("UPDATE companies SET embed_probed_at=? WHERE id=?", (utcnow_iso(), row["id"]))
        await asyncio.gather(*[one(r) for r in rows])
    return stats


def harvest_boards_from_jobs() -> dict[str, int]:
    """Every job whose link sits on a readable job board (Greenhouse, Lever, Ashby, ...) reveals that employer's
    whole board. Register boards we don't scan yet, so each scan reads all their current and future jobs
    (this is how European / Singapore / Canadian employers found via feeds become permanent sources)."""
    from backend.db import normalize_company_name
    added = 0
    with db_session() as conn:
        known = {(r[0], r[1].lower()) for r in conn.execute(
            "SELECT ats_type, ats_slug FROM companies WHERE ats_slug != ''")}
        rows = conn.execute("SELECT DISTINCT company_name, apply_url FROM jobs WHERE apply_url != ''").fetchall()
        # Jobs rejected only for seniority/role still prove a board with target-region jobs; its
        # junior roles (now or later) are then scanned too.
        rows += conn.execute(
            """SELECT DISTINCT company_name, apply_url FROM raw_jobs
               WHERE apply_url != '' AND reject_reason NOT IN ('non_uk_location', 'recruiter_agency')
                 AND last_seen_at > ?""",
            ((datetime.now(timezone.utc) - timedelta(days=45)).isoformat(),)).fetchall()
        for name, url in rows:
            hit = find_board(url or "")
            if not hit or hit[0] not in ats.JSON_ATS_TYPES or (hit[0], hit[1].lower()) in known:
                continue
            known.add((hit[0], hit[1].lower()))
            conn.execute(
                """INSERT INTO companies (name, name_norm, ats_type, ats_slug, is_uk_sponsor, priority_tier,
                                          discover_status, created_at)
                   VALUES (?, ?, ?, ?, 0, 2, 'ats_found', ?)""",
                (name or hit[1], normalize_company_name(name or hit[1]), hit[0], hit[1], utcnow_iso()))
            added += 1
    return {"boards_added": added}


def seed_feed_employers(limit: int = 3000) -> dict[str, int]:
    """Employers seen on job sites (Adzuna, MyCareersFuture, Wanted, YC, GitHub lists, ...) become companies,
    so discovery can find their own job board and every scan reads all their jobs, not just the one a site
    showed. Only employers with a job inside the search region outside the UK: a UK employer missing from
    the sponsor register can't sponsor. Seeded rows have no company_number, which marks them for discovery."""
    from backend.db import normalize_company_name
    from backend.filter_rules import is_recruiter_or_training_scheme
    from backend.geo import in_target_region, primary_country
    from backend.scrapers.vacancy_identity import AGGREGATOR_SOURCES

    cutoff = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    added = 0
    with db_session() as conn:
        known = {r[0] for r in conn.execute("SELECT name_norm FROM companies")}
        rows = conn.execute(
            """SELECT company_name, location FROM jobs WHERE company_id IS NULL AND last_seen_at > ?
               UNION ALL
               SELECT company_name, location FROM raw_jobs
               WHERE reject_reason NOT IN ('non_uk_location', 'recruiter_agency') AND last_seen_at > ?""",
            (cutoff, cutoff)).fetchall()
        aggregators = {normalize_company_name(s.split("_")[0]) for s in AGGREGATOR_SOURCES}
        for name, location in rows:
            norm = normalize_company_name(name or "")
            if (not norm or len(norm) < 2 or norm in known or norm in aggregators
                    or not in_target_region(location or "") or primary_country(location or "") == "GB"
                    or is_recruiter_or_training_scheme(name)):
                continue
            known.add(norm)
            conn.execute(
                """INSERT INTO companies (name, name_norm, is_uk_sponsor, priority_tier, discover_status, created_at)
                   VALUES (?, ?, 0, 1, 'pending', ?)""", (name.strip(), norm, utcnow_iso()))
            added += 1
            if added >= limit:
                break
    return {"employers_added": added}
