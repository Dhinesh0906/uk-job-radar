"""Non-blocking orchestrator: uses short-lived SQLite sessions so dashboard clicks never wait."""

from __future__ import annotations

import asyncio
import csv
import logging
import re
import sqlite3
from collections import Counter
from typing import Any

from backend.db import (
    create_run,
    db_session,
    finish_run,
    has_existing_application,
    normalize_company_name,
    normalize_role_title,
    set_meta,
    utcnow_iso,
)
from backend.config import SOURCE_PRIORITY
from backend.filter_rules import employer_location_scope, evaluate_job_deterministically, make_canonical_key, make_job_dedup_key
from backend.llm_scorer import score_jobs_parallel
from backend.registry_builder import SPONSORS_CSV
from backend.scrapers.ats import JSON_ATS_TYPES, fetch_all_json_ats_boards
from backend.scrapers.discover import DISCOVERY_LOCK, run_discovery_batch, scrape_custom_career_pages
from backend.scrapers.uk_feeds import fetch_all_uk_feeds
from backend.scrapers.resolve_links import reconcile_vacancies, validate_feed_postings, update_from_complete_boards
from backend.scrapers.sponsor_research import find_sponsor_vacancies, save_research_boards, save_research_cursor
from backend.scrapers.structured_leads import (
    SOURCES as STRUCTURED_SOURCES, early_career_board_jobs, find_structured_vacancies, save_structured_cursor,
)
from backend.scrapers.vacancy_identity import posting_key as _posting_url_key, is_aggregator_url, titles_match
from backend.scrapers.workday import fetch_all_workday_boards

_SPONSOR_NORM_CACHE: set[str] | None = None
_EMPLOYER_SOURCES = {*JSON_ATS_TYPES, *STRUCTURED_SOURCES,
                     "workday", "company_site", "github_newgrad", "kvanta_uk", "web_jobs", "sponsor_research"}
_LOG = logging.getLogger(__name__)


def _find_job_twin(
    conn: sqlite3.Connection, canonical_key: str, source: str, item: dict[str, Any],
) -> sqlite3.Row | None:
    fields = "id, source, external_id, apply_url, location, title, also_seen_on, status, vacancy_previous_status"
    candidates = conn.execute(
        f"SELECT {fields} FROM jobs WHERE canonical_key = ? ORDER BY status='applied' DESC, id",
        (canonical_key,),
    ).fetchall()
    url = item.get("apply_url") or ""
    apply_key = _posting_url_key(url)
    external_id = item.get("external_id")
    if apply_key and not is_aggregator_url(url):
        exact = conn.execute(
            f"SELECT {fields} FROM jobs WHERE posting_key != '' AND posting_key = ? ORDER BY status='applied' DESC, id",
            (apply_key,),
        ).fetchall()
        for row in [*exact, *candidates]:
            if source == row["source"] and source in _EMPLOYER_SOURCES and external_id and row["external_id"]:
                if external_id != row["external_id"]:
                    continue
            if apply_key == _posting_url_key(row["apply_url"]):
                return row

    # A loose title key suggests candidates but cannot decide a direct requisition match.
    if source in _EMPLOYER_SOURCES:
        candidates = [row for row in candidates if row["source"] not in _EMPLOYER_SOURCES and is_aggregator_url(row["apply_url"])]
    location = (item.get("location") or "").strip().casefold()
    title = item.get("title") or ""
    matches = [
        row for row in candidates if location and (row["location"] or "").strip().casefold() == location
        and titles_match(title, row["title"])
        and (source not in _EMPLOYER_SOURCES or row["status"] not in {"applied", "ignored"})
    ]
    return matches[0] if len(matches) == 1 else None


def _get_uk_sponsor_norms() -> set[str]:
    global _SPONSOR_NORM_CACHE
    if _SPONSOR_NORM_CACHE is not None:
        return _SPONSOR_NORM_CACHE
    with db_session() as conn:
        norms = {
            r[0]
            for r in conn.execute("SELECT name_norm FROM companies WHERE is_uk_sponsor = 1 AND name_norm != ''").fetchall()
        }
    if SPONSORS_CSV.exists():
        try:
            with SPONSORS_CSV.open(encoding="utf-8", errors="replace") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if "Skilled Worker" in (row.get("Route") or ""):
                        n = normalize_company_name(row.get("Organisation Name") or "")
                        if n:
                            norms.add(n)
        except Exception:
            pass
    _SPONSOR_NORM_CACHE = norms
    return norms


def _persist_scored_job(job_dict: dict[str, Any], verdict: dict[str, Any]) -> None:
    warn = bool(job_dict["assessment_warning"]) or verdict["assessment_warning"]
    warn_text = job_dict["assessment_warning_text"] or verdict["assessment_warning_text"]
    with db_session() as conn:
        conn.execute(
            """
            UPDATE jobs SET
                fit_score = ?,
                sponsorship_signal = CASE
                    WHEN work_authorisation_signal IN ('explicit_yes','explicit_no') THEN work_authorisation_signal
                    WHEN jobs.sponsorship_signal = 'explicit_no' THEN 'explicit_no'
                    WHEN ? != 'unknown' THEN ?
                    ELSE jobs.sponsorship_signal
                END,
                grad_2027_fit = ?,
                assessment_warning = ?,
                assessment_warning_text = ?,
                recommended_resume = ?,
                llm_summary = ?,
                llm_watchouts = ?,
                llm_scored_at = ?
            WHERE id = ?
            """,
            (
                verdict["fit_score"],
                verdict["sponsorship_signal"],
                verdict["sponsorship_signal"],
                verdict["grad_2027_fit"],
                1 if warn else 0,
                warn_text,
                verdict["recommended_resume"],
                verdict["llm_summary"],
                verdict["llm_watchouts"],
                utcnow_iso(),
                job_dict["id"],
            ),
        )


async def run_llm_scoring_pass(*, max_llm_jobs: int = 25, concurrency: int = 4) -> int:
    if max_llm_jobs <= 0:
        return 0
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM jobs
            WHERE llm_scored_at IS NULL
              AND sponsorship_signal != 'explicit_no'
              AND already_applied_match = 0
            ORDER BY CASE WHEN company_tier = 'mid_market' THEN 0 ELSE 1 END,
                     fit_score DESC, discovered_at DESC
            LIMIT ?
            """,
            (max_llm_jobs,),
        ).fetchall()
    jobs = [dict(r) for r in rows]
    return await score_jobs_parallel(jobs, concurrency=concurrency, on_scored=_persist_scored_job)


async def run_discovery_step(*, batch_size: int = 1000, concurrency: int = 75) -> dict[str, int]:
    """Run discovery network requests without holding any SQLite write transaction."""
    async with DISCOVERY_LOCK:
        return await run_discovery_batch(batch_size=batch_size, concurrency=concurrency)


def _scan_targets(company_ids: tuple[int, ...] | None):
    company_scope = ""
    company_params = company_ids or ()
    if company_ids is not None:
        company_scope = f"AND id IN ({','.join('?' for _ in company_params)})" if company_params else "AND 0"
    with db_session() as conn:
        json_ats_companies = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT * FROM companies
                WHERE ats_type IN ({",".join("?" * len(JSON_ATS_TYPES))})
                  AND ats_slug != ''
                  {company_scope}
                ORDER BY priority_tier ASC, is_uk_sponsor DESC, id ASC
                """,
                (*JSON_ATS_TYPES, *company_params),
            ).fetchall()
        ]
        workday_companies = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT * FROM companies
                WHERE ats_type = 'workday' AND workday_api_url != ''
                  {company_scope}
                ORDER BY priority_tier ASC, is_uk_sponsor DESC, id ASC
                """,
                company_params,
            ).fetchall()
        ]
        custom_companies = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT * FROM companies
                WHERE ats_type = 'custom' AND careers_url != ''
                  {company_scope}
                ORDER BY is_uk_sponsor DESC, priority_tier ASC, id ASC
                LIMIT 5000
                """,
                company_params,
            ).fetchall()
        ]

    return json_ats_companies, workday_companies, custom_companies


async def _recruiter_emails(sites: int) -> dict[str, Any]:
    """HR / recruiter emails published in job ads and on company sites (Recruiter Emails tab)."""
    from backend import recruiter_contacts as rc

    jobs = await asyncio.to_thread(rc.harvest_from_jobs)
    found = await rc.harvest_from_sites(limit=sites)
    return {"job_ads": jobs.get("contacts_added", 0), "sites_checked": found.get("companies", 0),
            "contacts_added": jobs.get("contacts_added", 0) + found.get("contacts_added", 0)}


async def _fetch_boards(targets):
    json_ats_companies, workday_companies, custom_companies = targets
    if not any(targets):
        return [], {}, 0
    (ats_jobs, ats_counts, ats_errors), (wd_jobs, wd_counts, wd_errors), custom_jobs = await asyncio.gather(
        fetch_all_json_ats_boards(json_ats_companies),
        fetch_all_workday_boards(workday_companies),
        scrape_custom_career_pages(custom_companies),
    )
    return ats_jobs + wd_jobs + custom_jobs, {**ats_counts, **wd_counts}, ats_errors + wd_errors


async def run_full_scan(
    _unused_conn: Any = None,
    *,
    run_type: str = "full_daily",
    include_discovery_batch: int = 0,
    max_llm_jobs: int = 25,
    company_ids: tuple[int, ...] | None = None,
    include_feeds: bool = True,
    new_boards_only: bool = False,
    verify_links: bool = False,
    run_id: int | None = None,
    research_queries: int = 0,
    research_backlog: int = 0,
    extra_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scan feeds and employer boards, with an optional scope for the boards."""
    if run_id is None:
        with db_session() as conn:
            run_id = create_run(conn, run_type)

    try:
        sponsor_norms = _get_uk_sponsor_norms()
        from backend.geo import primary_country
        from backend.intl_sponsors import norm as intl_norm, sponsor_norms as load_intl_sponsors
        intl_sponsor_norms = load_intl_sponsors()

        initial = _scan_targets(company_ids)

        def board_key(company: dict) -> tuple:
            return (company["id"], company["ats_type"], company["ats_slug"], company["workday_api_url"], company["careers_url"])

        initial_boards = {board_key(company) for companies in initial for company in companies}

        async def discover_boards():
            if include_discovery_batch <= 0:
                return {"processed": 0, "ats_found": 0}, ([], [], []), ([], {}, 0)
            # Every discovery method runs side by side with the scan (one button does it all); boards
            # they find are scanned in this same run below.
            from backend.scrapers.embedded_ats import harvest_boards_from_jobs, run_embedded_ats_probe, seed_feed_employers
            from backend.scrapers.slug_probe import run_slug_probe
            from backend.scrapers.discover import run_career_path_probe

            async def safe(name, coro):
                try:
                    return name, await coro
                except Exception:
                    _LOG.exception("%s failed during scan %s", name, run_id)
                    return name, {"errors": 1}

            from backend.intl_sponsors import import_all as import_intl_sponsors
            # NL / IE / CA official sponsor lists, refreshed weekly (like the GOV.UK register for the UK)
            intl_sponsors = (await safe("intl_sponsors", asyncio.to_thread(import_intl_sponsors)))[1]
            seeded = (await safe("feed_employers", asyncio.to_thread(seed_feed_employers)))[1]
            results = dict(await asyncio.gather(
                safe("homepages", run_discovery_step(batch_size=include_discovery_batch)),
                safe("slug_probe", run_slug_probe(batch_size=min(include_discovery_batch, 2000))),
                safe("careers_paths", run_career_path_probe(batch_size=min(include_discovery_batch, 2000))),
                safe("embedded_boards", run_embedded_ats_probe(batch_size=min(include_discovery_batch, 1500))),
                safe("harvested_boards", asyncio.to_thread(harvest_boards_from_jobs)),
                safe("recruiter_emails", _recruiter_emails(min(include_discovery_batch, 1500))),
            ))
            stats = dict(results["homepages"]) if isinstance(results["homepages"], dict) else {}
            stats.setdefault("processed", 0)
            stats.setdefault("ats_found", 0)
            for name in ("slug_probe", "careers_paths", "embedded_boards", "harvested_boards", "recruiter_emails"):
                stats[name] = results[name]
            stats["feed_employers"] = seeded
            stats["intl_sponsors"] = intl_sponsors
            discovered = tuple(
                [company for company in companies if board_key(company) not in initial_boards]
                for companies in _scan_targets(company_ids)
            )
            return stats, discovered, await _fetch_boards(discovered)

        async def research_sources():
            if not research_queries:
                return [], {}
            try:
                return await find_sponsor_vacancies(query_budget=research_queries)
            except Exception:
                _LOG.exception("Sponsor research failed during scan %s", run_id)
                return [], {"errors": 1}

        async def structured_sources():
            if not research_queries:
                return [], [], {}
            try:
                return await find_structured_vacancies(
                    job_budget=60 if research_queries >= 8 else 20,
                    board_budget=24 if research_queries >= 8 else 6,
                )
            except Exception:
                _LOG.exception("Structured vacancy feeds failed during scan %s", run_id)
                return [], [], {"errors": 1}

        known = ([], [], []) if new_boards_only else initial
        (board_jobs, board_counts, board_errors), (feed_jobs, feed_counts), (
            discovery_stats, discovered, (discovered_jobs, discovered_counts, discovered_errors),
        ), (research_jobs, research_stats), (structured_jobs, structured_boards, structured_stats) = await asyncio.gather(
            _fetch_boards(known), fetch_all_uk_feeds() if include_feeds else asyncio.sleep(0, ([], {})),
            discover_boards(), research_sources(), structured_sources(),
        )
        if extra_items:  # jobs found elsewhere (e.g. the website crawler) go through the same pipeline
            feed_jobs = list(feed_jobs) + list(extra_items)
            feed_counts = {**feed_counts, extra_items[0].get("source") or "extra": len(extra_items)}
        if research_queries:
            feed_jobs += structured_jobs + research_jobs
            feed_counts["sponsor_research"] = len(research_jobs)
            for source, pulled in structured_stats.get("sources", {}).items():
                feed_counts[source] = -1 if pulled < 0 else sum(job["source"] == source for job in structured_jobs)
        new_items = []
        if structured_stats:
            with db_session() as conn:
                structured_stats["boards_added"] = save_research_boards(conn, structured_boards)
            added_ids = tuple(item["company_id"] for item in structured_boards if item.get("newly_registered"))
            new_targets = _scan_targets(added_ids) if added_ids else ([], [], [])
            new_items, new_counts, new_errors = await _fetch_boards(new_targets)
            new_candidates = early_career_board_jobs(new_items)
            verified_new_items = await validate_feed_postings(new_candidates) if new_candidates else []
            new_matches = early_career_board_jobs([
                item for item in verified_new_items if item.get("verified_vacancy") and not item.get("prefilter_reject")
            ])
            structured_stats["new_board_matches"] = len(new_matches)
            structured_stats["errors"] = structured_stats.get("errors", 0) + new_errors
            discovered = tuple(existing + added for existing, added in zip(discovered, new_targets))
            discovered_jobs += new_matches
            discovered_counts.update(new_counts)
        json_ats_companies, workday_companies, custom_companies = (
            existing + added for existing, added in zip(known, discovered)
        )

        if verify_links:
            feed_jobs = await validate_feed_postings(feed_jobs)
            custom_jobs_pending = [item for item in board_jobs + discovered_jobs if item["source"] == "company_site"]
            verified_custom = iter(await validate_feed_postings(custom_jobs_pending, only_preferred=True))
            board_jobs = [next(verified_custom) if item["source"] == "company_site" else item for item in board_jobs]
            discovered_jobs = [next(verified_custom) if item["source"] == "company_site" else item for item in discovered_jobs]
            for listing in board_jobs + discovered_jobs:
                source = listing.get("source")
                if (source in JSON_ATS_TYPES and employer_location_scope(listing.get("location") or "") == "uk"
                        and _posting_url_key(listing.get("apply_url") or "")):
                    listing["verified_vacancy"] = True
                    listing["vacancy_evidence"] = f"Listed on employer {source} board with a UK location"

        now = utcnow_iso()
        raw_jobs = board_jobs + discovered_jobs + feed_jobs
        prefiltered = 0
        new_count = 0
        merged_count = 0
        reject_reasons: Counter[str] = Counter()

        with db_session() as conn:
            if structured_stats:
                save_structured_cursor(conn, structured_stats)
            if research_stats:
                research_stats["boards_added"] = save_research_boards(conn, research_jobs)
                save_research_cursor(conn, research_stats)
            boards_gone = 0
            board_closed = update_from_complete_boards(
                conn, json_ats_companies, {**board_counts, **discovered_counts}, raw_jobs + new_items, now,
            ) if verify_links else 0
            for cid, cnt in {**board_counts, **discovered_counts}.items():
                if cnt < 0:
                    # Board removed (company switched platform): forget it so the slug lookup and
                    # careers-path probe can find where it moved.
                    boards_gone += 1
                    conn.execute(
                        """
                        UPDATE companies SET
                            ats_type = CASE WHEN careers_url != '' THEN 'custom' ELSE 'unknown' END,
                            discover_status = CASE WHEN careers_url != '' THEN 'custom_careers'
                                                   WHEN domain != '' THEN 'checked' ELSE 'no_site' END,
                            ats_slug = '', slug_probed_at = NULL, paths_probed_at = NULL,
                            active_job_count = 0, last_scraped_at = ?
                        WHERE id = ?
                        """,
                        (now, cid),
                    )
                    continue
                conn.execute(
                    "UPDATE companies SET active_job_count = ?, last_scraped_at = ? WHERE id = ?",
                    (cnt, now, cid),
                )

            for item in raw_jobs:
                comp_name = item.get("company_name") or ""
                comp_norm = normalize_company_name(comp_name)
                is_sponsor = bool(item.get("is_uk_sponsor_company")) or (comp_norm in sponsor_norms)
                if not is_sponsor and intl_sponsor_norms:
                    # A NL / IE / CA job at an employer on that country's official sponsor list
                    listed = intl_sponsor_norms.get(comp_norm) or intl_sponsor_norms.get(intl_norm(comp_name))
                    is_sponsor = bool(listed) and primary_country(item.get("location") or "") in listed

                dedup_key = make_job_dedup_key(
                    comp_name,
                    item.get("title") or "",
                    item.get("apply_url") or "",
                    item.get("external_id") or "",
                    source=item.get("source") or "",
                    location=item.get("location") or "",
                )
                if item.get("prefilter_reject"):
                    # Scrapers that filter at the source (Workday) still report what they skipped.
                    reject_reason = item["prefilter_reject"]
                else:
                    f_res = evaluate_job_deterministically(
                        company_name=comp_name,
                        title=item.get("title") or "",
                        location=item.get("location") or "",
                        description=item.get("description") or "",
                        is_uk_sponsor_company=is_sponsor,
                        default_uk_location=bool(item.get("default_uk_location")),
                    )
                    reject_reason = "" if f_res.matched else (f_res.reject_reason or "other")
                    if (verify_links and item.get("source") in JSON_ATS_TYPES and
                            employer_location_scope(item.get("location") or "") == "non_uk"):
                        reject_reason = "non_uk_location"
                conn.execute(
                    """
                    INSERT INTO raw_jobs (
                        dedup_key, company_name, title, location, apply_url, source, posted_at,
                        reject_reason, lead_notes, first_seen_at, last_seen_at, last_run_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dedup_key) DO UPDATE SET
                        reject_reason = excluded.reject_reason,
                        lead_notes = CASE WHEN length(excluded.lead_notes) > length(raw_jobs.lead_notes)
                                          THEN excluded.lead_notes ELSE raw_jobs.lead_notes END,
                        location = excluded.location,
                        last_seen_at = excluded.last_seen_at,
                        last_run_id = excluded.last_run_id
                    """,
                    (
                        dedup_key, comp_name, item.get("title") or "", item.get("location") or "",
                        item.get("apply_url") or "", item.get("source") or "unknown", item.get("posted_at") or "",
                        reject_reason,
                        (item.get("description") or "")[:800] if reject_reason == "unverified_hiring_lead" else "",
                        now, now, run_id,
                    ),
                )
                if reject_reason:
                    reject_reasons[reject_reason] += 1
                    continue

                prefiltered += 1
                already_applied, _ = has_existing_application(conn, comp_name, item.get("title") or "")
                canonical_key = make_canonical_key(comp_name, item.get("title") or "")
                source = item.get("source") or "unknown"
                url = item.get("apply_url") or ""
                direct_key = _posting_url_key(url) if not is_aggregator_url(url) else ""
                verified = bool(item.get("verified_vacancy"))
                exists = conn.execute("SELECT id FROM jobs WHERE dedup_key = ?", (dedup_key,)).fetchone()
                if not exists:
                    twin = _find_job_twin(conn, canonical_key, source, item)
                    if twin:
                        # Prefer the employer's URL when a feed copy is already saved.
                        merged_count += 1
                        seen_on = {x for x in (twin["also_seen_on"] or "").split(",") if x} | {source}
                        if (twin["status"] != "applied" and SOURCE_PRIORITY.get(source, 0) > SOURCE_PRIORITY.get(twin["source"], 0)
                                and (not verify_links or direct_key)):
                            seen_on.add(twin["source"])
                            conn.execute(
                                """
                                UPDATE jobs SET dedup_key = ?, external_id = ?, source = ?, apply_url = ?, posting_key = ?,
                                    status = CASE WHEN ? AND vacancy_state='mismatch' AND vacancy_previous_status!=''
                                        THEN vacancy_previous_status ELSE status END,
                                    ignore_reason = CASE WHEN ? AND vacancy_state='mismatch' AND vacancy_previous_status!=''
                                        THEN '' ELSE ignore_reason END,
                                    vacancy_previous_status = CASE WHEN ? AND vacancy_state='mismatch'
                                        THEN '' ELSE vacancy_previous_status END,
                                    vacancy_state = CASE WHEN ? AND vacancy_state IN ('unverified','unresolved','mismatch')
                                        THEN 'open' ELSE vacancy_state END,
                                    vacancy_evidence = CASE WHEN ? AND vacancy_state IN ('unverified','unresolved','mismatch','open')
                                        THEN ? ELSE vacancy_evidence END,
                                    vacancy_checked_at = CASE WHEN ? THEN ? ELSE vacancy_checked_at END,
                                    title = CASE WHEN ? THEN ? ELSE title END,
                                    title_norm = CASE WHEN ? THEN ? ELSE title_norm END,
                                    is_uk_sponsor_company = MAX(is_uk_sponsor_company, ?),
                                    source_url = CASE WHEN source_url='' AND ? THEN apply_url ELSE source_url END,
                                    work_authorisation_signal = CASE WHEN ?!='unknown' THEN ? ELSE work_authorisation_signal END,
                                    work_authorisation_evidence = COALESCE(NULLIF(?,''),work_authorisation_evidence),
                                    sponsorship_signal = CASE WHEN ?='explicit_no' OR sponsorship_signal='explicit_no'
                                        THEN 'explicit_no' WHEN ?='explicit_yes' THEN 'explicit_yes'
                                        WHEN ? AND sponsorship_signal='unknown' THEN 'licensed_sponsor' ELSE sponsorship_signal END,
                                    location = ?, company_id = COALESCE(?, company_id),
                                    description = CASE WHEN length(?) > length(description) THEN ? ELSE description END,
                                    last_seen_at = ?, also_seen_on = ?
                                WHERE id = ?
                                """,
                                (
                                    dedup_key, item.get("external_id") or "", source, url, direct_key,
                                    int(verified), int(verified), int(verified), int(verified), int(verified),
                                    item.get("vacancy_evidence") or "", int(verified), now,
                                    int(verified), item.get("title") or "", int(verified), normalize_role_title(item.get("title") or ""),
                                    int(is_sponsor),
                                    int(is_aggregator_url(twin["apply_url"])), f_res.work_authorisation_signal,
                                    f_res.work_authorisation_signal, f_res.work_authorisation_evidence,
                                    f_res.work_authorisation_signal, f_res.work_authorisation_signal, int(is_sponsor),
                                    item.get("location") or "United Kingdom", item.get("company_id"),
                                    item.get("description") or "", item.get("description") or "",
                                    now, ",".join(sorted(seen_on - {source})), twin["id"],
                                ),
                            )
                        else:
                            conn.execute(
                                "UPDATE jobs SET last_seen_at = ?, also_seen_on = ? WHERE id = ?",
                                (now, ",".join(sorted(seen_on - {twin["source"]})), twin["id"]),
                            )
                        continue
                    new_count += 1

                conn.execute(
                    """
                    INSERT INTO jobs (
                        dedup_key, external_id, company_id, company_name, company_norm,
                        title, title_norm, role_cluster, location, apply_url, source,
                        description, posted_at, discovered_at, last_seen_at,
                        is_uk_sponsor_company, sponsorship_signal, assessment_warning,
                        assessment_warning_text, grad_2027_fit, fit_score,
                        recommended_resume, company_tier, already_applied_match, canonical_key,
                        posting_key, source_url, resolved_via, vacancy_state, vacancy_checked_at, vacancy_evidence,
                        work_authorisation_signal, work_authorisation_evidence
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                              ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dedup_key) DO UPDATE SET
                        last_seen_at = excluded.last_seen_at,
                        company_tier = excluded.company_tier,
                        vacancy_state = CASE WHEN excluded.vacancy_state='open' AND jobs.vacancy_state IN ('unverified','unresolved','open')
                            THEN 'open' ELSE jobs.vacancy_state END,
                        vacancy_evidence = CASE WHEN excluded.vacancy_state='open' AND jobs.vacancy_state IN ('unverified','unresolved','open')
                            THEN excluded.vacancy_evidence ELSE jobs.vacancy_evidence END,
                        vacancy_checked_at = CASE WHEN excluded.vacancy_state='open' AND jobs.vacancy_state IN ('unverified','unresolved','open')
                            THEN excluded.vacancy_checked_at ELSE jobs.vacancy_checked_at END,
                        posting_key = COALESCE(NULLIF(jobs.posting_key,''), excluded.posting_key),
                        work_authorisation_signal = CASE WHEN excluded.work_authorisation_signal='explicit_no'
                            OR jobs.work_authorisation_signal='explicit_no' THEN 'explicit_no'
                            WHEN excluded.work_authorisation_signal='explicit_yes' THEN 'explicit_yes'
                            ELSE jobs.work_authorisation_signal END,
                        work_authorisation_evidence = CASE WHEN excluded.work_authorisation_signal='explicit_no'
                            OR jobs.work_authorisation_signal!='explicit_no'
                            THEN COALESCE(NULLIF(excluded.work_authorisation_evidence,''), jobs.work_authorisation_evidence)
                            ELSE jobs.work_authorisation_evidence END,
                        is_uk_sponsor_company = MAX(jobs.is_uk_sponsor_company, excluded.is_uk_sponsor_company),
                        already_applied_match = excluded.already_applied_match,
                        -- a newly spotted "no sponsorship / citizens only" requirement always wins
                        sponsorship_signal = CASE
                            WHEN excluded.sponsorship_signal = 'explicit_no' THEN 'explicit_no'
                            ELSE jobs.sponsorship_signal
                        END,
                        description = CASE
                            WHEN length(excluded.description) > length(jobs.description) THEN excluded.description
                            ELSE jobs.description
                        END
                    """,
                    (
                        dedup_key,
                        item.get("external_id") or "",
                        item.get("company_id"),
                        comp_name,
                        comp_norm,
                        item.get("title") or "",
                        normalize_role_title(item.get("title") or ""),
                        f_res.role_cluster,
                        item.get("location") or "United Kingdom",
                        item.get("apply_url") or "",
                        source,
                        item.get("description") or "",
                        item.get("posted_at") or "",
                        now,
                        now,
                        1 if is_sponsor else 0,
                        f_res.sponsorship_signal,
                        1 if f_res.assessment_warning else 0,
                        f_res.assessment_warning_text,
                        f_res.grad_2027_fit,
                        f_res.heuristic_score,
                        f_res.recommended_resume,
                        f_res.company_tier,
                        1 if already_applied else 0,
                        canonical_key,
                        direct_key, item.get("source_url") or "", item.get("resolved_via") or "",
                        "open" if verified else "unverified", now if verified else "",
                        item.get("vacancy_evidence") or "",
                        f_res.work_authorisation_signal, f_res.work_authorisation_evidence,
                    ),
                )

        vacancy_checks = {}
        if verify_links:
            try:
                if research_backlog:
                    vacancy_checks = await reconcile_vacancies(limit=research_backlog, freshness_limit=0, research=True)
                else:
                    vacancy_checks = await reconcile_vacancies(limit=50, freshness_limit=35, use_search=include_feeds)
            except Exception:
                _LOG.exception("Vacancy checks failed during scan %s", run_id)
                vacancy_checks = {"errors": 1}
        llm_scored = await run_llm_scoring_pass(max_llm_jobs=max_llm_jobs, concurrency=4)

        details = {
            "feed_counts": feed_counts,
            "ats_companies": len(json_ats_companies),
            "workday_companies": len(workday_companies),
            "custom_companies": len(custom_companies),
            "discovery": discovery_stats,
            "new_boards_scanned": sum(map(len, discovered)),
            "ats_platform_counts": dict(Counter(c.get("ats_type") for c in json_ats_companies)),
            "reject_reasons": dict(reject_reasons.most_common()),
            "duplicates_merged": merged_count,
            "boards_gone": boards_gone,
            "closed_on_complete_boards": board_closed,
            "vacancy_checks": vacancy_checks,
        }
        if research_stats:
            details["sponsor_research"] = research_stats
        if structured_stats:
            details["structured_feeds"] = structured_stats
        companies_checked = (
            len(json_ats_companies)
            + len(workday_companies)
            + len(custom_companies)
        )
        with db_session() as conn:
            finish_run(
                conn,
                run_id,
                status="completed",
                companies_checked=companies_checked,
                jobs_fetched=len(raw_jobs),
                jobs_prefiltered=prefiltered,
                jobs_new=new_count,
                jobs_llm_scored=llm_scored,
                errors_count=(board_errors + discovered_errors + discovery_stats.get("errors", 0)
                              + vacancy_checks.get("errors", 0) + research_stats.get("errors", 0)
                              + sum(count < 0 for source, count in feed_counts.items() if source not in STRUCTURED_SOURCES)
                              + structured_stats.get("errors", 0)),
                details=details,
            )
            if company_ids is None and not new_boards_only:
                set_meta(conn, "last_scan_at", utcnow_iso())

        return {
            "run_id": run_id,
            "companies_checked": companies_checked,
            "jobs_fetched": len(raw_jobs),
            "jobs_prefiltered": prefiltered,
            "jobs_new": new_count,
            "jobs_llm_scored": llm_scored,
            "details": details,
        }
    except Exception as exc:
        with db_session() as conn:
            finish_run(conn, run_id, status="failed", errors_count=1, details={"error": str(exc)})
        raise
