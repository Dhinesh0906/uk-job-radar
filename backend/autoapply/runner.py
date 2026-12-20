"""Apply to one job end to end in a visible Chrome window.

    .venv/bin/python -m backend.autoapply.runner --job-id 1163 [--pause-before-submit]

Local Gemma prepares the application. Gemini alone chooses the portal, form, review and delivery
actions. Playwright performs each checked instruction and stops if the DOM changes.
In review mode create APPROVE or ABORT in the private run directory. Overrides stop the review.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import Page, sync_playwright

from backend.autoapply import challenges, gemini, guard, markets, outreach
from backend.autoapply import navigation as nav
from backend.autoapply.browser import ensure_chrome, restart_chrome
from backend.autoapply.context import build_context, fetch_page_text, posting_brand
from backend.autoapply.cover_letter import (
    LetterNeedsReview,
    render_pdf,
    write_cover_letter,
)
from backend.autoapply.eligibility import check_eligibility, role_location
from backend.autoapply.form import Question
from backend.autoapply.gemini_flow import GeminiJourney
from backend.autoapply.research import research_company
from backend.config import DATA_DIR
from backend.db import db_session, upsert_application, utcnow_iso

JOB_TIME_LIMIT_SEC = 35 * 60
RUNS_DIR = DATA_DIR / "apply_runs"


def log(run_dir: Path, msg: str) -> None:
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    with (run_dir / "run.log").open("a") as f:
        f.write(line + "\n")


def _greenhouse_board(job: dict) -> str:
    if not job.get("company_id"):
        return ""
    with db_session() as conn:
        row = conn.execute(
            "SELECT ats_slug FROM companies WHERE id = ? AND ats_type = 'greenhouse'", (job["company_id"],)
        ).fetchone()
    return row["ats_slug"] if row else ""


def application_url(job: dict) -> str:
    url = job["apply_url"]
    # Greenhouse: always use the embedded application form. Job-board pages can be redirected by the
    # company to its own careers site (Squarepoint), but the embed URL always serves the form.
    m = re.search(r"greenhouse\.io/(?!embed)([A-Za-z0-9_-]+)/jobs/(\d+)", url)
    if m and (urlsplit(url).hostname or "").endswith(".greenhouse.io"):
        return f"https://job-boards.greenhouse.io/embed/job_app?for={m.group(1)}&token={m.group(2)}"
    gh = re.search(r"[?&]gh_jid=(\d+)", url)
    if gh:
        board = _greenhouse_board(job)
        if board:
            return f"https://job-boards.greenhouse.io/embed/job_app?for={board}&token={gh.group(1)}"
    return nav.direct_url(url)


def load_job(job_id: int) -> dict:
    with db_session() as conn:
        row = conn.execute(
            """SELECT j.*,c.domain AS company_domain FROM jobs j
               LEFT JOIN companies c ON c.id=j.company_id WHERE j.id=?""",
            (job_id,),
        ).fetchone()
    if not row:
        raise SystemExit(f"job {job_id} not found")
    return dict(row)


def wait_for_review(page: Page, run_dir: Path, questions: list[Question], answers: dict, *, ctx=None) -> bool:
    """Approval is consumed once for this step. New steps always require a fresh approval."""
    log(run_dir, f"PAUSED for review — see {run_dir}/answers.json. Use APPROVE or ABORT")
    until = time.monotonic() + 30 * 60
    while time.monotonic() < until:
        if page.is_closed() or (run_dir / "ABORT").exists():
            return False
        ov = run_dir / "overrides.json"
        if ov.exists():
            (run_dir / "APPROVE").unlink(missing_ok=True)
            log(run_dir, "Review corrections must be checked by Gemini")
            return False
        if (run_dir / "APPROVE").exists():
            (run_dir / "APPROVE").unlink()
            return True
        page.wait_for_timeout(800)
    return False


_CLOSED_PAT = re.compile(
    r"no longer (?:available|open|accepting)|job (?:posting )?(?:has been|was) (?:closed|removed|filled)|"
    r"couldn.t find anything here|position (?:has been )?filled|this job is closed|page not found",
    re.I,
)


def still_eligible(job, run_dir):
    """Recheck immediately before delivery, including applications recorded outside this process."""
    from backend.autoapply.service import (
        _company_key,
        _imported_postings,
        _same_company,
        _url_key,
    )

    if _url_key(job["apply_url"]) in _imported_postings():
        return False

    with db_session() as conn:
        live = conn.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
        if (
            not live
            or live["status"] not in ("new", "saved")
            or live["already_applied_match"]
            or live["sponsorship_signal"] == "explicit_no"
            or role_location(live["location"]) == "non_uk"
            or live["vacancy_state"] not in ("open", "unverified", "", "unresolved")
            or live["vacancy_state"] == "unresolved"
            and job.get("vacancy_state") != "unresolved"
            or live["work_authorisation_signal"] == "explicit_no"
            or any(live[k] != job[k] for k in ("apply_url", "title", "company_name", "location"))
        ):
            return False
        others = conn.execute("""SELECT job_id,company_name,apply_url FROM applications
              UNION SELECT id,company_name,apply_url FROM jobs WHERE status='applied'""").fetchall()
        if any(
            row["job_id"] == job["id"] or _url_key(row["apply_url"]) == _url_key(job["apply_url"])
            for row in others
        ):
            return False
        if _same_company(
            _company_key(job["company_name"]),
            {_company_key(r["company_name"]) for r in others if r["company_name"]},
        ):
            return False
        # Even if a process died between send and database commit, the journal is authoritative.
        has_attempts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='apply_attempts'"
        ).fetchone()
        if has_attempts:
            for (
                row
            ) in conn.execute("""SELECT a.run_dir,a.outcome,j.company_name,j.apply_url FROM apply_attempts a
                                         JOIN jobs j ON j.id=a.job_id WHERE a.run_dir!=''"""):
                directory = Path(row["run_dir"])
                if _url_key(row["apply_url"]) == _url_key(job["apply_url"]) or _same_company(
                    _company_key(job["company_name"]), {_company_key(row["company_name"])}
                ):
                    if (directory / "submission.json").exists() or (
                        row["outcome"] == "running" and directory != run_dir
                    ):
                        return False
    return True


def record_application(job: dict, ctx, run_dir: Path) -> None:
    receipt = run_dir / "submission.json"
    info = json.loads(receipt.read_text()) if receipt.is_file() else {}
    method = (
        "Gmail accepted application email"
        if info.get("channel") == "email"
        else "Employer confirmed web submission"
    )
    if info.get("state") not in ("confirmed", "accepted"):
        raise ValueError("No positive submission evidence")
    with db_session() as conn:
        upsert_application(
            conn,
            {
                "job_id": job["id"],
                "company_name": job["company_name"],
                "role_title": job["title"],
                "location": job["location"],
                "country": markets.NAMES[ctx.country_code],
                "apply_url": job["apply_url"],
                "source": "auto_apply",
                "status": "applied",
                "resume_used": ctx.cv_kind,
                "applied_at": utcnow_iso()[:10],
                "notes": f"{method}. Run log {run_dir.name}",
            },
        )
        conn.execute("UPDATE jobs SET status = 'applied' WHERE id = ?", (job["id"],))


def _apply_in_browser(
    job: dict, ctx, run_dir: Path, pause_before_submit: bool, *, resume=None, web_only=False
) -> str:
    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(ensure_chrome(), timeout=20000)
        except Exception:
            if resume:
                return "needs_you"
            log(run_dir, "Chrome attach failed. Reopening the dedicated bot window")
            browser = p.chromium.connect_over_cdp(restart_chrome(), timeout=20000)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        # Never attach to a tab by URL prefix. Two Greenhouse forms have the same path and different tokens.
        page = challenges.ready_tab(browser, resume) if resume else context.new_page()
        if not page:
            log(run_dir, "STOP — verified tab was edited, submitted, closed or replaced")
            return "needs_you"
        page.set_default_timeout(4500)
        page.set_default_navigation_timeout(35000)
        from backend.autoapply import service

        journey = GeminiJourney(
            ctx,
            run_dir,
            lambda m: log(run_dir, m),
            pause=pause_before_submit,
            review=lambda pg, d, qs, a: wait_for_review(pg, d, qs, a, ctx=ctx),
            deadline=time.monotonic() + JOB_TIME_LIMIT_SEC,
            resume=resume,
            eligible=lambda: still_eligible(job, run_dir),
            cancelled=lambda: service._STATE["run_id"] is not None and service._STATE["stop"],
        )
        if web_only:
            journey.email_enabled = False
        outcome = "needs_you"
        try:
            outcome = journey.start(page, application_url(job))
            if outcome == "applied":
                record_application(job, ctx, run_dir)
                log(run_dir, "SUBMITTED and recorded as applied")
        except InterruptedError:
            log(run_dir, "Stopped by user")
            outcome = "needs_you" if (run_dir / "submission.json").exists() else "aborted"
        except guard.SkipJob as exc:
            log(run_dir, f"STOP — skipping this job: {exc}")
            outcome = "blocked"
        except Exception as exc:
            # Retrying an entire wizard may duplicate a submission or destroy a draft.
            log(
                run_dir,
                f"STOP — browser step failed: {type(exc).__name__} {(str(exc).splitlines() or [''])[0][:120]}",
            )
            if (run_dir / "submission.json").exists():
                outcome = "needs_you"
            elif not journey.history:
                outcome = "error"
        finally:
            active = journey.page or page
            for owned in {page, active, *journey.pages}:
                try:
                    if owned.is_closed():
                        continue
                    if outcome in ("applied", "blocked", "error") or owned != active:
                        owned.close()
                    else:
                        safe = urlsplit(owned.url)
                        log(
                            run_dir,
                            "Leaving this tab open for you: "
                            + urlunsplit(safe._replace(query="", fragment="")),
                        )
                except Exception:
                    pass
        return outcome


def run(
    job_id: int,
    pause_before_submit: bool,
    run_dir_holder: list | None = None,
    *,
    on_start=None,
    resume_dir=None,
    web_target=None,
) -> str:
    if not gemini.enabled() or not gemini.keys_available():
        raise gemini.QuotaExhausted("Gemini is not configured or available. No application started")
    job = load_job(job_id)
    if web_target is not None and (
        resume_dir
        or job["vacancy_state"] != "open"
        or any(job[k] != web_target[k] for k in ("id", "apply_url", "company_name", "title", "location"))
    ):
        return "aborted"
    run_dir = Path(resume_dir) if resume_dir else RUNS_DIR / f"{job_id}-{datetime.now():%Y%m%d-%H%M%S}"
    if not resume_dir:
        run_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    elif run_dir.resolve().parent != RUNS_DIR.resolve():
        raise ValueError("Unrecognised verification directory")
    if run_dir_holder is not None:
        run_dir_holder.append(run_dir)
    if on_start is not None:
        on_start(run_dir)
    log(
        run_dir,
        f"Job {job_id}: {job['title']} @ {job['company_name']} — {urlsplit(application_url(job)).hostname}",
    )
    if not still_eligible(job, run_dir):
        log(run_dir, "STOP — no longer in scope or another application is recorded")
        return "aborted"
    if resume_dir:
        state = challenges.checkpoint(run_dir, job_id)
        (run_dir / "challenge.json").unlink(missing_ok=True)
        if not state or pause_before_submit:
            return "needs_you"
        ctx = build_context(job, job.get("description") or "")
        letter = json.loads((run_dir / "cover_letter.json").read_text())
        ctx.letter_body = "\n\n".join(letter.get("paragraphs") or [])
        ctx.cover_letter_path = str(run_dir / "Cover Letter.pdf")
        if (
            not Path(ctx.cover_letter_path).is_file()
            or state["profile"] != challenges.profile_key(ctx)
            or state.get("letter_hash") != challenges._hash(ctx.letter_body)
            or state.get("documents") != challenges.documents(ctx)
        ):
            log(run_dir, "STOP — candidate, documents or vacancy changed while awaiting verification")
            return "needs_you"
        try:
            return _apply_in_browser(job, ctx, run_dir, False, resume=state)
        finally:
            Path(ctx.cover_letter_path).unlink(missing_ok=True)

    description = job.get("description") or ""
    # Stored descriptions can be partial (Lever keeps requirements in separate lists, Workable
    # stores none), so always read the live job page and use whichever text is fuller.
    metadata = {}
    page_text = fetch_page_text(re.sub(r"/(application|apply)/?$", "", job["apply_url"]), metadata=metadata)
    if len(page_text) > len(description):
        description = page_text
        log(run_dir, f"Read the full job page ({len(description)} chars)")
    if _CLOSED_PAT.search(page_text[:3000]) or outreach.closed(page_text[:18000]):
        log(run_dir, "STOP — the posting is closed / no longer available")
        return "blocked"
    ctx = build_context(job, description)
    ctx.posting_brand = posting_brand(job, metadata)
    if ctx.posting_brand:
        log(run_dir, f"Verified posting brand: {ctx.posting_brand}")
    if not ctx.country_code or (
        page_text
        and markets.countries(job.get("location", ""))
        and not markets.resolve(job.get("location", ""), page_text)
    ):
        log(run_dir, "STOP — missing, conflicting or ambiguous job location")
        return "needs_you"
    # The saved Malaysia preference requests confirmation of the applicable pass minimum.
    if ctx.country_code == "MY" and not ctx.pay:
        log(run_dir, "STOP — Malaysia needs a confirmed salary floor in the Answer Bank")
        guard.note_missing(
            "Malaysia salary",
            "Confirm the applicable monthly minimum before applying",
            job["company_name"],
            job_id,
        )
        return "needs_you"
    log(run_dir, f"Gemma preparing job for {markets.NAMES[ctx.country_code]}")
    log(run_dir, f"CV chosen: {ctx.cv_kind} ({Path(ctx.cv_path).name})")
    elig = check_eligibility(ctx)
    (run_dir / "eligibility.json").write_text(
        json.dumps({"eligible": elig.eligible, "reasons": elig.reasons}, indent=2)
    )
    if not elig.eligible:
        log(run_dir, f"STOP — not eligible: {elig.reasons}")
        return "blocked"
    log(run_dir, "Eligibility check passed")

    ctx.research = research_company(
        ctx.posting_brand or job["company_name"],
        job["title"],
        markets.NAMES[ctx.country_code],
        posting=description,
    )
    log(run_dir, f"Researched company ({ctx.research.count(chr(10)) + 1 if ctx.research else 0} sources)")

    try:
        letter = write_cover_letter(ctx)
    except LetterNeedsReview as exc:
        log(run_dir, f"STOP — {exc}")
        return "needs_you"
    ctx.cover_letter_path = str(render_pdf(ctx, letter, run_dir))
    ctx.letter_body = "\n\n".join(letter.get("paragraphs") or [])
    (run_dir / "cover_letter.json").write_text(json.dumps(letter, indent=2, ensure_ascii=False))
    log(run_dir, f"Cover letter written ({letter.get('word_count')} words) -> {ctx.cover_letter_path}")

    log(run_dir, "Gemma finished. Passing browser, vision, answers and final review to Gemini")
    outcome = "needs_you"
    try:
        outcome = _apply_in_browser(job, ctx, run_dir, pause_before_submit, web_only=web_target is not None)
    except Exception as exc:  # e.g. the user closed the Chrome window mid-run
        log(run_dir, f"Browser session ended unexpectedly: {exc}")
    finally:
        if (run_dir / "challenge.json").exists():
            log(run_dir, "A human check is pending. Temporary letter retained for the same tab")
        else:
            Path(ctx.cover_letter_path).unlink(missing_ok=True)
        log(run_dir, f"Outcome: {outcome}")
    return outcome


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--job-id", type=int, required=True)
    ap.add_argument("--pause-before-submit", action="store_true")
    args = ap.parse_args()
    print(run(args.job_id, args.pause_before_submit))
