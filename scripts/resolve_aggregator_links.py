"""Verify aggregator and employer vacancies; preview by default."""

from __future__ import annotations

import argparse
import asyncio
import json

from backend.db import init_db
from backend.scrapers.resolve_links import reconcile_vacancies


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=250, help="Maximum aggregator leads")
    parser.add_argument("--freshness-limit", type=int, default=250, help="Maximum direct links to recheck")
    parser.add_argument("--no-search", action="store_true")
    parser.add_argument("--apply", action="store_true", help="Persist verified changes in the live database")
    parser.add_argument("--due-only", action="store_true", help="Skip rows checked in the last 12 hours")
    args = parser.parse_args()
    init_db()

    def progress(job, result, state):
        if state not in {"unresolved", "unverified", "transient", "open"} or result.method in {"source_link", "indexed_search", "employer_board"}:
            print(f"{job['id']} {state} {job['company_name']} / {job['title']} | {result.evidence}", flush=True)

    stats = asyncio.run(reconcile_vacancies(
        limit=args.limit, freshness_limit=args.freshness_limit, use_search=not args.no_search,
        force=not args.due_only, write=args.apply, progress=progress,
    ))
    print(json.dumps(stats, indent=2), flush=True)


if __name__ == "__main__":
    main()
