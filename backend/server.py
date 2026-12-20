"""FastAPI server + APScheduler daily automation connected to the offline SQLite DB."""

from __future__ import annotations

import asyncio
import json
import os
import resource
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

try:  # a scan keeps hundreds of sockets + SQLite handles open at once; launchd's default cap is 256
    _soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(10240, _hard) if _hard != resource.RLIM_INFINITY else 10240, _hard))
except (ValueError, OSError):
    pass

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from pathlib import Path
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend import ollama_lifecycle
from backend.answer_bank import router as answer_bank_router
from backend.autoapply.service import router as auto_apply_router
from backend.config import DAILY_JOB_TARGET, DAILY_SCAN_HOUR_IST, DAILY_SCAN_MINUTE_IST, ROOT_DIR, SERVER_HOST, SERVER_PORT, TARGET_ROLE_CLUSTERS
from backend.db import (
    create_run,
    db_session,
    finish_run,
    get_meta,
    init_db,
    jobs_added_today,
    mark_interrupted_runs,
    set_meta,
    normalize_company_name,
    normalize_role_title,
    upsert_application,
    utcnow_iso,
)
from backend.gmail_sync import import_legacy_tracker_files, sync_live_gmail
from backend.llm_scorer import check_ollama_health
from backend.registry_builder import build_uk_company_registry
from backend.scrapers.discover import DISCOVERY_LOCK as _DISCOVERY_LOCK, run_career_path_probe, run_discovery_batch
from backend.scrapers.slug_probe import run_slug_probe
from backend.scrapers.orchestrator import run_full_scan, run_llm_scoring_pass
from backend.scrapers.vacancy_identity import is_aggregator_url, platform_for
from scripts.sustained_scan_test import refresh_active_report

_SCHEDULER = AsyncIOScheduler(timezone=ZoneInfo("Asia/Kolkata"))
_JOB_SCAN_LOCK = asyncio.Lock()
_LLM_SCORE_LOCK = asyncio.Lock()


_UK_TIME = ZoneInfo("Europe/London")
_SCAN_RETRY_DELAY = timedelta(minutes=10)
_RESEARCH_INTERVAL = timedelta(minutes=35)
_RESEARCH_INTERVAL_AT_TARGET = timedelta(minutes=100)


def _below_daily_target() -> bool:
    with db_session() as conn:
        return jobs_added_today(conn) < DAILY_JOB_TARGET


async def _scan_with_extra_discovery(run_type: str, discovery_batch: int, max_llm_jobs: int, run_id: int | None = None) -> None:
    await run_full_scan(run_type=run_type, include_discovery_batch=discovery_batch, max_llm_jobs=max_llm_jobs,
                        verify_links=True, run_id=run_id, research_queries=8,
                        # each button/daily scan also turns 200 job-board leads into employer links
                        research_backlog=300)
    if discovery_batch > 0 and _below_daily_target():
        await run_full_scan(
            run_type="coverage_scan", include_discovery_batch=min(discovery_batch, 2000),
            include_feeds=False, new_boards_only=True, max_llm_jobs=0, verify_links=True,
        )


async def _scheduled_coverage_scan() -> None:
    if not _JOB_SCAN_LOCK.locked() and _below_daily_target():
        async with _JOB_SCAN_LOCK:
            await run_full_scan(
                run_type="coverage_scan", include_discovery_batch=1000,
                new_boards_only=True, max_llm_jobs=0, verify_links=True,
            )


def _research_is_due(now: datetime, *, below_target: bool) -> bool:
    with db_session() as conn:
        last = conn.execute(
            """SELECT started_at, finished_at, status FROM scrape_runs
               WHERE run_type = 'research_scan' ORDER BY id DESC LIMIT 1"""
        ).fetchone()
    if last is None:
        return True
    if last["status"] == "running":
        return False
    interval = _RESEARCH_INTERVAL if below_target else _RESEARCH_INTERVAL_AT_TARGET
    if last["status"] == "failed":
        interval = _SCAN_RETRY_DELAY
    return now >= datetime.fromisoformat(last["finished_at"] or last["started_at"]) + interval


async def _scheduled_research_scan(*, below_target: bool) -> None:
    if _JOB_SCAN_LOCK.locked():
        return
    async with _JOB_SCAN_LOCK:
        await run_full_scan(
            run_type="research_scan", company_ids=(), include_feeds=False, max_llm_jobs=0,
            verify_links=True, research_queries=8 if below_target else 4,
            research_backlog=32 if below_target else 20,
        )


def _coverage_slot_is_due(now: datetime) -> bool:
    uk_now = now.astimezone(_UK_TIME)
    if uk_now.hour < 12 or (uk_now.hour == 12 and uk_now.minute < 30):
        return False
    hour = 17 if (uk_now.hour, uk_now.minute) >= (17, 30) else 12
    slot = uk_now.replace(hour=hour, minute=30, second=0, microsecond=0).astimezone(timezone.utc)
    with db_session() as conn:
        return not conn.execute(
            "SELECT 1 FROM scrape_runs WHERE run_type = 'coverage_scan' AND started_at >= ? LIMIT 1",
            (slot.isoformat(),),
        ).fetchone()


async def _daily_discovery() -> None:
    # Newly added sponsors get the platform lookup and careers-path check.
    async with _DISCOVERY_LOCK:
        await run_slug_probe(batch_size=2000)
        await run_career_path_probe(batch_size=2000)
        # Careers pages that embed/link a real job board (Greenhouse, Workable, BambooHR...).
        from backend.scrapers.embedded_ats import run_embedded_ats_probe
        await run_embedded_ats_probe(batch_size=1500)


async def _scheduled_daily_job() -> None:
    if os.getenv("GMAIL_APP_PASSWORD", "").strip():
        asyncio.create_task(asyncio.to_thread(_daily_gmail_sync))
    await _ensure_daily_job_scan()


async def _ensure_daily_job_scan() -> None:
    if not _JOB_SCAN_LOCK.locked() and _daily_scan_is_overdue():
        async with _JOB_SCAN_LOCK:
            await _scan_with_extra_discovery("full_daily", 2000, 40)
        with db_session() as conn:
            set_meta(conn, "last_daily_scan_at", utcnow_iso())
        if not _DISCOVERY_LOCK.locked():
            asyncio.create_task(_daily_discovery())


def _daily_gmail_sync() -> None:
    with db_session() as conn:
        sync_live_gmail(conn)


def _daily_scan_is_overdue(now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    midnight = now.astimezone(_UK_TIME).replace(hour=0, minute=0, second=0, microsecond=0)
    with db_session() as conn:
        completed = conn.execute(
            """SELECT 1 FROM scrape_runs WHERE run_type IN ('full_daily', 'manual_scan') AND status = 'completed'
               AND finished_at >= ? LIMIT 1""",
            (midnight.astimezone(timezone.utc).isoformat(),),
        ).fetchone()
        if completed:
            return False
        recent_failure = conn.execute(
            """SELECT 1 FROM scrape_runs WHERE run_type = 'full_daily' AND status = 'failed'
               AND COALESCE(NULLIF(finished_at, ''), started_at) >= ? LIMIT 1""",
            ((now.astimezone(timezone.utc) - _SCAN_RETRY_DELAY).isoformat(),),
        ).fetchone()
        return recent_failure is None


async def _catch_up_if_overdue() -> None:
    if _JOB_SCAN_LOCK.locked():
        return
    if _daily_scan_is_overdue():
        await _ensure_daily_job_scan()
        return
    now = datetime.now(timezone.utc)
    below_target = _below_daily_target()
    if below_target and _coverage_slot_is_due(now):
        await _scheduled_coverage_scan()
    elif _research_is_due(now, below_target=below_target):
        await _scheduled_research_scan(below_target=below_target)


async def _scheduled_auto_apply() -> None:
    """Unattended Auto Apply: start a run whenever nothing is running and there's quota and work."""
    from backend.autoapply import service as auto_apply_service
    try:
        result = await asyncio.to_thread(auto_apply_service.scheduled_tick)
        if result == "started":
            print("[auto-apply] scheduled run started", flush=True)
    except Exception as exc:
        print(f"[auto-apply] scheduler tick failed: {exc}", flush=True)


def _refresh_scan_test() -> None:
    if refresh_active_report():
        _SCHEDULER.remove_job("uk_scan_test_report")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    with db_session() as conn:
        mark_interrupted_runs(conn)
    await asyncio.to_thread(ollama_lifecycle.ensure_running)
    from backend.autoapply import service as auto_apply_service
    await asyncio.to_thread(auto_apply_service.recover_interrupted)
    # Unattended operation: keep the Mac from sleeping between scheduled runs, but only on AC power
    # (caffeinate -s); on battery it sleeps normally. Tied to this server process (-w).
    try:
        import subprocess as _sp
        _sp.Popen(["caffeinate", "-s", "-w", str(os.getpid())], stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
                  start_new_session=True)
    except Exception:
        pass
    _SCHEDULER.add_job(
        _scheduled_auto_apply,
        IntervalTrigger(minutes=10),
        id="auto_apply_schedule",
        replace_existing=True,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
        misfire_grace_time=600,
        coalesce=True,
        max_instances=1,
    )
    _SCHEDULER.add_job(
        _scheduled_daily_job,
        CronTrigger(hour=DAILY_SCAN_HOUR_IST, minute=DAILY_SCAN_MINUTE_IST, timezone=ZoneInfo("Asia/Kolkata")),
        id="daily_uk_scan",
        replace_existing=True,
        misfire_grace_time=6 * 3600,
        coalesce=True,
    )
    _SCHEDULER.add_job(
        _catch_up_if_overdue,
        IntervalTrigger(minutes=1),
        id="daily_scan_catch_up",
        replace_existing=True,
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=8),
        misfire_grace_time=120,
        coalesce=True,
    )
    _SCHEDULER.add_job(
        _refresh_scan_test,
        IntervalTrigger(minutes=1),
        id="uk_scan_test_report",
        replace_existing=True,
        next_run_time=datetime.now(timezone.utc),
        misfire_grace_time=120,
        coalesce=True,
    )
    _SCHEDULER.start()
    yield
    _SCHEDULER.shutdown(wait=False)
    # The local model lives only as long as the server: unloading it stops Ollama's llama-server.
    unloaded = await asyncio.to_thread(ollama_lifecycle.unload_all_models)
    print(f"Unloaded local models on shutdown: {unloaded or 'none loaded'}", flush=True)


app = FastAPI(title="UK Job Radar API", version="1.0.0", lifespan=lifespan)
app.include_router(answer_bank_router)
app.include_router(auto_apply_router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class JobUpdate(BaseModel):
    status: str | None = None
    resume_used: str | None = None
    notes: str | None = None


class ApplicationCreate(BaseModel):
    company_name: str
    role_title: str
    location: str = "UK"
    country: str = "UK"
    apply_url: str = ""
    status: str = "applied"
    resume_used: str = "Applied AI"
    notes: str = ""


class ApplicationUpdate(BaseModel):
    status: str | None = None
    resume_used: str | None = None
    notes: str | None = None


class GmailSyncRequest(BaseModel):
    gmail_address: str | None = None
    app_password: str | None = None
    since_imap: str = "20-Oct-2026"
    import_logs_too: bool = True


class ScanRequest(BaseModel):
    discovery_batch: int = 4000
    max_llm_jobs: int = 45


@app.get("/api/health")
def health() -> dict[str, Any]:
    with db_session() as conn:
        counts = {
            "companies_total": conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0],
            "companies_sponsors": conn.execute("SELECT COUNT(*) FROM companies WHERE is_uk_sponsor = 1").fetchone()[0],
            "companies_intl_sponsors": {
                code: conn.execute("SELECT COUNT(*) FROM companies WHERE (',' || sponsor_country || ',') LIKE ?",
                                   (f"%,{code},%",)).fetchone()[0]
                for code in ("NL", "IE", "CA")
            } if "sponsor_country" in {r[1] for r in conn.execute("PRAGMA table_info(companies)")} else {},
            "companies_ats_ready": conn.execute("SELECT COUNT(*) FROM companies WHERE ats_type != 'unknown'").fetchone()[0],
            "companies_pending_discovery": conn.execute("SELECT COUNT(*) FROM companies WHERE discover_status = 'pending'").fetchone()[0],
            "jobs_total": conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
            "jobs_new_today": jobs_added_today(conn),
            "jobs_daily_target": DAILY_JOB_TARGET,
            "jobs_uk_actionable": conn.execute(
                """SELECT COUNT(*) FROM jobs WHERE status IN ('new', 'saved') AND already_applied_match = 0
                   AND sponsorship_signal != 'explicit_no' AND vacancy_state='open'"""
            ).fetchone()[0],
            "applications_total": conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0],
            "applications_uk": conn.execute("SELECT COUNT(*) FROM applications WHERE country = 'UK'").fetchone()[0],
            "last_scan_at": get_meta(conn, "last_scan_at"),
            "last_daily_scan_at": get_meta(conn, "last_daily_scan_at"),
            "last_gmail_sync_at": get_meta(conn, "last_gmail_sync_at"),
            "registry_built_at": get_meta(conn, "registry_built_at"),
        }
        last_run = conn.execute(
            """SELECT * FROM scrape_runs WHERE status = 'completed'
               AND run_type NOT IN ('discovery_batch', 'research_scan') ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        research_run = conn.execute(
            """SELECT id, finished_at, jobs_new, details_json FROM scrape_runs
               WHERE run_type='research_scan' AND status='completed' ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        platform_counts = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT ats_type, COUNT(*) FROM companies WHERE ats_type NOT IN ('unknown', '') GROUP BY ats_type ORDER BY 2 DESC"
            ).fetchall()
        }
    last_funnel = None
    if last_run:
        details = json.loads(last_run["details_json"] or "{}")
        last_funnel = {
            "run_id": last_run["id"],
            "finished_at": last_run["finished_at"],
            "jobs_fetched": last_run["jobs_fetched"],
            "jobs_matched": last_run["jobs_prefiltered"],
            "jobs_new": last_run["jobs_new"],
            "duplicates_merged": details.get("duplicates_merged", 0),
            "reject_reasons": details.get("reject_reasons", {}),
            "feed_counts": details.get("feed_counts", {}),
            "new_boards_scanned": details.get("new_boards_scanned", 0),
            "vacancy_checks": details.get("vacancy_checks", {}),
            "sponsor_research": details.get("sponsor_research", {}),
            "closed_on_complete_boards": details.get("closed_on_complete_boards", 0),
            "errors_count": last_run["errors_count"],
        }
    job = _SCHEDULER.get_job("daily_uk_scan")
    tasks_running = {
        "scan": _JOB_SCAN_LOCK.locked(),
        "discovery": _DISCOVERY_LOCK.locked(),
        "llm_scoring": _LLM_SCORE_LOCK.locked(),
    }
    last_research = None
    if research_run:
        last_research = {
            "run_id": research_run["id"],
            "finished_at": research_run["finished_at"],
            "jobs_new": research_run["jobs_new"],
            "details": json.loads(research_run["details_json"] or "{}"),
        }
    return {
        "ok": True,
        "scan_running": any(tasks_running.values()),
        "tasks_running": tasks_running,
        "next_daily_scan": job.next_run_time.isoformat() if job and job.next_run_time else None,
        "ollama": check_ollama_health(),
        "stats": counts,
        "portal_platforms": platform_counts,
        "last_scan_funnel": last_funnel,
        "last_research_scan": last_research,
        "role_clusters": list(TARGET_ROLE_CLUSTERS.keys()),
    }


# Hostname fragment -> platform the application form actually lives on.
_APPLY_PLATFORM_HOSTS = (
    ("myworkdayjobs.com", "workday"),
    ("greenhouse.io", "greenhouse"),
    ("lever.co", "lever"),
    ("ashbyhq.com", "ashby"),
    ("workable.com", "workable"),
    ("smartrecruiters.com", "smartrecruiters"),
    ("teamtailor.com", "teamtailor"),
    ("bamboohr.com", "bamboohr"),
    ("pinpointhq.com", "pinpoint"),
    ("recruitee.com", "recruitee"),
    ("personio.", "personio"),
    ("breezy.hr", "breezy"),
    ("rippling.com", "rippling"),
)
_AGGREGATOR_SOURCES = {
    "adzuna_uk", "jooble", "gradcracker", "brightnetwork", "reed_uk", "arbeitnow",
    "github_uk_2027", "github_job_lists", "warwick_tracker",
}
_WORKDAY_SQL = "(source = 'workday' OR apply_url LIKE '%myworkdayjobs.com%')"


def apply_platform(source: str, apply_url: str) -> str:
    """Where the bot would actually fill the form; aggregator links still need resolving."""
    if platform := platform_for(apply_url or ""):
        return platform
    url = (apply_url or "").lower()
    for frag, platform in _APPLY_PLATFORM_HOSTS:
        if frag in url:
            return platform
    if source in _AGGREGATOR_SOURCES:
        return f"via_{source}" if is_aggregator_url(apply_url) else "company_site"
    if source == "company_site":
        return "company_site"
    return source or "unknown"


@app.get("/api/jobs")
def list_jobs(
    portal: str = Query("all"),
    cluster: str = Query("all"),
    source: str = Query("all"),
    tier: str = Query("all"),
    status: str = Query("active"),
    sponsor_only: bool = Query(False),
    hide_applied: bool = Query(True),
    hide_no_sponsor: bool = Query(True),
    assessment_only: bool = Query(False),
    min_score: int = Query(0),
    search: str = Query(""),
    limit: int = Query(250, le=500),
) -> dict[str, Any]:
    clauses = ["1=1"]
    params: list[Any] = []
    if portal == "workday":
        clauses.append(_WORKDAY_SQL)
    elif portal == "other":
        clauses.append(f"NOT {_WORKDAY_SQL}")
    if cluster != "all":
        clauses.append("role_cluster = ?")
        params.append(cluster)
    if source != "all":
        clauses.append("source = ?")
        params.append(source)
    if tier != "all":
        clauses.append("company_tier = ?")
        params.append(tier)
    if status == "active":
        clauses.append("status IN ('new', 'saved')")
    elif status != "all":
        clauses.append("status = ?")
        params.append(status)
    if sponsor_only:
        clauses.append("is_uk_sponsor_company = 1")
    if hide_applied:
        clauses.append("already_applied_match = 0")
    if hide_no_sponsor:
        clauses.append("sponsorship_signal != 'explicit_no'")
    if assessment_only:
        clauses.append("assessment_warning = 1")
    if min_score > 0:
        clauses.append("fit_score >= ?")
        params.append(min_score)
    if search.strip():
        like = f"%{search.strip().lower()}%"
        clauses.append("(lower(title) LIKE ? OR lower(company_name) LIKE ? OR lower(location) LIKE ?)")
        params.extend([like, like, like])

    where = " AND ".join(clauses)
    with db_session() as conn:
        rows = conn.execute(
            f"""
            SELECT id, dedup_key, company_name, title, role_cluster, location, apply_url, source,
                   posted_at, discovered_at, is_uk_sponsor_company, sponsorship_signal,
                   assessment_warning, assessment_warning_text, grad_2027_fit, fit_score,
                   recommended_resume, company_tier, llm_summary, llm_watchouts, already_applied_match, status, also_seen_on,
                   vacancy_state, vacancy_checked_at, vacancy_evidence, resolved_via,
                   work_authorisation_signal, work_authorisation_evidence,
                   substr(description, 1, 700) AS description_preview
            FROM jobs
            WHERE {where}
            ORDER BY CASE WHEN lower(title) LIKE '%graduate%' OR lower(title) LIKE '%junior%'
                          OR lower(title) LIKE '%early career%' OR lower(title) LIKE '%entry-level%' THEN 0 ELSE 1 END,
                     is_uk_sponsor_company DESC, fit_score DESC, discovered_at DESC
            LIMIT ?
            """,
            [*params, limit],
        ).fetchall()
        portal_counts = {
            "workday": conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE status IN ('new', 'saved') AND already_applied_match = 0 "
                f"AND sponsorship_signal != 'explicit_no' AND {_WORKDAY_SQL}"
            ).fetchone()[0],
            "other": conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE status IN ('new', 'saved') AND already_applied_match = 0 "
                f"AND sponsorship_signal != 'explicit_no' AND NOT {_WORKDAY_SQL}"
            ).fetchone()[0],
        }
    items = [{**dict(r), "apply_platform": apply_platform(r["source"], r["apply_url"])} for r in rows]
    return {"items": items, "portal_counts": portal_counts}


@app.patch("/api/jobs/{job_id}")
def update_job(job_id: int, body: JobUpdate) -> dict[str, Any]:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found")
        job = dict(row)
        new_status = body.status or job["status"]
        if body.status:
            conn.execute("UPDATE jobs SET status = ?, vacancy_previous_status='' WHERE id = ?", (new_status, job_id))

        app_id = None
        if new_status == "applied":
            conn.execute("UPDATE jobs SET already_applied_match = 1 WHERE company_norm = ? AND title_norm = ?", (job["company_norm"], job["title_norm"]))
            app_id = upsert_application(conn, {
                "job_id": job_id,
                "company_name": job["company_name"],
                "role_title": job["title"],
                "location": job["location"],
                "country": "UK",
                "apply_url": job["apply_url"],
                "source": "dashboard",
                "status": "applied",
                "resume_used": body.resume_used or job["recommended_resume"] or "Applied AI",
                "notes": body.notes or f"Applied from UK Job Radar ({job['source']})",
            })
        return {"ok": True, "job_id": job_id, "status": new_status, "application_id": app_id}


@app.get("/api/applications")
def list_applications(
    status: str = Query("all"),
    country: str = Query("all"),
    search: str = Query(""),
) -> dict[str, Any]:
    clauses = ["1=1"]
    params: list[Any] = []
    if status != "all":
        clauses.append("status = ?")
        params.append(status)
    if country != "all":
        clauses.append("country = ?")
        params.append(country)
    if search.strip():
        like = f"%{search.strip().lower()}%"
        clauses.append("(lower(company_name) LIKE ? OR lower(role_title) LIKE ? OR lower(location) LIKE ?)")
        params.extend([like, like, like])
    where = " AND ".join(clauses)
    with db_session() as conn:
        rows = conn.execute(
            f"SELECT * FROM applications WHERE {where} ORDER BY applied_at DESC, id DESC",
            params,
        ).fetchall()
        breakdown = {
            r["status"]: r["cnt"]
            for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM applications GROUP BY status").fetchall()
        }
    return {"items": [dict(r) for r in rows], "breakdown": breakdown}


@app.post("/api/applications")
def create_application(body: ApplicationCreate) -> dict[str, Any]:
    with db_session() as conn:
        app_id = upsert_application(conn, {**body.model_dump(), "source": "dashboard"})
        c_norm = normalize_company_name(body.company_name)
        r_norm = normalize_role_title(body.role_title)
        conn.execute(
            "UPDATE jobs SET already_applied_match = 1 WHERE company_norm = ? AND title_norm = ?",
            (c_norm, r_norm),
        )
        return {"ok": True, "id": app_id}


@app.patch("/api/applications/{app_id}")
def update_application(app_id: int, body: ApplicationUpdate) -> dict[str, Any]:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Application not found")
        conn.execute(
            """UPDATE applications SET
                status = COALESCE(?, status),
                resume_used = COALESCE(?, resume_used),
                notes = COALESCE(?, notes),
                source = 'dashboard',
                updated_at = ?
               WHERE id = ?""",
            (body.status, body.resume_used, body.notes, utcnow_iso(), app_id),
        )
        return {"ok": True, "id": app_id}


@app.get("/api/companies")
def list_companies(
    sponsor_only: bool = Query(False),
    ats_type: str = Query("all"),
    discover_status: str = Query("all"),
    search: str = Query(""),
    limit: int = Query(100, le=500),
) -> dict[str, Any]:
    clauses = ["1=1"]
    params: list[Any] = []
    if sponsor_only:
        clauses.append("is_uk_sponsor = 1")
    if ats_type != "all":
        clauses.append("ats_type = ?")
        params.append(ats_type)
    if discover_status != "all":
        clauses.append("discover_status = ?")
        params.append(discover_status)
    if search.strip():
        like = f"%{search.strip().lower()}%"
        clauses.append("(lower(name) LIKE ? OR lower(city) LIKE ? OR lower(domain) LIKE ?)")
        params.extend([like, like, like])
    where = " AND ".join(clauses)
    with db_session() as conn:
        rows = conn.execute(
            f"""
            SELECT id, company_number, name, city, postcode, sic_codes, domain, careers_url,
                   ats_type, is_uk_sponsor, priority_tier, discover_status, active_job_count, last_scraped_at
            FROM companies
            WHERE {where}
            ORDER BY priority_tier ASC, is_uk_sponsor DESC, active_job_count DESC, id ASC
            LIMIT ?
            """,
            [*params, limit],
        ).fetchall()
        ats_breakdown = {
            r["ats_type"]: r["cnt"]
            for r in conn.execute("SELECT ats_type, COUNT(*) AS cnt FROM companies GROUP BY ats_type").fetchall()
        }
    return {"items": [dict(r) for r in rows], "ats_breakdown": ats_breakdown}


@app.get("/api/runs")
def list_runs() -> dict[str, Any]:
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM scrape_runs ORDER BY id DESC LIMIT 30").fetchall()
    return {"items": [dict(r) for r in rows]}


async def _bg_scan(discovery_batch: int, max_llm_jobs: int, run_id: int) -> None:
    try:
        await _scan_with_extra_discovery("manual_scan", discovery_batch, max_llm_jobs, run_id)
    finally:
        _JOB_SCAN_LOCK.release()


async def _bg_discover(run_id: int, batch_size: int, reprobe_before: str = "", sponsors_only: bool | None = None) -> None:
    try:
        if sponsors_only is None:
            stats = await run_discovery_batch(batch_size=batch_size, concurrency=75, reprobe_before=reprobe_before)
        else:
            slugs = await run_slug_probe(batch_size=batch_size, sponsors_only=sponsors_only)
            paths = await run_career_path_probe(batch_size=batch_size, sponsors_only=sponsors_only)
            stats = {"processed": slugs.get("processed", 0) + paths.get("processed", 0), "slugs": slugs, "paths": paths}
        with db_session() as conn:
            finish_run(conn, run_id, companies_checked=stats.get("processed", 0),
                       errors_count=stats.get("retry", 0), details=stats)
    except Exception as exc:
        with db_session() as conn:
            finish_run(conn, run_id, status="failed", errors_count=1, details={"error": str(exc)})
    finally:
        _DISCOVERY_LOCK.release()


async def _launch_discovery(batch_size: int, message: str, *, reprobe_before: str = "",
                            sponsors_only: bool | None = None) -> dict[str, Any]:
    if _DISCOVERY_LOCK.locked():
        return {"ok": False, "message": "Company discovery is already running."}
    await _DISCOVERY_LOCK.acquire()
    try:
        with db_session() as conn:
            run_id = create_run(conn, "discovery_batch")
        asyncio.create_task(_bg_discover(run_id, batch_size, reprobe_before, sponsors_only))
    except Exception:
        _DISCOVERY_LOCK.release()
        raise
    return {"ok": True, "message": message, "run_id": run_id}


async def _bg_score(max_llm_jobs: int) -> None:
    async with _LLM_SCORE_LOCK:
        await run_llm_scoring_pass(max_llm_jobs=max_llm_jobs, concurrency=4)


@app.post("/api/runs/scan")
async def trigger_scan(body: ScanRequest) -> dict[str, Any]:
    if _JOB_SCAN_LOCK.locked():
        return {"ok": False, "message": "A UK job scan is already running."}
    await _JOB_SCAN_LOCK.acquire()
    try:
        with db_session() as conn:
            run_id = create_run(conn, "manual_scan")
        asyncio.create_task(_bg_scan(body.discovery_batch, body.max_llm_jobs, run_id))
    except Exception:
        _JOB_SCAN_LOCK.release()
        raise
    message = "UK job scan started."
    if body.discovery_batch > 0:
        message = f"Scanning jobs and checking up to {body.discovery_batch:,} companies in parallel. Any new boards will be scanned in this run."
    return {"ok": True, "message": message, "run_id": run_id}


class RecruiterHarvestRequest(BaseModel):
    sites: int = 1500


class RecruiterDraftRequest(BaseModel):
    ids: list[int]


class RecruiterUpdate(BaseModel):
    status: str


_RECRUITER_TASK: dict[str, Any] = {"running": False, "last": {}}


@app.get("/api/recruiters")
def list_recruiters(status: str = "all", search: str = "", inbox: str = "all", limit: int = 500) -> dict[str, Any]:
    from backend.recruiter_contacts import ensure_table

    where, params = ["1=1"], []
    if status != "all":
        where.append("r.status = ?"); params.append(status)
    if inbox != "all":
        where.append("r.role_based = ?"); params.append({"hiring": 1, "person": 0, "general": 2}.get(inbox, 1))
    if search.strip():
        where.append("(r.company_name LIKE ? OR r.email LIKE ? OR r.location LIKE ?)")
        params += [f"%{search.strip()}%"] * 3
    with db_session() as conn:
        ensure_table(conn)
        rows = [dict(r) for r in conn.execute(
            f"""SELECT r.*, j.title AS job_title, j.apply_url AS job_url,
                       EXISTS(SELECT 1 FROM applications a WHERE a.company_norm = r.company_norm) AS applied_before
                FROM recruiter_contacts r LEFT JOIN jobs j ON j.id = r.job_id
                WHERE {' AND '.join(where)}
                ORDER BY r.role_based ASC, r.job_id IS NULL, r.found_at DESC
                LIMIT ?""", (*params, limit))]
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM recruiter_contacts GROUP BY status").fetchall())
    return {"items": rows, "counts": counts, "task": _RECRUITER_TASK}


@app.post("/api/recruiters/harvest")
async def harvest_recruiters(body: RecruiterHarvestRequest) -> dict[str, Any]:
    from backend import recruiter_contacts as rc

    if _RECRUITER_TASK["running"]:
        return {"ok": False, "message": "Already finding recruiter emails."}
    _RECRUITER_TASK["running"] = True

    async def _run() -> None:
        try:
            jobs = await asyncio.to_thread(rc.harvest_from_jobs)
            sites = await rc.harvest_from_sites(limit=max(50, min(body.sites, 20000)))
            _RECRUITER_TASK["last"] = {"finished_at": utcnow_iso(), "job_ads": jobs, "sites": sites}
        except Exception as exc:
            _RECRUITER_TASK["last"] = {"finished_at": utcnow_iso(), "error": f"{type(exc).__name__}: {exc}"[:300]}
        finally:
            _RECRUITER_TASK["running"] = False

    asyncio.create_task(_run())
    return {"ok": True, "message": f"Finding recruiter emails in job ads and up to {body.sites:,} company websites..."}


@app.post("/api/recruiters/drafts")
async def recruiter_drafts(body: RecruiterDraftRequest) -> dict[str, Any]:
    from backend import recruiter_contacts as rc

    if not body.ids:
        return {"ok": False, "message": "Select some contacts first."}
    try:
        result = await asyncio.to_thread(rc.create_drafts, body.ids[:50])
    except Exception as exc:
        return {"ok": False, "message": f"Gmail error: {exc}"}
    left = max(0, rc.DAILY_LIMIT - rc.drafts_today())
    return {"ok": True, **result, "message": f"{result['drafted']} drafts are in your Gmail Drafts folder - review and press Send. "
                                             f"{left} more allowed today."}


@app.get("/api/recruiters/{contact_id}/preview")
async def recruiter_preview(contact_id: int) -> dict[str, Any]:
    from backend import recruiter_contacts as rc
    from backend.answer_bank import load_answers

    with db_session() as conn:
        rc.ensure_table(conn)
        row = conn.execute("SELECT * FROM recruiter_contacts WHERE id = ?", (contact_id,)).fetchone()
        if not row:
            return {"ok": False}
        contact = dict(row)
        job = rc._best_job(conn, contact)
    info = await asyncio.to_thread(rc.research, contact)  # first preview researches the company (then cached)
    subject, body_text, files = rc.compose(contact, job, load_answers(), info)
    return {"ok": True, "to": contact["email"], "subject": subject, "body": body_text,
            "attachments": [f.name for f in files], "what_they_do": info.get("what_they_do", ""),
            "tech_company": info.get("tech_company", True), "job_closed": info.get("job_closed", False)}


@app.post("/api/recruiters/refresh")
async def recruiter_refresh() -> dict[str, Any]:
    from backend import recruiter_contacts as rc

    try:
        result = await asyncio.to_thread(rc.refresh_sent)
    except Exception as exc:
        return {"ok": False, "message": f"Gmail error: {exc}"}
    return {"ok": True, **result, "message": f"{result['marked_sent']} marked as sent."}


@app.patch("/api/recruiters/{contact_id}")
def update_recruiter(contact_id: int, body: RecruiterUpdate) -> dict[str, Any]:
    if body.status not in ("new", "drafted", "sent", "skip"):
        return {"ok": False}
    with db_session() as conn:
        conn.execute("UPDATE recruiter_contacts SET status = ? WHERE id = ?", (body.status, contact_id))
    return {"ok": True}


class SiteCrawlRequest(BaseModel):
    url: str
    depth: int = 3
    max_pages: int = 150
    use_ai: bool = True


_SITE_CRAWL_SEM = asyncio.Semaphore(2)


@app.post("/api/site-crawl")
async def start_site_crawl(body: SiteCrawlRequest) -> dict[str, Any]:
    from backend.scrapers import site_crawler

    url = body.url.strip()
    if not url:
        return {"ok": False, "message": "Paste a website link first."}
    crawl = site_crawler.new_crawl(url, max(1, min(body.depth, 6)), max(5, min(body.max_pages, 1000)), body.use_ai)

    async def _run() -> None:
        async with _SITE_CRAWL_SEM:  # at most two crawls at once; extra ones wait their turn
            await site_crawler.run_crawl(crawl)

    asyncio.create_task(_run())
    return {"ok": True, "id": crawl["id"], "message": f"Crawling {url}..."}


@app.get("/api/site-crawl")
def list_site_crawls() -> dict[str, Any]:
    from backend.scrapers import site_crawler

    items = sorted(site_crawler.CRAWLS.values(), key=lambda c: c["started_at"], reverse=True)[:30]
    return {"items": items}


@app.post("/api/site-crawl/{crawl_id}/stop")
def stop_site_crawl(crawl_id: str) -> dict[str, Any]:
    from backend.scrapers import site_crawler

    crawl = site_crawler.CRAWLS.get(crawl_id)
    if crawl and crawl["status"] == "running":
        crawl["status"] = "stopping"
    return {"ok": bool(crawl)}


@app.post("/api/runs/discover")
async def trigger_discovery(batch_size: int = Query(1000, ge=1, le=5000)) -> dict[str, Any]:
    return await _launch_discovery(batch_size, f"Checking up to {batch_size:,} UK companies.")


@app.post("/api/runs/reprobe")
async def trigger_reprobe(batch_size: int = Query(3000, ge=1, le=20000)) -> dict[str, Any]:
    return await _launch_discovery(batch_size, f"Rechecking up to {batch_size:,} careers sites.", reprobe_before=utcnow_iso())


@app.post("/api/runs/find-portals")
async def trigger_find_portals(batch_size: int = Query(2000, ge=1, le=20000), sponsors_only: bool = Query(True)) -> dict[str, Any]:
    return await _launch_discovery(batch_size, f"Searching job platforms for up to {batch_size:,} companies.", sponsors_only=sponsors_only)


@app.get("/api/raw_jobs")
def list_raw_jobs(
    search: str = Query(""),
    reason: str = Query("all"),
    source: str = Query("all"),
    limit: int = Query(200, le=1000),
) -> dict[str, Any]:
    """Every job any scan has fetched, including the ones the filters rejected (and why)."""
    clauses = ["1=1"]
    params: list[Any] = []
    if reason == "matched":
        clauses.append("reject_reason = ''")
    elif reason != "all":
        clauses.append("reject_reason = ?")
        params.append(reason)
    if source != "all":
        clauses.append("source = ?")
        params.append(source)
    if search.strip():
        like = f"%{search.strip().lower()}%"
        clauses.append("(lower(title) LIKE ? OR lower(company_name) LIKE ? OR lower(location) LIKE ? OR lower(lead_notes) LIKE ?)")
        params.extend([like, like, like, like])
    where = " AND ".join(clauses)
    with db_session() as conn:
        rows = conn.execute(
            f"SELECT * FROM raw_jobs WHERE {where} ORDER BY last_seen_at DESC, id DESC LIMIT ?", [*params, limit]
        ).fetchall()
        total = conn.execute(f"SELECT COUNT(*) FROM raw_jobs WHERE {where}", params).fetchone()[0]
        reasons = {
            r[0] or "matched": r[1]
            for r in conn.execute("SELECT reject_reason, COUNT(*) FROM raw_jobs GROUP BY 1 ORDER BY 2 DESC").fetchall()
        }
    return {"total": total, "reasons": reasons, "items": [dict(r) for r in rows]}


@app.post("/api/runs/score")
async def trigger_llm_score(max_jobs: int = Query(30, le=100)) -> dict[str, Any]:
    if _LLM_SCORE_LOCK.locked():
        return {"ok": False, "message": "LLM scoring pass is already running."}
    asyncio.create_task(_bg_score(max_jobs))
    return {"ok": True, "message": f"AI scoring started in parallel (up to {max_jobs} leads)."}


@app.post("/api/registry/rebuild")
def rebuild_registry(target_total: int = Query(50_000, le=350_000)) -> dict[str, Any]:
    with db_session() as conn:
        return build_uk_company_registry(conn, target_total_companies=target_total)


@app.post("/api/gmail/sync")
async def trigger_gmail_sync(body: GmailSyncRequest) -> dict[str, Any]:
    def _do_sync():
        with db_session() as conn:
            log_stats = import_legacy_tracker_files(conn) if body.import_logs_too else {"processed": 0}
            gmail_stats = sync_live_gmail(
                conn,
                gmail_address=body.gmail_address,
                app_password=body.app_password,
                since_imap=body.since_imap,
            )
            total_apps = conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
            return {"ok": True, "log_import": log_stats, "gmail": gmail_stats, "total_applications": total_apps}

    return await asyncio.to_thread(_do_sync)


_DIST_DIR = ROOT_DIR / "frontend" / "dist"
if _DIST_DIR.exists():
    assets_dir = _DIST_DIR / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")
        target = _DIST_DIR / full_path
        if full_path and target.is_file():
            return FileResponse(str(target))
        return FileResponse(str(_DIST_DIR / "index.html"))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("backend.server:app", host=SERVER_HOST, port=SERVER_PORT, reload=False)
