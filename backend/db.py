"""Offline SQLite (WAL) database schema and thread-safe data access layer."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from backend.config import DB_PATH


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def jobs_added_today(conn: sqlite3.Connection) -> int:
    from backend.scrapers.vacancy_identity import is_aggregator_url

    start = datetime.now(ZoneInfo("Europe/London")).replace(hour=0, minute=0, second=0, microsecond=0)
    urls = conn.execute(
        "SELECT apply_url FROM jobs WHERE discovered_at >= ? AND status != 'ignored' AND vacancy_state='open'",
        (start.astimezone(timezone.utc).isoformat(),),
    )
    return sum(not is_aggregator_url(url) for (url,) in urls)


def normalize_company_name(name: str) -> str:
    """Normalize company names across Companies House, Sponsor CSV, ATS boards, and Gmail."""
    s = (name or "").lower().strip()
    s = re.sub(r"&", " and ", s)
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    suffixes = {
        "ltd", "limited", "plc", "llp", "inc", "incorporated", "corp",
        "corporation", "llc", "gmbh", "uk", "group", "holdings", "services",
        "technologies", "technology", "solutions", "software", "systems",
    }
    tokens = [t for t in s.split() if t and t not in suffixes]
    if not tokens:
        tokens = [t for t in s.split() if t]
    return " ".join(tokens)


def normalize_role_title(title: str) -> str:
    s = (title or "").lower().strip()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    replacements = {
        "swe": "software engineer",
        "ml": "machine learning",
        "ai": "artificial intelligence",
        "grad": "graduate",
        "jr": "junior",
        "dev": "developer",
        "eng": "engineer",
    }
    words = [replacements.get(w, w) for w in s.split() if w]
    return " ".join(words)


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_number TEXT UNIQUE,
    name TEXT NOT NULL,
    name_norm TEXT NOT NULL,
    sic_codes TEXT DEFAULT '',
    city TEXT DEFAULT '',
    postcode TEXT DEFAULT '',
    domain TEXT DEFAULT '',
    careers_url TEXT DEFAULT '',
    ats_type TEXT DEFAULT 'unknown',          -- workday|greenhouse|lever|ashby|smartrecruiters|workable|teamtailor|custom|unknown
    ats_slug TEXT DEFAULT '',
    workday_api_url TEXT DEFAULT '',
    workday_site_url TEXT DEFAULT '',
    is_uk_sponsor INTEGER NOT NULL DEFAULT 0, -- 1 if matched against GOV.UK Sponsor Register
    sponsor_route TEXT DEFAULT '',
    sponsor_rating TEXT DEFAULT '',
    priority_tier INTEGER NOT NULL DEFAULT 3, -- 1=verified sponsor+ATS, 2=sponsor or active tech domain, 3=unscanned CH tech
    discover_status TEXT NOT NULL DEFAULT 'pending', -- pending|checked|ats_found|no_site|blocked|error
    last_discovered_at TEXT,
    last_scraped_at TEXT,
    active_job_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_companies_norm ON companies(name_norm);
CREATE INDEX IF NOT EXISTS idx_companies_sponsor ON companies(is_uk_sponsor, priority_tier);
CREATE INDEX IF NOT EXISTS idx_companies_ats ON companies(ats_type, discover_status);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    external_id TEXT DEFAULT '',
    company_id INTEGER REFERENCES companies(id) ON DELETE SET NULL,
    company_name TEXT NOT NULL,
    company_norm TEXT NOT NULL,
    title TEXT NOT NULL,
    title_norm TEXT NOT NULL,
    role_cluster TEXT NOT NULL DEFAULT 'other',
    location TEXT DEFAULT '',
    apply_url TEXT NOT NULL,
    source TEXT NOT NULL,                     -- workday|greenhouse|lever|ashby|smartrecruiters|adzuna|reed|arbeitnow|custom
    description TEXT DEFAULT '',
    posted_at TEXT DEFAULT '',
    discovered_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    is_uk_sponsor_company INTEGER NOT NULL DEFAULT 0,
    sponsorship_signal TEXT NOT NULL DEFAULT 'unknown', -- explicit_yes|licensed_sponsor|unknown|explicit_no
    assessment_warning INTEGER NOT NULL DEFAULT 0,
    assessment_warning_text TEXT DEFAULT '',
    grad_2027_fit TEXT NOT NULL DEFAULT 'unknown',     -- yes|unclear|mismatch
    fit_score INTEGER NOT NULL DEFAULT 0,
    recommended_resume TEXT DEFAULT '',                -- Applied AI | Backend
    company_tier TEXT NOT NULL DEFAULT 'mid_market',   -- mid_market | big_tech
    llm_summary TEXT DEFAULT '',
    llm_watchouts TEXT DEFAULT '',
    llm_scored_at TEXT,
    already_applied_match INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'new'                 -- new|saved|applied|ignored
);

CREATE INDEX IF NOT EXISTS idx_jobs_score ON jobs(fit_score DESC, discovered_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, already_applied_match);
CREATE INDEX IF NOT EXISTS idx_jobs_company_norm ON jobs(company_norm);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    company_name TEXT NOT NULL,
    company_norm TEXT NOT NULL,
    role_title TEXT NOT NULL,
    role_norm TEXT NOT NULL,
    location TEXT DEFAULT '',
    country TEXT DEFAULT 'UK',
    apply_url TEXT DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',     -- gmail|log_import|dashboard|manual
    status TEXT NOT NULL DEFAULT 'applied',    -- saved|applied|acknowledged|oa_pending|interview|offer|rejected|withdrawn
    resume_used TEXT DEFAULT '',               -- Applied AI | Backend | Other
    applied_at TEXT NOT NULL,
    last_email_at TEXT DEFAULT '',
    gmail_thread_id TEXT DEFAULT '',
    gmail_message_id TEXT DEFAULT '',
    gmail_link TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    raw_snippet TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_apps_company ON applications(company_norm, role_norm);
CREATE INDEX IF NOT EXISTS idx_apps_status ON applications(status, applied_at DESC);

CREATE TABLE IF NOT EXISTS scrape_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_type TEXT NOT NULL,                    -- full_daily|ats_only|feeds_only|discovery_batch|gmail_sync
    status TEXT NOT NULL DEFAULT 'running',    -- running|completed|failed
    started_at TEXT NOT NULL,
    finished_at TEXT DEFAULT '',
    companies_checked INTEGER NOT NULL DEFAULT 0,
    jobs_fetched INTEGER NOT NULL DEFAULT 0,
    jobs_prefiltered INTEGER NOT NULL DEFAULT 0,
    jobs_new INTEGER NOT NULL DEFAULT 0,
    jobs_llm_scored INTEGER NOT NULL DEFAULT 0,
    errors_count INTEGER NOT NULL DEFAULT 0,
    details_json TEXT DEFAULT '{}'
);

-- Every job fetched by a scan, matched or not, so nothing a filter drops is lost for good.
CREATE TABLE IF NOT EXISTS raw_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    company_name TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT DEFAULT '',
    apply_url TEXT DEFAULT '',
    source TEXT NOT NULL,
    posted_at TEXT DEFAULT '',
    reject_reason TEXT NOT NULL DEFAULT '',   -- '' = matched (also in jobs table)
    lead_notes TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_run_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_raw_jobs_reason ON raw_jobs(reject_reason, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_raw_jobs_source ON raw_jobs(source);

CREATE TABLE IF NOT EXISTS meta_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vacancy_research (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    attempts INTEGER NOT NULL,
    next_check_at TEXT NOT NULL,
    last_outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS structured_vacancy_checks (
    posting_key TEXT PRIMARY KEY,
    next_check_at TEXT NOT NULL
);
"""


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    target = db_path or DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> None:
    target = db_path or DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30.0)
    try:
        conn.executescript(SCHEMA_SQL)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "company_tier" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN company_tier TEXT NOT NULL DEFAULT 'mid_market'")
        if "canonical_key" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN canonical_key TEXT NOT NULL DEFAULT ''")
        if "also_seen_on" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN also_seen_on TEXT NOT NULL DEFAULT ''")
        job_columns = {
            "source_url": "", "resolved_via": "", "ignore_reason": "", "posting_key": "",
            "vacancy_state": "unverified", "vacancy_evidence": "", "vacancy_checked_at": "",
            "vacancy_check_error": "", "vacancy_previous_status": "",
            "work_authorisation_signal": "unknown", "work_authorisation_evidence": "",
        }
        for name, default in job_columns.items():
            if name not in cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_canonical ON jobs(canonical_key)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_posting_key ON jobs(posting_key) WHERE posting_key != ''")
        comp_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
        if "slug_probed_at" not in comp_cols:
            conn.execute("ALTER TABLE companies ADD COLUMN slug_probed_at TEXT")
        if "paths_probed_at" not in comp_cols:
            conn.execute("ALTER TABLE companies ADD COLUMN paths_probed_at TEXT")
        if "discovery_retry_at" not in comp_cols:
            conn.execute("ALTER TABLE companies ADD COLUMN discovery_retry_at TEXT NOT NULL DEFAULT ''")
        if "discovery_failures" not in comp_cols:
            conn.execute("ALTER TABLE companies ADD COLUMN discovery_failures INTEGER NOT NULL DEFAULT 0")
        raw_cols = {r[1] for r in conn.execute("PRAGMA table_info(raw_jobs)").fetchall()}
        if "lead_notes" not in raw_cols:
            conn.execute("ALTER TABLE raw_jobs ADD COLUMN lead_notes TEXT NOT NULL DEFAULT ''")
        conn.commit()
    finally:
        conn.close()


def mark_interrupted_runs(conn: sqlite3.Connection) -> None:
    """Called once at server startup: runs left 'running' by a previous server process never finish."""
    conn.execute(
        "UPDATE scrape_runs SET status = 'failed', finished_at=?, errors_count=MAX(errors_count,1), "
        "details_json = '{\"error\": \"interrupted by restart\"}' WHERE status = 'running'",
        (utcnow_iso(),),
    )


def get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """INSERT INTO meta_state(key, value, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
        (key, value, utcnow_iso()),
    )


def has_existing_application(conn: sqlite3.Connection, company_name: str, role_title: str = "") -> tuple[bool, str]:
    """Return (True, status) if the user already applied to this exact role or active company."""
    c_norm = normalize_company_name(company_name)
    r_norm = normalize_role_title(role_title)
    if not c_norm:
        return False, ""
    rows = conn.execute(
        "SELECT role_norm, status FROM applications WHERE company_norm = ?",
        (c_norm,),
    ).fetchall()
    if not rows:
        return False, ""
    for row in rows:
        existing_role = row["role_norm"] or ""
        if r_norm and existing_role and (r_norm == existing_role or r_norm in existing_role or existing_role in r_norm):
            return True, row["status"]
    # Also flag if company had an unspecified role or recent non-terminal application
    for row in rows:
        if not row["role_norm"] or row["status"] in ("applied", "acknowledged", "oa_pending", "interview", "offer"):
            return True, row["status"]
    return False, ""


_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1
)}


def normalize_date_text(raw: str, *, default_year: int = 2026) -> str:
    """Turn tracker/email dates ('11 November 2026, 2:17 pm IST', 'By 29 October 2026',
    '2026-10-20T..', '20/10/2026') into ISO 'YYYY-MM-DD'; returns '' if unparseable."""
    s = (raw or "").strip().lower()
    if not s:
        return ""
    m = re.search(r"(20\d\d)-(\d{1,2})-(\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(20\d\d)\b", s)
    if m:
        return f"{int(m.group(3)):04d}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3})[a-z]*\.?,?\s*(20\d\d)?", s)
    if m and m.group(2) in _MONTHS:
        year = int(m.group(3)) if m.group(3) else default_year
        return f"{year:04d}-{_MONTHS[m.group(2)]:02d}-{int(m.group(1)):02d}"
    m = re.search(r"\b([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(20\d\d)?", s)
    if m and m.group(1) in _MONTHS:
        year = int(m.group(3)) if m.group(3) else default_year
        return f"{year:04d}-{_MONTHS[m.group(1)]:02d}-{int(m.group(2)):02d}"
    return ""


# Later pipeline stages win; terminal outcomes (rejected/offer/withdrawn) are never downgraded
# by an older or generic email such as "thanks for applying".
_APP_STATUS_RANK = {
    "saved": 0, "applied": 1, "acknowledged": 2, "oa_pending": 3, "interview": 4,
    "rejected": 5, "withdrawn": 5, "offer": 6,
}


def upsert_application(conn: sqlite3.Connection, payload: dict[str, Any]) -> int:
    now = utcnow_iso()
    if payload.get("applied_at"):
        payload = {**payload, "applied_at": normalize_date_text(str(payload["applied_at"])) or payload["applied_at"]}
    company_name = (payload.get("company_name") or "").strip()
    role_title = (payload.get("role_title") or "").strip()
    c_norm = normalize_company_name(company_name)
    r_norm = normalize_role_title(role_title)
    dedup_key = payload.get("dedup_key") or f"app|{c_norm}|{r_norm or 'unspecified'}"
    existing = conn.execute("SELECT status FROM applications WHERE dedup_key = ?", (dedup_key,)).fetchone()
    new_rank = _APP_STATUS_RANK.get(payload.get("status", "applied"), 1)
    old_rank = _APP_STATUS_RANK.get(existing["status"], 0) if existing else -1
    conn.execute(
        """
        INSERT INTO applications (
            dedup_key, job_id, company_name, company_norm, role_title, role_norm,
            location, country, apply_url, source, status, resume_used, applied_at,
            last_email_at, gmail_thread_id, gmail_message_id, gmail_link, notes,
            raw_snippet, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dedup_key) DO UPDATE SET
            status = CASE
                WHEN applications.source = 'dashboard' THEN applications.status
                WHEN ? >= ? THEN excluded.status
                ELSE applications.status
            END,
            last_email_at = COALESCE(NULLIF(excluded.last_email_at, ''), applications.last_email_at),
            gmail_thread_id = COALESCE(NULLIF(excluded.gmail_thread_id, ''), applications.gmail_thread_id),
            gmail_message_id = COALESCE(NULLIF(excluded.gmail_message_id, ''), applications.gmail_message_id),
            gmail_link = COALESCE(NULLIF(excluded.gmail_link, ''), applications.gmail_link),
            notes = CASE
                WHEN excluded.notes != '' AND applications.notes = '' THEN excluded.notes
                ELSE applications.notes
            END,
            raw_snippet = COALESCE(NULLIF(excluded.raw_snippet, ''), applications.raw_snippet),
            updated_at = excluded.updated_at
        """,
        (
            dedup_key,
            payload.get("job_id"),
            company_name,
            c_norm,
            role_title or "Role unspecified",
            r_norm,
            payload.get("location", ""),
            payload.get("country", "UK"),
            payload.get("apply_url", ""),
            payload.get("source", "manual"),
            payload.get("status", "applied"),
            payload.get("resume_used", ""),
            payload.get("applied_at") or now,
            payload.get("last_email_at", ""),
            payload.get("gmail_thread_id", ""),
            payload.get("gmail_message_id", ""),
            payload.get("gmail_link", ""),
            payload.get("notes", ""),
            payload.get("raw_snippet", ""),
            now,
            new_rank,
            old_rank,
        ),
    )
    row = conn.execute("SELECT id FROM applications WHERE dedup_key = ?", (dedup_key,)).fetchone()
    return int(row["id"]) if row else 0


def create_run(conn: sqlite3.Connection, run_type: str) -> int:
    cur = conn.execute(
        "INSERT INTO scrape_runs(run_type, status, started_at) VALUES (?, 'running', ?)",
        (run_type, utcnow_iso()),
    )
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    status: str = "completed",
    companies_checked: int = 0,
    jobs_fetched: int = 0,
    jobs_prefiltered: int = 0,
    jobs_new: int = 0,
    jobs_llm_scored: int = 0,
    errors_count: int = 0,
    details: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """UPDATE scrape_runs SET
            status = ?, finished_at = ?, companies_checked = ?, jobs_fetched = ?,
            jobs_prefiltered = ?, jobs_new = ?, jobs_llm_scored = ?,
            errors_count = ?, details_json = ?
           WHERE id = ?""",
        (
            status,
            utcnow_iso(),
            companies_checked,
            jobs_fetched,
            jobs_prefiltered,
            jobs_new,
            jobs_llm_scored,
            errors_count,
            json.dumps(details or {}),
            run_id,
        ),
    )
