"""Mark jobs the Auto Apply queue should never see, with the reason recorded in jobs.ignore_reason.

    .venv/bin/python -m scripts.clean_jobs [--dry-run] [--no-network]

Reasons: closed (the ATS no longer lists it), seniority (II/III/Senior/Lead/... or "N+ years" with N>=3),
non_uk, recruiter_agency / training_scheme, duplicate (same role from another source). Jobs already
applied to are never touched; nothing is deleted.
"""

from __future__ import annotations

import re
import sys
from collections import Counter, defaultdict

import httpx

from backend.config import SOURCE_PRIORITY
from backend.db import db_session, init_db
from backend.filter_rules import is_recruiter_or_training_scheme, is_uk_location, make_canonical_key

SENIOR_TITLE = re.compile(r"\b(ii|iii|iv|senior|sr\.?|lead|staff|principal|head of|manager|director|architect)\b", re.I)
GRAD_TITLE = re.compile(r"graduate|new grad|junior|entry|early career|2027|trainee|apprentice|intern", re.I)
# "3+ years", "minimum of 4 years", "at least 5 years of experience"
YEARS_REQ = re.compile(r"(?:(?:minimum|at least|min\.?)\s+(?:of\s+)?)?\b([3-9]|1[0-9])\s*\+?\s*(?:years|yrs)\b(?:\s+of)?[^.]{0,40}?\bexperience", re.I)


def needs_seniority_flag(title: str, description: str) -> bool:
    if SENIOR_TITLE.search(title or ""):
        return True
    if GRAD_TITLE.search(title or ""):
        return False  # graduate schemes sometimes mention "3 years" for the programme length
    return bool(YEARS_REQ.search(description or ""))


def _ats_still_open(client: httpx.Client, url: str) -> bool | None:
    """True/False when the ATS answers clearly; None when unknown (aggregators, custom sites)."""
    m = re.search(r"greenhouse\.io/(?:embed/job_app\?for=)?([A-Za-z0-9_-]+)(?:/jobs/|&token=)(\d+)", url)
    if m:
        r = client.get(f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}")
        return r.status_code == 200
    m = re.search(r"[?&]gh_jid=(\d+)", url)
    if m:
        return None
    m = re.search(r"jobs\.ashbyhq\.com/([^/]+)/([0-9a-f-]{36})", url, re.I)
    if m:
        r = client.get(f"https://api.ashbyhq.com/posting-api/job-board/{m.group(1)}")
        if r.status_code != 200:
            return False
        return any(j.get("id") == m.group(2) for j in r.json().get("jobs", []))
    m = re.search(r"jobs(?:\.eu)?\.lever\.co/([^/]+)/([0-9a-f-]{36})", url, re.I)
    if m:
        r = client.get(f"https://api.lever.co/v0/postings/{m.group(1)}/{m.group(2)}")
        return r.status_code == 200
    m = re.search(r"apply\.workable\.com/([^/]+)/j/([A-Z0-9]+)", url, re.I)
    if m:
        r = client.get(f"https://apply.workable.com/api/v2/accounts/{m.group(1)}/jobs/{m.group(2)}")
        return r.status_code == 200
    return None


def main(dry_run: bool = False, network: bool = True) -> None:
    init_db()
    with db_session() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "ignore_reason" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN ignore_reason TEXT NOT NULL DEFAULT ''")
        jobs = [dict(r) for r in conn.execute("SELECT * FROM jobs WHERE status IN ('new', 'saved')").fetchall()]

    marks: dict[int, str] = {}
    for j in jobs:
        title, desc = j["title"] or "", j["description"] or ""
        agency = is_recruiter_or_training_scheme(j["company_name"], title, desc)
        if agency:
            marks[j["id"]] = agency
        elif needs_seniority_flag(title, desc):
            marks[j["id"]] = "seniority"
        elif j["location"] and not is_uk_location(j["location"], default_uk=True):
            marks[j["id"]] = "non_uk"

    # Duplicates among what's left: keep the most direct source, then the best score.
    groups: dict[str, list[dict]] = defaultdict(list)
    for j in jobs:
        if j["id"] not in marks:
            groups[j["canonical_key"] or make_canonical_key(j["company_name"], j["title"])].append(j)
    for rows in groups.values():
        rows.sort(key=lambda r: (-SOURCE_PRIORITY.get(r["source"], 0), -(r["fit_score"] or 0), r["id"]))
        for dup in rows[1:]:
            marks[dup["id"]] = "duplicate"

    if network:
        with httpx.Client(timeout=12.0, headers={"User-Agent": "Mozilla/5.0"}) as client:
            for j in jobs:
                if j["id"] in marks:
                    continue
                try:
                    open_ = _ats_still_open(client, j["apply_url"] or "")
                except Exception:
                    open_ = None
                if open_ is False:
                    marks[j["id"]] = "closed"

    counts = Counter(marks.values())
    print(f"checked {len(jobs)} active jobs; marking {len(marks)}: {dict(counts)}")
    if dry_run:
        for jid, why in list(marks.items())[:40]:
            j = next(x for x in jobs if x["id"] == jid)
            print(f"  {why:16} {j['company_name'][:26]:26} | {j['title'][:60]}")
        return
    items = list(marks.items())
    for i in range(0, len(items), 50):  # short transactions: the apply bot writes concurrently
        with db_session() as conn:
            conn.executemany(
                "UPDATE jobs SET status = 'ignored', ignore_reason = ? WHERE id = ? AND status IN ('new', 'saved')",
                [(why, jid) for jid, why in items[i:i + 50]],
            )
    print("done")


if __name__ == "__main__":
    main(dry_run="--dry-run" in sys.argv, network="--no-network" not in sys.argv)
