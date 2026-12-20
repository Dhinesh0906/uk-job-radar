"""Track seven UK days with completed Job Radar scans against the live database."""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.config import DAILY_JOB_TARGET, DATA_DIR
from backend.db import db_session, init_db
from backend.filter_rules import evaluate_job_deterministically
from backend.scrapers.vacancy_identity import is_aggregator_url

UK = ZoneInfo("Europe/London")
STATE_FILE = DATA_DIR / "sustained-scan-test.json"
REPORT_FILE = DATA_DIR / "sustained-scan-test.md"


def write_file(path: Path, content: str) -> None:
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text(content, encoding="utf-8")
    pending.replace(path)


def start_test() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    init_db()
    now = datetime.now(UK)
    with db_session() as conn:
        total, max_id = conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM jobs").fetchone()
    test = {
        "created_at": now.isoformat(),
        "first_day": (now.date() + timedelta(days=1)).isoformat(),
        "days": 7,
        "target": DAILY_JOB_TARGET,
        "baseline_jobs": total,
        "baseline_max_id": max_id,
        "closed_days": {},
    }
    write_file(STATE_FILE, json.dumps(test, indent=2) + "\n")
    return test


def utc_midnight(day: date) -> str:
    return datetime.combine(day, time.min, tzinfo=UK).astimezone(timezone.utc).isoformat()


def day_result(day: date, baseline_id: int, target: int, current_day: bool) -> dict:
    start = utc_midnight(day)
    end = utc_midnight(day + timedelta(days=1))
    with db_session() as conn:
        rows = conn.execute(
            """SELECT company_name, title, location, description, posted_at, apply_url
               FROM jobs WHERE id > ? AND discovered_at >= ? AND discovered_at < ?
                 AND status != 'ignored' AND vacancy_state='open' AND source != 'instagram'""",
            (baseline_id, start, end),
        ).fetchall()
        completed, failed = conn.execute(
            """SELECT COUNT(*) FILTER (WHERE status = 'completed'), COUNT(*) FILTER (WHERE status = 'failed')
               FROM scrape_runs WHERE finished_at >= ? AND finished_at < ?
                 AND run_type IN ('full_daily', 'coverage_scan', 'manual_scan', 'research_scan')""",
            (start, end),
        ).fetchone()

    matches = []
    for row in rows:
        if is_aggregator_url(row["apply_url"]):
            continue
        decision = evaluate_job_deterministically(
            company_name=row["company_name"], title=row["title"], location=row["location"],
            description=row["description"], default_uk_location=True,
        )
        if decision.matched:
            matches.append(row)
    posted = 0
    for row in matches:
        try:
            when = datetime.fromisoformat(row["posted_at"])
        except (TypeError, ValueError):
            continue
        if when.tzinfo is not None:
            when = when.astimezone(UK)
        posted += when.date() == day
    if current_day:
        status = "In progress"
    elif not completed:
        status = "No completed scan"
    else:
        status = "Met" if len(matches) >= target else "Below target"
    return {"jobs": len(matches), "source_dated_today": posted, "completed": completed, "failed": failed, "status": status}


def update_report(test: dict, *, today: date | None = None) -> bool:
    first = date.fromisoformat(test["first_day"])
    today = today or datetime.now(UK).date()
    closed = test["closed_days"]
    header = [
        "# UK Job Radar sustained coverage test",
        "",
        f"**Goal** — at least {test['target']} distinct, in-scope UK vacancies on each of {test['days']} days with a completed scan.",
        f"**First eligible day** — {first:%d %B %Y}, Europe/London. Days without a completed scan do not use a test day.",
        f"**Baseline** — {test['baseline_jobs']} saved job rows. The setup day and its warm-up scan are excluded.",
        "",
        "Counts cover software, AI/ML, data and technical graduate roles with a verified open UK employer posting. The source-date column reports the date supplied by the source, where available.",
        "",
        "| UK date | First added | Source dated that day | Completed scans | Failed scans | Result |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    changed = False
    completed_days = 0
    met = 0
    if today < first:
        header.append(f"| {first.isoformat()} | — | — | — | — | Pending |")
    for offset in range(max(0, (today - first).days + 1)):
        day = first + timedelta(days=offset)
        key = day.isoformat()
        result = closed.get(key)
        if result is None:
            result = day_result(day, test["baseline_max_id"], test["target"], day == today)
            if day < today:
                closed[key] = result
                changed = True
        header.append(f"| {key} | {result['jobs']} | {result['source_dated_today']} | {result['completed']} | {result['failed']} | {result['status']} |")
        if day < today and result["completed"]:
            completed_days += 1
            met += result["status"] == "Met"
            if completed_days >= test["days"]:
                break
    header.extend(["", f"**Test days completed** — {completed_days} of {test['days']}. **Days meeting the goal** — {met}."])
    finished = completed_days >= test["days"]
    if finished:
        header.append("**Final result** — " + ("target sustained." if met == test["days"] else "target fell short on one or more days."))
    if changed:
        write_file(STATE_FILE, json.dumps(test, indent=2) + "\n")
    write_file(REPORT_FILE, "\n".join(header) + "\n")
    return finished


def refresh_active_report() -> bool:
    if not STATE_FILE.exists():
        return True
    return update_report(json.loads(STATE_FILE.read_text(encoding="utf-8")))


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    update_report(start_test())
    print(REPORT_FILE)
