"""One-off cleanup of leads stored before the stricter filters existed.

- Re-runs every untouched ('new') job through the current deterministic filters and removes the
  ones that now fail (recruiters, paid training schemes, overseas roles).
- Custom career-page jobs had the company's registered city stored as their location, so that
  fake location is cleared before re-evaluation.
- Backfills canonical keys and merges duplicate rows, keeping the most direct source.
- Normalizes free-text application dates to ISO.

Usage:  .venv/bin/python -m scripts.cleanup_leads [--dry-run]
"""

from __future__ import annotations

import sys
from collections import Counter, defaultdict

from backend.config import SOURCE_PRIORITY
from backend.db import db_session, init_db, normalize_date_text
from backend.filter_rules import evaluate_job_deterministically, make_canonical_key


def main(dry_run: bool = False) -> None:
    init_db()
    removed: Counter[str] = Counter()
    with db_session() as conn:
        jobs = [dict(r) for r in conn.execute("SELECT * FROM jobs").fetchall()]

        # 1. Re-filter
        survivors: list[dict] = []
        for job in jobs:
            location = job["location"]
            if job["source"] == "company_site":
                location = ""
            res = evaluate_job_deterministically(
                company_name=job["company_name"],
                title=job["title"],
                location=location,
                description=job["description"] or "",
                is_uk_sponsor_company=bool(job["is_uk_sponsor_company"]),
                default_uk_location=job["source"] not in ("greenhouse", "lever", "ashby", "workday", "smartrecruiters", "workable"),
            )
            if not res.matched and job["status"] == "new":
                removed[res.reject_reason] += 1
                if not dry_run:
                    conn.execute("DELETE FROM jobs WHERE id = ?", (job["id"],))
                continue
            if job["source"] == "company_site" and not dry_run:
                conn.execute("UPDATE jobs SET location = 'United Kingdom (unverified)' WHERE id = ?", (job["id"],))
            job["canonical_key"] = make_canonical_key(job["company_name"], job["title"])
            survivors.append(job)

        # 2. Backfill canonical keys + merge duplicates
        groups: dict[str, list[dict]] = defaultdict(list)
        for job in survivors:
            groups[job["canonical_key"]].append(job)
        merged = 0
        for key, rows in groups.items():
            # Keep anything the user touched; otherwise the most direct source, then the oldest row.
            rows.sort(key=lambda j: (j["status"] == "new", -SOURCE_PRIORITY.get(j["source"], 0), j["id"]))
            keeper, dupes = rows[0], rows[1:]
            seen_on = sorted({d["source"] for d in dupes} - {keeper["source"]})
            if not dry_run:
                conn.execute(
                    "UPDATE jobs SET canonical_key = ?, also_seen_on = ? WHERE id = ?",
                    (key, ",".join(seen_on), keeper["id"]),
                )
            for d in dupes:
                if d["status"] != "new":
                    if not dry_run:
                        conn.execute("UPDATE jobs SET canonical_key = ? WHERE id = ?", (key, d["id"]))
                    continue
                merged += 1
                if not dry_run:
                    conn.execute("DELETE FROM jobs WHERE id = ?", (d["id"],))

        # 3. Application dates
        fixed_dates = 0
        for app in conn.execute("SELECT id, applied_at FROM applications").fetchall():
            iso = normalize_date_text(app["applied_at"])
            if iso and iso != app["applied_at"]:
                fixed_dates += 1
                if not dry_run:
                    conn.execute("UPDATE applications SET applied_at = ? WHERE id = ?", (iso, app["id"]))

        if dry_run:
            conn.rollback()

    print(f"jobs before: {len(jobs)}")
    print(f"removed by new filters: {sum(removed.values())} {dict(removed)}")
    print(f"duplicates merged: {merged}")
    print(f"jobs after: {len(survivors) - merged}")
    print(f"application dates normalized: {fixed_dates}")


if __name__ == "__main__":
    main(dry_run="--dry-run" in sys.argv)
