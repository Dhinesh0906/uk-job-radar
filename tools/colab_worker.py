"""Runs inside Google Colab: prepares every exported job with the bot's own pipeline (live job page,
eligibility, company research, cover letter PDF) on Colab's GPU Gemma, and saves each result to Drive.

    python tools/colab_worker.py --out "/content/drive/MyDrive/UKJobRadar/results" --workers 4

Resumable: jobs that already have a result in --out are skipped, so a disconnected session just
continues where it stopped. Results are loaded back on the Mac with `tools/colab_bundle.py import`.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.agy_apply import prepare  # noqa: E402

_lock = threading.Lock()
_done = {"ready": 0, "skipped": 0, "failed": 0}


def _one(job: dict, out: Path, total: int) -> None:
    jid = str(job["id"])
    dest = out / jid
    if (dest / "result.json").exists():
        return
    started = time.monotonic()
    try:
        result = prepare(job)
    except Exception as exc:
        result = {"skip": f"preparation failed: {type(exc).__name__}: {str(exc)[:200]}", "failed": True}
    took = round(time.monotonic() - started)
    tmp = out / f".{jid}.tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    if "skip" not in result:
        pdf = Path(result["cover_letter_pdf"])
        shutil.copy2(pdf, tmp / pdf.name)
        letter_json = pdf.parent / "cover_letter.json"
        if letter_json.exists():
            shutil.copy2(letter_json, tmp / "cover_letter.json")
        result["cover_letter_pdf"] = pdf.name  # relative: the Mac import points it at its own copy
    result.update(job_id=job["id"], prepared_by="Colab " + os.environ.get("LOCAL_OLLAMA_MODEL", "Gemma"), seconds=took)
    (tmp / "result.json").write_text(json.dumps(result, indent=1, ensure_ascii=False))
    if dest.exists():
        shutil.rmtree(dest)
    tmp.rename(dest)
    with _lock:
        key = "failed" if result.get("failed") else "skipped" if "skip" in result else "ready"
        _done[key] += 1
        n = sum(_done.values())
        label = "READY" if key == "ready" else key.upper() + ": " + result["skip"][:90]
        print(f"[{n}/{total}] {job['company_name']} - {job['title']} -> {label} ({took}s)", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for stale in out.glob(".*.tmp"):
        shutil.rmtree(stale, ignore_errors=True)
    jobs = json.loads((ROOT / "data" / "colab_jobs.json").read_text())
    todo = [j for j in jobs if not (out / str(j["id"]) / "result.json").exists()]
    if args.limit:
        todo = todo[: args.limit]
    print(f"{len(jobs)} jobs exported, {len(jobs) - len(todo)} already done, preparing {len(todo)} "
          f"with {args.workers} parallel Gemma workers", flush=True)
    with ThreadPoolExecutor(args.workers) as pool:
        for f in [pool.submit(_one, j, out, len(todo)) for j in todo]:
            f.result()
    print(f"Finished: {_done['ready']} cover letters ready, {_done['skipped']} skipped (not eligible/closed), "
          f"{_done['failed']} failed", flush=True)


if __name__ == "__main__":
    main()
