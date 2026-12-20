"""Run parallel-safe chunked discovery sweeps across pending UK sponsors and tech companies."""

from __future__ import annotations

import argparse
import asyncio

from backend.scrapers.discover import run_discovery_batch


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--batches", type=int, default=10)
    p.add_argument("--batch-size", type=int, default=1000)
    p.add_argument("--concurrency", type=int, default=75)
    args = p.parse_args()

    totals = {"processed": 0, "ats_found": 0, "custom_careers": 0, "no_site": 0, "checked": 0}
    for i in range(1, args.batches + 1):
        res = await run_discovery_batch(batch_size=args.batch_size, concurrency=args.concurrency)
        for k, v in res.items():
            totals[k] = totals.get(k, 0) + v
        print(f"[batch {i}/{args.batches}] {res} | cumulative={totals}", flush=True)
        if res.get("processed", 0) == 0:
            break
    print("DONE:", totals, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
