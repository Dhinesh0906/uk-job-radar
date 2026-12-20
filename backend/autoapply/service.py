"""Auto Apply runs started from the dashboard: queue selection, a background worker, run history.

One run at a time. A run walks the queue (best score first) and applies until it has `count`
successful applications or the queue is exhausted; ineligible jobs are skipped and remembered so
they never come back. With `review=True` every application pauses before Submit for a reviewer
(APPROVE / ABORT in the attempt's run folder).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, StrictInt

from backend.autoapply import challenges, gemini, guard, markets
from backend.autoapply.eligibility import role_location
from backend.autoapply.llm import PreparationUnavailable
from backend.db import db_session, normalize_company_name, utcnow_iso
from backend.filter_rules import (
    classify_role_cluster,
    is_recruiter_or_training_scheme,
)
from backend.scrapers.vacancy_identity import (
    is_aggregator_url,
    junior_title,
    platform_for,
    posting_key,
)

# Platforms whose forms the bot has been built and tested against; others join as they're proven.
SUPPORTED_PLATFORMS = (
    "greenhouse",
    "ashby",
    "lever",
    "workable",
    "teamtailor",
    "recruitee",
    "pinpoint",
    "bamboohr",
    "breezy",
    "smartrecruiters",
    "personio",
    "rippling",
)
_PLATFORM_SQL = " OR ".join(
    f"apply_url LIKE '%{frag}%'"
    for frag in (
        "greenhouse.io",
        "gh_jid=",
        "ashbyhq.com",
        "lever.co",
        "workable.com",
        "teamtailor.com",
        "recruitee.com",
        "pinpointhq.com",
        "bamboohr.com",
        "breezy.hr",
        "smartrecruiters.com",
        "personio.",
        "rippling.com",
    )
)

# Employer careers sites (not aggregators / Workday): the agent finds and fills the form itself.
_COMPANY_SITE_SQL = (
    "(apply_url LIKE 'http%' AND apply_url NOT LIKE '%adzuna%' AND apply_url NOT LIKE '%jooble%' "
    "AND apply_url NOT LIKE '%gradcracker%' AND apply_url NOT LIKE '%brightnetwork%' "
    "AND apply_url NOT LIKE '%linkedin.com%' AND apply_url NOT LIKE '%indeed.%' "
    "AND apply_url NOT LIKE '%reed.co.uk%' AND apply_url NOT LIKE '%glassdoor%' "
    "AND apply_url NOT LIKE '%warwicktracker%' AND apply_url NOT LIKE '%simplyhired%' "
    "AND apply_url NOT LIKE '%hirly.%' AND apply_url NOT LIKE '%totaljobs%' AND apply_url NOT LIKE '%cv-library%' "
    "AND apply_url NOT LIKE '%monster.%' AND apply_url NOT LIKE '%careerjet%' AND apply_url NOT LIKE '%jobsite.%' "
    "AND apply_url NOT LIKE '%prospects.ac.uk%' AND apply_url NOT LIKE '%targetjobs%' AND apply_url NOT LIKE '%github.com%' "
    "AND apply_url NOT LIKE '%otta.%' AND apply_url NOT LIKE '%welcometothejungle%' AND apply_url NOT LIKE '%instagram%' "
    "AND apply_url NOT LIKE '%foundrole%' AND apply_url NOT LIKE '%toptal.com%' AND apply_url NOT LIKE '%grind.fyi%' "
    "AND apply_url NOT LIKE '%arbeitnow%' AND apply_url NOT LIKE '%studysmarter%' AND apply_url NOT LIKE '%remoteok%' AND apply_url NOT LIKE '%wellfound%' "
    "AND apply_url NOT LIKE '%builtin.%' AND apply_url NOT LIKE '%efinancialcareers%' AND apply_url NOT LIKE '%jobs.ac.uk%')"
)

# Job-board listings (the employer page wasn't confirmed yet). Included at the user's request, queued after
# every direct employer link; the bot follows the board's Apply link to the employer's form. Boards that need
# their own login before forwarding (LinkedIn, Indeed, Glassdoor) stay out.
_JOB_BOARD_SQL = (
    "(apply_url LIKE 'http%' AND apply_url NOT LIKE '%linkedin.com%' AND apply_url NOT LIKE '%indeed.%' "
    "AND apply_url NOT LIKE '%glassdoor%' AND apply_url NOT LIKE '%instagram%' AND apply_url NOT LIKE '%myworkdayjobs.com%')"
)

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {"run_id": None, "stop": False}

router = APIRouter(prefix="/api/auto-apply", tags=["auto-apply"])


def ensure_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS apply_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requested_count INTEGER NOT NULL,
            review_mode INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'running',     -- running|completed|stopped|failed
            started_at TEXT NOT NULL,
            finished_at TEXT DEFAULT '',
            applied INTEGER NOT NULL DEFAULT 0,
            skipped INTEGER NOT NULL DEFAULT 0,
            needs_you INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS apply_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            job_id INTEGER NOT NULL,
            company_name TEXT NOT NULL,
            title TEXT NOT NULL,
            outcome TEXT NOT NULL DEFAULT 'running',    -- running|applied|blocked|needs_you|aborted|error
            run_dir TEXT DEFAULT '',
            started_at TEXT NOT NULL,
            finished_at TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_attempts_job ON apply_attempts(job_id, outcome);
        """
    )


def select_queue(limit: int) -> list[dict[str, Any]]:
    """Best unapplied jobs on supported platforms that no earlier attempt has ruled out."""
    with db_session() as conn:
        ensure_tables(conn)
        rows = conn.execute(
            f"""
            SELECT * FROM jobs
            WHERE status IN ('new', 'saved') AND already_applied_match = 0
              AND sponsorship_signal != 'explicit_no'
              AND work_authorisation_signal != 'explicit_no'
              AND (vacancy_state IN ('open','unverified','') OR (vacancy_state='unresolved' AND {_JOB_BOARD_SQL}))
              AND (({_PLATFORM_SQL}) OR {_COMPANY_SITE_SQL} OR {_JOB_BOARD_SQL})
              AND apply_url NOT LIKE '%myworkdayjobs.com%'
              AND id NOT IN (SELECT job_id FROM apply_attempts WHERE outcome NOT IN ('error', 'error_reset', 'model_unavailable'))
              -- a job that crashed twice is not retried forever
              AND id NOT IN (SELECT job_id FROM apply_attempts WHERE outcome = 'error'
                             GROUP BY job_id HAVING COUNT(*) >= 2)
            ORDER BY
              -- real graduate/junior roles first; mid-level titles last (they mostly fail eligibility)
              CASE
                WHEN lower(title) LIKE '%graduate%' OR lower(title) LIKE '%new grad%' OR lower(title) LIKE '%junior%'
                  OR lower(title) LIKE '%entry%' OR lower(title) LIKE '%early career%' OR lower(title) LIKE '%2027%'
                  OR lower(title) LIKE '%associate%' OR lower(title) LIKE '%trainee%' OR lower(title) LIKE '% i' THEN 0
                WHEN lower(title) LIKE '% ii%' OR lower(title) LIKE '%senior%' OR lower(title) LIKE '%lead%'
                  OR lower(title) LIKE '%staff%' OR lower(title) LIKE '%principal%' THEN 2
                ELSE 1
              END,
              fit_score DESC, discovered_at DESC
            """
        ).fetchall()
        applied_companies, applied_urls = _already_applied(conn)
        site_history = _site_history(conn)

    # Easy, proven application forms first; heavy portals (accounts, wizards) and sites that keep
    # failing go to the back. Within a tier the SQL order (graduate titles, fit score) is kept.
    def priority(r):
        early = junior_title(r["title"])
        tier = _portal_tier(r["apply_url"], site_history)
        technical = bool(
            re.search(r"\b(?:software|developer|ai|ml|data|machine learning|swe)\b", r["title"], re.I)
        )
        return (
            tier == 4,
            not early,
            not technical,
            r["vacancy_state"] != "open",
            not (
                r["sponsorship_signal"] == "explicit_yes"
                or r["sponsorship_signal"] == "licensed_sponsor"
                and "GB" in markets.countries(r["location"])
            ),
            tier,
        )

    rows = sorted(rows, key=priority)
    out = []
    for r in rows:
        if (
            not _is_tech_role(r["title"])
            or role_location(r["location"]) == "non_uk"
            or (
                r["source"] == "company_site"
                and not r["description"]
                and role_location(r["location"]) == "unknown"
                and not (markets.countries(r["title"]) & markets.targets())
            )
            or _is_senior(r["title"])
            or is_recruiter_or_training_scheme(r["company_name"], r["title"], r["description"])
            or not classify_role_cluster(r["title"], early_career=True)[0]
            and not re.search(r"\b(?:SWE|SDE)\b", r["title"], re.I)
            or re.search(
                r"^(?:hire |[“\"]|aws certified )|\b(?:developer portal|certification course|Abu Dhabi|Sydney)\b",
                r["title"],
                re.I,
            )
            or _host(r["apply_url"])
            in {"uk.jobrapido.com", "ukjobboard.co.uk", "dataquest.io", "globalallianceacademy.co.uk"}
        ):
            continue
        # One application per company (many employers ask candidates to apply to one role only),
        # and never the same posting twice even if it was listed under another company name.
        if _url_key(r["apply_url"]) in applied_urls or _same_company(
            _company_key(r["company_name"]), applied_companies
        ):
            continue
        if _company_key(r["company_name"]) in _EXCLUDED_COMPANIES:
            continue
        out.append(dict(r))
        if len(out) >= limit:
            break
    return out


_EASY_PORTALS = (
    "greenhouse.io",
    "gh_jid=",
    "ashbyhq.com",
    "lever.co",
    "workable.com",
    "teamtailor.com",
    "recruitee.com",
    "pinpointhq.com",
    "bamboohr.com",
    "breezy.hr",
    "smartrecruiters.com",
    "personio.",
    "rippling.com",
    "jobvite.com",
    "comeet.com",
    "avature.net",
    "dover.com",
    "jobs.gem.com",
    "workforcenow",
    "applytojob.com",
    "zohorecruit",
    "hibob.com",
    "join.com",
)
_HARD_PORTALS = (
    "oraclecloud.com",
    "successfactors",
    "taleo.net",
    "icims.com",
    "myworkdayjobs.com",
    "wm-jobs.co.uk",
    "tal.net",
    "jobtrain",
    "webitrent",
    "networxrecruitment",
    "eploy",
    "kallidus",
    "selectminds",
    "brassring",
    "peoplefluent",
    ".gov.uk",
    ".ac.uk",
    ".nhs.uk",
    "civilservicejobs",
    "unijobs",
)


def _host(url: str) -> str:
    from urllib.parse import urlparse

    return urlparse(url or "").netloc.lower().removeprefix("www.")


def _site_history(conn) -> dict[str, tuple[int, int]]:
    """Per site: (applied, failed) attempts so far — failed = needs_you or error."""
    out: dict[str, list[int]] = {}
    for row in conn.execute(
        """SELECT j.apply_url, a.outcome FROM apply_attempts a JOIN jobs j ON j.id = a.job_id
           WHERE a.outcome IN ('applied', 'needs_you', 'error')"""
    ).fetchall():
        h = _host(row["apply_url"])
        item = out.setdefault(h, [0, 0])
        item[0 if row["outcome"] == "applied" else 1] += 1
    return {h: (a, f) for h, (a, f) in out.items()}


def _portal_tier(url: str, history: dict[str, tuple[int, int]] | None = None) -> int:
    low = (url or "").lower()
    if is_aggregator_url(url or "") or "github.com" in low:
        return 4
    tier = 0 if any(f in low for f in _EASY_PORTALS) else 2 if any(f in low for f in _HARD_PORTALS) else 1
    applied, failed = (history or {}).get(_host(url), (0, 0))
    if failed >= 2 and applied == 0:
        tier += 2  # this site keeps beating the bot: try everything else first
    elif applied and tier > 0:
        tier -= 1  # proven site
    return tier


_SENIOR_TITLE = re.compile(
    r"\b(senior|sr\.?|lead|staff|principal|head of|manager|director)\b|\bii\b|\biii\b", re.I
)


# Only technology roles: the role classifier sometimes files "Trainee Product Developer, Womenswear" under
# software because of the word "Developer".
_TECH_TITLE = re.compile(
    r"\b(software|developer|engineer(?:ing)?|programmer|data|machine learning|ml|ai|artificial intelligence|"
    r"deep learning|computer vision|nlp|llm|quant\w*|analytics?|scientist|research(?:er)?|cloud|devops|sre|"
    r"platform|backend|back-end|frontend|front-end|full[- ]?stack|web|mobile|ios|android|embedded|firmware|"
    r"cyber|security|it|technology|technical|tech|digital|systems?|infrastructure|automation|qa|test(?:ing)?|"
    r"sdet|swe|sde|mle|algorithms?|robotics|computing|computer|database|networks?|python|java|blockchain)\b",
    re.I,
)
_NON_TECH_TITLE = re.compile(
    r"\b(womenswear|menswear|fashion|garment|apparel|textile|merchandis\w*|buyer|retail|store manager|"
    r"marketing|recruit(?:er|ment)|human resources|accountan\w*|tax|legal|paralegal|nurse|teacher|chef|"
    r"warehouse|driver|customer service|receptionist|copywriter|sales (?:executive|assistant|associate|advisor))\b",
    re.I,
)


def _is_tech_role(title: str) -> bool:
    return bool(_TECH_TITLE.search(title or "")) and not _NON_TECH_TITLE.search(title or "")


def _is_senior(title: str) -> bool:
    return bool(_SENIOR_TITLE.search(title or ""))


# Companies the user asked the bot to skip entirely.
_EXCLUDED_COMPANIES = {"reply"}


def _company_key(name: str) -> str:
    """Normalized name without spaces: "ELEVEN LABS LTD" and "ElevenLabs" -> "elevenlabs"."""
    return normalize_company_name(name).replace(" ", "")


def _same_company(key: str, applied: set[str]) -> bool:
    if not key:
        return False
    for other in applied:
        shorter, longer = sorted((key, other), key=len)
        if shorter == longer or len(shorter) >= 4 and longer.startswith(shorter):  # "nevis" vs "neviswealth"
            return True
    return False


def _url_key(url: str) -> str:
    from urllib.parse import urlsplit

    from backend.autoapply.navigation import vacancy_id

    raw = url or ""
    if (key := vacancy_id(raw)) and key[0] == "greenhouse":
        return "greenhouse:" + key[1]
    parsed = urlsplit(raw)
    path = parsed.path.rstrip("/").removesuffix("/application").removesuffix("/apply")
    return (posting_key(parsed._replace(path=path).geturl()) or raw).strip().lower()


def _imported_postings() -> set[str]:
    """Keep exact submitted URLs even when a later tracker import replaced the URL with a blank."""
    from backend.config import DATA_DIR

    path = DATA_DIR / "imports" / "application_log.md"
    if not path.is_file():
        return set()
    result = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        cols = [s.strip() for s in line.strip().strip("|").split("|")]
        if len(cols) < 5 or not cols[0].isdigit():
            continue
        status = cols[4]
        if re.search(
            r"\b(?:not (?:submitted|applied)|did not apply|planned|draft|pending submission)\b", status, re.I
        ):
            continue
        if not re.search(
            r"\b(?:submitted|applied|received|confirmed|rejected|acknowledged|interview|assessment|withdrawn|unsuccessful)\b",
            status,
            re.I,
        ):
            continue
        for url in re.findall(r"\]\((https?://[^\s)]+)\)", cols[2]):
            if urlsplit(url).hostname not in {"mail.google.com", "gmail.com"}:
                result.add(_url_key(url))
    return result


def _already_applied(conn, days: int = 60) -> tuple[set[str], set[str]]:
    rows = conn.execute(
        f"""
        SELECT company_name, apply_url FROM applications WHERE applied_at >= date('now', '-{days} days')
        UNION SELECT company_name, apply_url FROM jobs WHERE status = 'applied'
        UNION SELECT j.company_name, j.apply_url FROM applications a JOIN jobs j ON j.id = a.job_id
        """
    ).fetchall()
    # Postings already tried and ruled out (any duplicate listing of the same link is skipped too).
    tried = conn.execute(
        "SELECT j.apply_url FROM apply_attempts t JOIN jobs j ON j.id = t.job_id WHERE t.outcome NOT IN ('error', 'error_reset','model_unavailable')"
    ).fetchall()
    companies = {_company_key(r[0]) for r in rows if r[0]}
    urls = {_url_key(r[1]) for r in rows if r[1]} | {_url_key(r[0]) for r in tried if r[0]}
    urls.update(_imported_postings())
    urls.update(
        _url_key(row[0]) for row in conn.execute("SELECT apply_url FROM applications WHERE apply_url!=''")
    )
    return companies, urls


def _keep_awake():
    """Stop the Mac idle-sleeping mid-run (a sleeping Mac freezes the bot and the local model)."""
    import shutil
    import subprocess

    if shutil.which("caffeinate"):
        return subprocess.Popen(["caffeinate", "-i", "-m", "-s"])
    return None


def verified_waiting_job():
    """Return only a solved, untouched application in the original bot tab."""
    from backend.autoapply.runner import RUNS_DIR

    pending = []
    with db_session() as conn:
        rows = conn.execute("""SELECT j.*,t.run_dir AS resume_directory FROM apply_attempts t JOIN jobs j ON j.id=t.job_id
                        WHERE t.outcome='needs_you' AND t.run_dir!='' AND j.status IN ('new','saved')
                        AND j.already_applied_match=0 AND j.sponsorship_signal!='explicit_no'
                        AND t.id=(SELECT max(b.id) FROM apply_attempts b WHERE b.job_id=t.job_id)
                        ORDER BY t.id DESC LIMIT 60""").fetchall()
    for row in rows:
        directory = Path(row["resume_directory"])
        if directory.resolve().parent != RUNS_DIR.resolve():
            continue
        if state := challenges.checkpoint(directory, row["id"]):
            pending.append((dict(row), state))
    return challenges.available(pending) if pending else None


def web_targets(ids: list[int]) -> tuple[dict[str, Any], ...]:
    """Freeze an ordered set of direct, open ATS vacancies after normal queue checks."""
    if (
        not 1 <= len(ids) <= 200
        or any(type(i) is not int or i <= 0 for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("Use distinct positive job IDs (1–200 jobs)")
    from backend.autoapply.observation import broker
    from backend.autoapply.runner import RUNS_DIR, still_eligible

    wanted = set(ids)
    eligible = {j["id"]: j for j in select_queue(1_000_000) if j["id"] in wanted}
    companies = set()
    urls = set()
    for i in ids:
        j = eligible.get(i)
        if not j or j["vacancy_state"] != "open" or not still_eligible(j, RUNS_DIR):
            raise ValueError(f"Job {i} is not open and eligible")
        url = j["apply_url"]
        key = _company_key(j["company_name"])
        if not platform_for(url) or broker(url) or not url.startswith("https://"):
            raise ValueError(f"Job {i} needs a direct recruitment portal URL")
        if _same_company(key, companies) or _url_key(url) in urls:
            raise ValueError("Use different employers and postings")
        companies.add(key)
        urls.add(_url_key(url))
    return tuple(eligible[i] for i in ids)


def _worker(
    run_id: int,
    count: int,
    review: bool,
    max_attempts: int | None = None,
    web_jobs: tuple[dict, ...] | None = None,
) -> None:
    from backend.autoapply.runner import run as apply_one

    awake = _keep_awake()
    applied = skipped = needs_you = 0
    status = "completed"
    try:
        tried: set[int] = set()
        companies = set()
        while applied < count and not _STATE["stop"] and (max_attempts is None or len(tried) < max_attempts):
            resume = None if web_jobs is not None or review or max_attempts else verified_waiting_job()
            if resume and not resume.get("resume_directory"):
                resume = None
            if web_jobs is not None:
                if len(tried) >= len(web_jobs):
                    break
                job = web_jobs[len(tried)]
                if job["id"] in tried:
                    raise ValueError("Duplicate web job")
            elif resume:
                job = resume
            else:
                queue = [
                    j
                    for j in select_queue(200 if max_attempts else count * 4)
                    if j["id"] not in tried
                    and (not max_attempts or _company_key(j["company_name"]) not in companies)
                ]
                if not queue:
                    break
                job = queue[0]
            tried.add(job["id"])
            companies.add(_company_key(job["company_name"]))
            with db_session() as conn:
                attempt_id = conn.execute(
                    "INSERT INTO apply_attempts (run_id, job_id, company_name, title, started_at) VALUES (?, ?, ?, ?, ?)",
                    (run_id, job["id"], job["company_name"], job["title"], utcnow_iso()),
                ).lastrowid
            holder: list = []
            gemini.CURRENT_JOB["job_id"] = job["id"]
            try:

                def remember_path(path):
                    with db_session() as con:
                        con.execute("UPDATE apply_attempts SET run_dir=? WHERE id=?", (str(path), attempt_id))

                outcome = apply_one(
                    job["id"],
                    pause_before_submit=review,
                    run_dir_holder=holder,
                    on_start=remember_path,
                    resume_dir=job.get("resume_directory"),
                    **({"web_target": job} if web_jobs is not None else {}),
                )
            except PreparationUnavailable as exc:
                print(f"[auto-apply] {exc} — stopping the run", flush=True)
                outcome, status = "model_unavailable", "gemma_unavailable"
                _STATE["stop"] = True
            except gemini.Unavailable as exc:
                print(f"[auto-apply] {exc} — stopping the run", flush=True)
                outcome = "model_unavailable"
                status = "quota_exhausted" if isinstance(exc, gemini.QuotaExhausted) else "gemini_unavailable"
                _STATE["stop"] = True
            except guard.SkipJob as exc:  # safety net: a skip raised outside the browser loop
                print(f"[auto-apply] job {job['id']} skipped: {exc}", flush=True)
                outcome = "blocked"
            except Exception as exc:  # keep the run going; this job can be retried next run
                outcome = "error"
                print(f"[auto-apply] job {job['id']} crashed: {exc}", flush=True)
            if (
                outcome in {"error", "model_unavailable"}
                and holder
                and any(
                    (Path(holder[0]) / marker).is_file()
                    for marker in ("submission.json", "interaction.started")
                )
            ):
                outcome = "needs_you"
            if outcome == "applied":
                applied += 1
            elif outcome == "blocked":
                skipped += 1
                with db_session() as conn:
                    conn.execute(
                        "UPDATE jobs SET status = 'ignored' WHERE id = ? AND status IN ('new','saved')",
                        (job["id"],),
                    )
                    # A role-level restriction is not evidence that every job at the company is closed.
            elif outcome in ("needs_you", "aborted"):
                needs_you += 1
            with db_session() as conn:
                conn.execute(
                    "UPDATE apply_attempts SET outcome = ?, run_dir = ?, finished_at = ? WHERE id = ?",
                    (outcome, str(holder[0]) if holder else "", utcnow_iso(), attempt_id),
                )
                conn.execute(
                    "UPDATE apply_runs SET applied = ?, skipped = ?, needs_you = ? WHERE id = ?",
                    (applied, skipped, needs_you, run_id),
                )
        if _STATE["stop"] and status not in {"quota_exhausted", "gemma_unavailable", "gemini_unavailable"}:
            status = "stopped"
    except Exception as exc:
        status = "failed"
        print(f"[auto-apply] run {run_id} failed: {exc}", flush=True)
    finally:
        with db_session() as conn:
            conn.execute(
                "UPDATE apply_runs SET status = ?, finished_at = ?, applied = ?, skipped = ?, needs_you = ? WHERE id = ?",
                (status, utcnow_iso(), applied, skipped, needs_you, run_id),
            )
        _STATE.update(run_id=None, stop=False)
        try:
            from backend.autoapply.report import write_daily_report

            write_daily_report()
        except Exception as exc:
            print(f"[auto-apply] daily report failed: {exc}", flush=True)
        if awake is not None:
            awake.terminate()  # let the Mac sleep normally again
        _LOCK.release()


_SPONSOR_BLOCK = ("sponsor", "right to work", "authori", "without restriction", "citizen")


def _ignore_company_if_no_sponsorship(conn, job: dict[str, Any], run_dir) -> None:
    """A company that won't sponsor on one listing won't on its duplicates either (Data Intellect x4)."""
    try:
        reasons = " ".join(
            json.loads((Path(run_dir) / "eligibility.json").read_text()).get("reasons", [])
        ).lower()
    except Exception:
        return
    if not any(k in reasons for k in _SPONSOR_BLOCK):
        return
    key = _company_key(job["company_name"])
    for row in conn.execute("SELECT id, company_name FROM jobs WHERE status IN ('new', 'saved')").fetchall():
        if _same_company(_company_key(row[1]), {key}):
            conn.execute("UPDATE jobs SET status = 'ignored' WHERE id = ?", (row[0],))


def start_run(
    count: int, review: bool, *, max_attempts: int | None = None, web_jobs: tuple[dict, ...] | None = None
) -> dict[str, Any]:
    if not gemini.enabled() or not gemini.keys_available():
        return {"ok": False, "message": "Gemini is unavailable. No application was started."}
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "message": f"Run #{_STATE['run_id']} is already in progress."}
    with db_session() as conn:
        ensure_tables(conn)
        conn.execute(
            "UPDATE apply_runs SET status = 'failed', finished_at = ? WHERE status = 'running'",
            (utcnow_iso(),),
        )
        run_id = conn.execute(
            "INSERT INTO apply_runs (requested_count, review_mode, started_at) VALUES (?, ?, ?)",
            (count, 1 if review else 0, utcnow_iso()),
        ).lastrowid
    _STATE.update(run_id=run_id, stop=False)
    try:
        from backend.autoapply.browser import prune_tabs

        prune_tabs(keep=10)  # tabs left for the user pile up over days: keep the newest 10
    except Exception:
        pass
    threading.Thread(
        target=_worker,
        args=(run_id, count, review, max_attempts, web_jobs),
        daemon=True,
        name=f"auto-apply-{run_id}",
    ).start()
    return {
        "ok": True,
        "run_id": run_id,
        "message": f"Auto Apply run #{run_id} started for {count} applications.",
    }


# ---- unattended schedule ------------------------------------------------------------------------
# The server calls scheduled_tick() every 10 minutes: it starts a run whenever nothing is running, the
# daily cap isn't reached, Gemini has quota and the queue has jobs. A hung job restarts the server.
SCHEDULE_ENABLED = os.getenv("AUTO_APPLY_SCHEDULE", "0") == "1"
DAILY_CAP = int(os.getenv("AUTO_APPLY_DAILY_CAP", "30"))
RUN_BATCH = int(os.getenv("AUTO_APPLY_BATCH", "8"))
COOLDOWN = timedelta(minutes=int(os.getenv("AUTO_APPLY_COOLDOWN_MIN", "15")))
HUNG_AFTER = timedelta(minutes=75)
_IST = ZoneInfo("Asia/Kolkata")


def _parse_ts(value: str) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(value).replace(" ", "T"))
    except Exception:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def applied_today(conn) -> int:
    midnight = datetime.now(_IST).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return conn.execute(
        "SELECT COUNT(*) FROM apply_attempts WHERE outcome = 'applied' AND started_at >= ?",
        (midnight.isoformat(),),
    ).fetchone()[0]


def recover_interrupted() -> None:
    """After a restart: attempts/runs that were mid-flight can't continue — close them out."""
    with db_session() as conn:
        ensure_tables(conn)
        now = utcnow_iso()
        # A browser crash after clicking Submit is ambiguous. Never put that vacancy back on the queue.
        for row in conn.execute(
            "SELECT id, job_id, run_dir FROM apply_attempts WHERE outcome='running'"
        ).fetchall():
            recorded = conn.execute(
                "SELECT 1 FROM applications WHERE job_id=? AND status='applied'", (row["job_id"],)
            ).fetchone()
            pending = row["run_dir"] and any(
                (Path(row["run_dir"]) / name).is_file() for name in ("submission.json", "interaction.started")
            )
            outcome = "applied" if recorded else "needs_you" if pending else "error"
            conn.execute(
                "UPDATE apply_attempts SET outcome=?, finished_at=? WHERE id=?", (outcome, now, row["id"])
            )
        conn.execute("""UPDATE apply_runs SET
                     applied=(SELECT count(*) FROM apply_attempts WHERE run_id=apply_runs.id AND outcome='applied'),
                     needs_you=(SELECT count(*) FROM apply_attempts WHERE run_id=apply_runs.id AND outcome IN ('needs_you','aborted'))
                     WHERE status='running'""")
        conn.execute(
            "UPDATE apply_runs SET status = 'failed', finished_at = ? WHERE status = 'running'", (now,)
        )


_LAST_PRUNE: dict[str, str] = {"day": ""}


def prune_old_runs(days: int = 21) -> int:
    """Delete screenshots from run folders older than `days` (keeps run.log, audit.json, answers and the
    submitted.png proof), so weeks of unattended runs don't fill the disk."""
    import time as _time

    from backend.autoapply.runner import RUNS_DIR

    cutoff = _time.time() - days * 86400
    removed = 0
    for d in RUNS_DIR.glob("*-*"):
        try:
            if not d.is_dir() or d.stat().st_mtime > cutoff:
                continue
            if d.is_symlink():
                continue
            proof = {"submitted.png"}
            if (d / "submission.json").is_file() and (d / "vision.jsonl").is_file():
                proof.update(
                    f"vision-{idx:04d}.jpg"
                    for idx, v in _vision_index(d).items()
                    if v["action"] == "confirmed" and v["state"] == "executed"
                )
            for f in list(d.glob("*.png")) + list(d.glob("*.jpg")):
                if f.name not in proof:
                    f.unlink()
                    removed += 1
        except Exception:
            continue
    return removed


def scheduled_tick() -> str:
    if not SCHEDULE_ENABLED:
        return "disabled"
    today = datetime.now(_IST).strftime("%Y-%m-%d")
    if _LAST_PRUNE["day"] != today:
        _LAST_PRUNE["day"] = today
        try:
            prune_old_runs()
        except Exception:
            pass
    try:
        from backend.autoapply.report import email_daily_report_if_due

        email_daily_report_if_due()
    except Exception as exc:
        print(f"[auto-apply] daily email failed: {exc}", flush=True)
    now = datetime.now(timezone.utc)
    with db_session() as conn:
        ensure_tables(conn)
        running = conn.execute(
            "SELECT started_at FROM apply_attempts WHERE outcome = 'running' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if _STATE["run_id"] is not None:
            started = _parse_ts(running[0]) if running else None
            if started and now - started > HUNG_AFTER:
                # A Playwright call stuck forever can't be cancelled from here: restart the server
                # (launchd KeepAlive brings it straight back; recover_interrupted() cleans up).
                print(
                    f"[auto-apply] job running since {started:%H:%M} UTC looks hung — restarting the server",
                    flush=True,
                )
                os._exit(3)
            return "running"
        last = conn.execute("SELECT status, finished_at FROM apply_runs ORDER BY id DESC LIMIT 1").fetchone()
        if last is not None:
            finished = _parse_ts(last["finished_at"])
            if finished and now - finished < COOLDOWN:
                return "cooldown"
        done = applied_today(conn)
    if done >= DAILY_CAP:
        return "daily cap reached"
    if not gemini.enabled() or not gemini.keys_available():
        return "gemini quota resting"
    if not select_queue(1) and not verified_waiting_job():
        return "queue empty"
    result = start_run(max(1, min(RUN_BATCH, DAILY_CAP - done)), review=False)
    return "started" if result.get("ok") else result.get("message", "not started")


@router.get("/schedule")
def api_schedule() -> dict[str, Any]:
    with db_session() as conn:
        ensure_tables(conn)
        done = applied_today(conn)
    return {
        "enabled": SCHEDULE_ENABLED,
        "filler_version": "gemini-vision-4",
        "preparation_model": "Gemma",
        "browser_model": "Gemini",
        "application_countries": sorted(markets.targets()),
        "authorised_countries": ["IN"],
        "email_applications": os.getenv("AUTO_APPLY_EMAIL_APPLICATIONS", "1") != "0",
        "daily_cap": DAILY_CAP,
        "applied_today": done,
        "batch": RUN_BATCH,
        "gemini_keys_available": gemini.keys_available() if gemini.enabled() else None,
        "queue_size": len(select_queue(200)),
    }


@router.get("/report")
def api_report(day: str = "") -> dict[str, Any]:
    from backend.autoapply.report import write_daily_report

    path = write_daily_report(day or None)
    return {"path": str(path), "markdown": path.read_text()}


class RunRequest(BaseModel):
    count: int = 5
    review: bool = False
    max_attempts: int | None = None


@router.post("/run")
def api_start_run(body: RunRequest) -> dict[str, Any]:
    maximum = max(1, min(body.max_attempts, 200)) if body.max_attempts is not None else None
    with db_session() as conn:
        ensure_tables(conn)
        remaining = DAILY_CAP - applied_today(conn)
    if remaining <= 0:
        return {"ok": False, "message": "Daily application cap reached"}
    return start_run(max(1, min(body.count, 200, remaining)), body.review, max_attempts=maximum)


class WebRunRequest(BaseModel):
    job_ids: list[StrictInt]


@router.post("/run-web")
def api_run_web(body: WebRunRequest, request: Request) -> dict[str, Any]:
    """A manual, exact-list web run. No replacement vacancies, old tabs or outgoing emails."""
    if (
        not request.client
        or request.client.host not in {"::1", "127.0.0.1"}
        or request.url.hostname not in {"::1", "127.0.0.1", "localhost"}
    ):
        raise HTTPException(403, "Local requests only")
    if request.headers.get("origin", str(request.base_url).rstrip("/")) != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "Same-origin requests only")
    count = len(body.job_ids)
    with db_session() as conn:
        ensure_tables(conn)
        if count > DAILY_CAP - applied_today(conn):
            return {"ok": False, "message": "Requested batch exceeds the remaining daily cap"}
    try:
        batch = web_targets(body.job_ids)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    return start_run(count, False, max_attempts=count, web_jobs=batch)


@router.post("/stop")
def api_stop() -> dict[str, Any]:
    if _STATE["run_id"] is None:
        return {"ok": False, "message": "No run in progress."}
    _STATE["stop"] = True
    return {"ok": True, "message": "Stopping before the next browser action."}


@router.get("/missing-facts")
def api_missing_facts() -> dict[str, Any]:
    """Questions the answer bank couldn't answer (or the audit flagged), most frequent first."""
    from backend.autoapply.guard import missing_facts_summary

    return {"items": missing_facts_summary()}


@router.get("/queue")
def api_queue(count: int = 10) -> dict[str, Any]:
    return {"items": select_queue(max(1, min(count, 200))), "platforms": list(SUPPORTED_PLATFORMS)}


def attempt_progress(run_dir: str) -> dict[str, Any] | None:
    """Publish counts and a short stop reason only. Keep answers and documents on disk."""
    if not run_dir:
        return None
    directory = Path(run_dir)
    try:
        rows = json.loads((directory / "steps.json").read_text())
        if not isinstance(rows, list) or not rows:
            return None
        last = rows[-1]
        completed = [row for row in rows if row.get("event") == "Verified form"]
        checked = len(completed)
        # Once delivery starts the original form may still be visible while the site
        # processes it. Those observations describe the same step, never a new one.
        if (
            not (directory / "submission.json").is_file()
            and last.get("event") != "Employer confirmed web application"
        ):
            for row in reversed(rows):
                if row.get("event") == "Verified form":
                    break
                if row.get("event") == "Gemini inspecting the page":
                    if row.get("fields", 0):
                        completed.append(row)
                    break
        photos = max((r.get("photo", 0) for r in rows if isinstance(r.get("photo"), int)), default=0)
        if photos:
            photos = sum(1 for p in directory.glob("vision-[0-9][0-9][0-9][0-9].jpg") if p.is_file())
        reason = str(last.get("reason", ""))
        reason = re.sub(r"[\w.+-]+@[\w.-]+|\+?\d[\d ().-]{7,}\d", "[private]", reason)
        reason = re.sub(r"answered [^:]+ but ", "answer disagreed with ", reason)
        channel = "email" if any(r.get("channel") == "email" for r in rows) else "web"
        return {
            "phase": last["event"],
            "repair_decisions": sum(r.get("event") == "Gemini choosing a repair" for r in rows),
            "verified_repairs": sum(r.get("event") == "Recovery verified" for r in rows),
            "reason": reason[:220],
            "channel": channel,
            "steps": checked,
            "photos": photos,
            "required": sum(row["required"] for row in completed),
            "required_verified": sum(row.get("required_verified", 0) for row in completed),
            "fields": sum(row["fields"] for row in completed),
            "verified": sum(row["verified"] for row in completed),
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


@router.get("/runs")
def api_runs() -> dict[str, Any]:
    with db_session() as conn:
        ensure_tables(conn)
        runs = [
            dict(r) for r in conn.execute("SELECT * FROM apply_runs ORDER BY id DESC LIMIT 20").fetchall()
        ]
        for r in runs:
            r["attempts"] = [
                dict(a)
                for a in conn.execute(
                    "SELECT * FROM apply_attempts WHERE run_id = ? ORDER BY id", (r["id"],)
                ).fetchall()
            ]
    for run in runs:
        for attempt in run["attempts"]:
            attempt["progress"] = attempt_progress(attempt["run_dir"])
    return {"active_run_id": _STATE["run_id"], "runs": runs}


def _vision_folder(request: Request, attempt_id: int):
    """Photos are available only to the dashboard on this Mac, even when the parent app uses CORS."""
    from backend.autoapply.runner import RUNS_DIR

    local = {"127.0.0.1", "localhost", "::1"}
    if (
        not request.client
        or request.client.host not in local
        or request.url.hostname not in local
        or request.headers.get("sec-fetch-site", "same-origin") not in {"none", "same-origin"}
    ):
        raise HTTPException(403, "Local dashboard only")
    for name in ("origin", "referer"):
        if request.headers.get(name):
            origin = urlsplit(request.headers[name])
            if origin.netloc != request.url.netloc or origin.scheme != request.url.scheme:
                raise HTTPException(403, "Local dashboard only")
    with db_session() as conn:
        row = conn.execute("SELECT job_id,run_dir FROM apply_attempts WHERE id=?", (attempt_id,)).fetchone()
    if not row or not row["run_dir"]:
        raise HTTPException(404, "No saved step")
    path = Path(row["run_dir"])
    if (
        not path.is_absolute()
        or path.is_symlink()
        or path.resolve().parent != RUNS_DIR.resolve()
        or not re.fullmatch(rf"{int(row['job_id'])}-\d{{8}}-\d{{6}}", path.name)
    ):
        raise HTTPException(404, "No saved step")
    return path


def _private_read(path, limit):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            st = os.fstat(stream.fileno())
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and 0 < st.st_size <= limit:
                data = stream.read(limit + 1)
                if len(data) <= limit:
                    return data
    except OSError:
        pass
    raise HTTPException(404, "No saved step")


_PRIVACY = {
    "Cache-Control": "private, no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}


def _vision_index(folder):
    entries = {}
    for line in _private_read(folder / "vision.jsonl", 1024 * 1024).splitlines():
        try:
            record = json.loads(line)
            idx = record["step"]
            if (
                type(idx) is int
                and 0 < idx < 10000
                and re.fullmatch(r"[a-f0-9]{64}", record["sha256"])
                and re.fullmatch("[a-z]{0,20}", record["action"])
                and re.fullmatch("[a-z]{1,20}", record["state"])
            ):
                entries[idx] = {k: record[k] for k in ("step", "state", "action", "sha256")}
        except (KeyError, ValueError, TypeError):
            continue
    return entries


@router.get("/attempts/{attempt_id}/vision")
def vision_steps(attempt_id: int, request: Request, response: Response):
    folder = _vision_folder(request, attempt_id)
    entries = _vision_index(folder)
    response.headers.update(_PRIVACY)
    return {
        "steps": [
            {k: v for k, v in entries[idx].items() if k != "sha256"}
            for idx in sorted(entries)
            if (folder / f"vision-{idx:04d}.jpg").is_file()
        ]
    }


@router.get("/attempts/{attempt_id}/vision/{step}")
def vision_image(attempt_id: int, step: int, request: Request):
    folder = _vision_folder(request, attempt_id)
    entry = _vision_index(folder).get(step)
    if not entry:
        raise HTTPException(404, "No saved step")
    data = _private_read(folder / f"vision-{step:04d}.jpg", 10 * 1024 * 1024)
    if not data.startswith(b"\xff\xd8") or hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise HTTPException(404, "No verified observation")
    return Response(content=data, media_type="image/jpeg", headers=_PRIVACY)
