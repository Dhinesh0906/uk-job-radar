"""CLI utility to refresh curated seeds, run discovery sweeps, and execute full UK scans."""

from __future__ import annotations

import argparse
import asyncio

from backend.db import db_session, init_db, normalize_company_name, utcnow_iso
from backend.filter_rules import classify_company_tier
from backend.registry_builder import CURATED_UK_ATS_SEEDS
from backend.scrapers.discover import run_discovery_batch
from backend.scrapers.orchestrator import run_full_scan


def sync_curated_seeds() -> int:
    init_db()
    with db_session() as conn:
        conn.execute(
            "DELETE FROM companies WHERE company_number IN (?, ?, ?, ?)",
            ("SEED_GREENHOUSE_wayve", "SEED_GREENHOUSE_synthesia", "SEED_ASHBY_incident.io", "SEED_ASHBY_synthesia"),
        )
        now = utcnow_iso()
        count = 0
        for item in CURATED_UK_ATS_SEEDS:
            norm = normalize_company_name(item["name"])
            slug_part = item.get("ats_slug") or norm.replace(" ", "_")
            cnum = f"SEED_{item['ats_type'].upper()}_{slug_part}"
            conn.execute(
                """
                INSERT INTO companies (
                    company_number, name, name_norm, city, ats_type, ats_slug,
                    workday_api_url, workday_site_url, is_uk_sponsor, sponsor_route,
                    priority_tier, discover_status, created_at
                ) VALUES (?, ?, ?, 'London', ?, ?, ?, ?, ?, ?, 1, 'ats_found', ?)
                ON CONFLICT(company_number) DO UPDATE SET
                    ats_type=excluded.ats_type,
                    ats_slug=excluded.ats_slug,
                    workday_api_url=excluded.workday_api_url,
                    workday_site_url=excluded.workday_site_url,
                    is_uk_sponsor=excluded.is_uk_sponsor,
                    sponsor_route=excluded.sponsor_route,
                    priority_tier=1,
                    discover_status='ats_found'
                """,
                (
                    cnum,
                    item["name"],
                    norm,
                    item["ats_type"],
                    item.get("ats_slug", ""),
                    item.get("workday_api_url", ""),
                    item.get("workday_site_url", ""),
                    item.get("is_uk_sponsor", 1),
                    "Skilled Worker" if item.get("is_uk_sponsor", 1) else "",
                    now,
                ),
            )
            count += 1
        for row in conn.execute("SELECT id, company_name FROM jobs").fetchall():
            conn.execute("UPDATE jobs SET company_tier = ? WHERE id = ?", (classify_company_tier(row["company_name"]), row["id"]))
        return count


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--discover", type=int, default=2000)
    p.add_argument("--llm-limit", type=int, default=20)
    args = p.parse_args()

    seeds = sync_curated_seeds()
    print(f"Synced {seeds} curated ATS seeds.")

    with db_session() as conn:
        if args.discover > 0:
            d = await run_discovery_batch(conn, batch_size=args.discover, concurrency=75)
            conn.commit()
            print("Discovery batch:", d)
        res = await run_full_scan(
            conn,
            run_type="mid_market_boost_scan",
            include_discovery_batch=0,
            max_llm_jobs=args.llm_limit,
            verify_links=True,
        )
        print("Scan result:", res)
        rows = conn.execute(
            """
            SELECT fit_score, company_name, title, location, source, sponsorship_signal, recommended_resume, apply_url
            FROM jobs
            WHERE company_tier = 'mid_market'
              AND already_applied_match = 0
              AND sponsorship_signal != 'explicit_no'
            ORDER BY fit_score DESC, is_uk_sponsor_company DESC
            LIMIT 25
            """
        ).fetchall()
        print("--- TOP 25 MID-MARKET UK LEADS ---")
        for r in rows:
            print(tuple(r))


if __name__ == "__main__":
    asyncio.run(main())
