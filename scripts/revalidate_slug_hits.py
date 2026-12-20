"""Re-check job boards found by the slug lookup under the current (stricter) identity rules and
revert the ones that no longer qualify to their pre-lookup discovery state."""

from __future__ import annotations

import asyncio

import httpx

from backend.db import db_session
from backend.scrapers.slug_probe import PLATFORMS, PROBE_HEADERS, slug_candidates

_CHECKERS = {p[0]: p[1] for p in PLATFORMS}


async def main() -> None:
    with db_session() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, name, domain, careers_url, ats_type, ats_slug FROM companies "
            "WHERE slug_probed_at IS NOT NULL AND ats_type IN (%s)" % ",".join("?" * len(_CHECKERS)),
            tuple(_CHECKERS),
        ).fetchall()]
    keep, revert = 0, []
    sem = asyncio.Semaphore(20)
    async with httpx.AsyncClient(headers=PROBE_HEADERS, timeout=10.0) as client:
        async def check(r: dict) -> None:
            nonlocal keep
            slug = r["ats_slug"].removesuffix(".teamtailor.com")
            strength = dict(slug_candidates(r["name"], r["domain"] or ""))
            # A slug that isn't one of the name's spellings came from the company's own website
            # (careers page / embedded board), which already proves identity.
            if slug not in strength or strength[slug]:
                keep += 1
                return
            async with sem:
                try:
                    ok = await _CHECKERS[r["ats_type"]](client, slug, r["name"], True)
                except Exception:
                    ok = False
            if ok:
                keep += 1
            else:
                revert.append(r)

        await asyncio.gather(*(check(r) for r in rows))

    with db_session() as conn:
        for r in revert:
            if r["careers_url"]:
                status, ats = "custom_careers", "custom"
            elif r["domain"]:
                status, ats = "checked", "unknown"
            else:
                status, ats = "no_site", "unknown"
            conn.execute(
                "UPDATE companies SET ats_type = ?, ats_slug = '', discover_status = ?, priority_tier = 2 WHERE id = ?",
                (ats, status, r["id"]),
            )
    print(f"checked {len(rows)}: kept {keep}, reverted {len(revert)}")
    for r in revert[:40]:
        print(f"  reverted  {r['name'][:45]:45} {r['ats_type']}:{r['ats_slug']}")


if __name__ == "__main__":
    asyncio.run(main())
