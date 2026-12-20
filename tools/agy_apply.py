"""Helper for applying with the Antigravity agent (see ANTIGRAVITY-APPLY-PROMPT.md).

  .venv/bin/python tools/agy_apply.py next            one prepared job as JSON (eligibility, research, cover letter
                                                      PDF done by Gemma). Safe to call from several agents at once.
  .venv/bin/python tools/agy_apply.py status          prepared / in progress / handed out counts
  (`next` starts the prep pool: 1 local + 2 cloud Gemma workers keep 6 jobs ready in data/antigravity_ready/)
  .venv/bin/python tools/agy_apply.py answers         the full answer bank as text
  .venv/bin/python tools/agy_apply.py done JOB_ID "note"        mark applied (records the application)
  .venv/bin/python tools/agy_apply.py skip JOB_ID "reason"      not suitable -> dashboard status Ignored
  .venv/bin/python tools/agy_apply.py needs-me JOB_ID "what"    good job, needs the user -> dashboard Saved list
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.answer_bank import answers_as_context, load_answers  # noqa: E402
from backend.autoapply.service import select_queue  # noqa: E402
from backend.db import db_session  # noqa: E402
from backend.geo import primary_country  # noqa: E402

LOG = ROOT / "data" / "antigravity_log.json"
OUT = ROOT / "data" / "antigravity_runs"
READY = ROOT / "data" / "antigravity_ready"   # <id>.json ready, <id>.claimed taken by an agent, <id>.prep in progress
PIDFILE = READY / "prep_pool.pid"
BUFFER = int(os.environ.get("AGY_BUFFER", "6"))   # prepared jobs kept waiting (AGY_BUFFER=100000: prepare the whole queue)
WORKERS = ("local", "cloud", "cloud")   # one local Gemma (RAM) + two cloud Gemma (Google's servers)


def _log() -> dict:
    return json.loads(LOG.read_text()) if LOG.exists() else {}


def _save_log(entries: dict) -> None:
    LOG.write_text(json.dumps(entries, indent=1))


def _record(job_id: str, result: str, note: str) -> None:
    """Add one outcome to the log under a file lock (several agents and prep workers write it)."""
    import fcntl

    with open(str(LOG) + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = _log()
        entries[str(job_id)] = {"result": result, "note": note, "at": datetime.now().isoformat(timespec="seconds")}
        _save_log(entries)
    for f in READY.glob(f"{job_id}.*"):
        f.unlink(missing_ok=True)


def _salary_line(country: str) -> str:
    from backend.autoapply.markets import NAMES as names
    table = load_answers().get("salary_by_country", "")
    name = names.get(country, "")
    for line in table.splitlines():
        if name and line.startswith(name + ":"):
            return line
    if country in {"DK", "FI", "BE", "AT", "CZ", "EE", "LU", "GR", "HU", "RO", "BG", "HR", "SI", "SK", "LT", "LV",
                   "MT", "CY", "IS"}:
        return next((l for l in table.splitlines() if l.startswith("Denmark / Finland")), "")
    return "No saved figure for this country: answer 'Open / in line with your graduate salary band' or skip."


def prepare(job: dict) -> dict:
    """The bot's own preparation, done by local Gemma: live job page, eligibility, company research,
    cover letter -> PDF. Returns what Antigravity needs, or {"skip": reason}."""
    import re as _re

    from backend.autoapply import markets
    from backend.autoapply.context import build_context, fetch_page_text, posting_brand
    from backend.autoapply.cover_letter import LetterNeedsReview, render_pdf, write_cover_letter
    from backend.autoapply.eligibility import check_eligibility
    from backend.autoapply.research import research_company
    from backend.autoapply.runner import _CLOSED_PAT

    with db_session() as conn:
        job = dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone())
    description = job.get("description") or ""
    metadata: dict = {}
    page_text = fetch_page_text(_re.sub(r"/(application|apply)/?$", "", job["apply_url"]), metadata=metadata)
    if len(page_text) > len(description):
        description = page_text
    if _CLOSED_PAT.search(page_text[:3000]):
        return {"skip": "posting is closed"}
    ctx = build_context(job, description)
    ctx.posting_brand = posting_brand(job, metadata)
    if not ctx.country_code:
        return {"skip": f"country not in the salary/visa table yet ({job.get('location')})"}
    if ctx.country_code == "MY" and not ctx.pay:
        return {"skip": "Malaysia salary floor not confirmed in the Answer Bank"}
    _say(f"Gemma: checking eligibility for {job['company_name']} - {job['title']}")
    elig = check_eligibility(ctx)
    if not elig.eligible:
        return {"skip": "not eligible: " + "; ".join(elig.reasons)}
    _say("Gemma: researching the company")
    ctx.research = research_company(ctx.posting_brand or job["company_name"], job["title"],
                                    markets.NAMES[ctx.country_code], posting=description)
    _say("Gemma: writing the cover letter")
    try:
        letter = write_cover_letter(ctx)
    except LetterNeedsReview as exc:
        return {"skip": f"cover letter needs review: {exc}"}
    out = OUT / f"{job['id']}-{datetime.now():%Y%m%d-%H%M}"
    pdf = render_pdf(ctx, letter, out)
    (out / "cover_letter.json").write_text(json.dumps(letter, indent=1, ensure_ascii=False))
    return {
        "job_id": job["id"], "company": ctx.posting_brand or job["company_name"], "title": job["title"],
        "location": job.get("location"), "country": markets.NAMES[ctx.country_code],
        "apply_url": job["apply_url"], "cv_to_upload": ctx.cv_path, "cv_kind": ctx.cv_kind,
        "cover_letter_pdf": str(pdf),
        "cover_letter_text": "\n\n".join(letter.get("paragraphs") or []),
        "salary_for_this_country": _salary_line(ctx.country_code),
        "transcript_if_asked": load_answers()["transcript"],
        "company_research": (ctx.research or "")[:3000],
        "description": description[:6000],
    }


def _say(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _taken() -> set[str]:
    """Jobs already handled, ready, claimed or being prepared."""
    ids = set(_log())
    ids.update(f.name.split(".")[0] for f in READY.glob("*.*") if f.name[0].isdigit())
    return ids


def _reserve() -> dict | None:
    """Atomically reserve the next unprepared job for one worker (O_EXCL marker file)."""
    import os

    taken = _taken()
    for job in select_queue(5000):
        jid = str(job["id"])
        if jid in taken:
            continue
        try:
            os.close(os.open(READY / f"{jid}.prep", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return job
        except FileExistsError:
            continue
    return None


def _worker(kind: str) -> None:
    from backend.autoapply import llm

    llm.use_cloud(kind == "cloud")
    while True:
        if len(list(READY.glob("*.json"))) >= BUFFER:
            time.sleep(10)
            continue
        job = _reserve()
        if job is None:
            time.sleep(60)
            continue
        jid = str(job["id"])
        started = time.monotonic()
        try:
            result = prepare(job)
        except Exception as exc:
            result = {"skip": f"preparation failed: {type(exc).__name__}: {str(exc)[:200]}"}
        took = round(time.monotonic() - started)
        if "skip" in result:
            _say(f"[{kind}] skipped {jid} {job['company_name']}: {result['skip']} ({took}s)")
            cmd_skip(jid, "auto: " + result["skip"])
        else:
            result["prepared_by"] = f"{kind} Gemma"
            tmp = READY / f"{jid}.tmp"
            tmp.write_text(json.dumps(result, indent=1, ensure_ascii=False))
            tmp.rename(READY / f"{jid}.json")
            _say(f"[{kind}] READY {jid} {job['company_name']} - {job['title']} ({took}s)")
        (READY / f"{jid}.prep").unlink(missing_ok=True)


def cmd_prep_pool() -> None:
    """Run the preparation workers (started automatically by `next`). Stops after 2 hours without claims."""
    import os
    import threading

    READY.mkdir(parents=True, exist_ok=True)
    for stale in READY.glob("*.prep"):
        stale.unlink()
    PIDFILE.write_text(str(os.getpid()))
    for kind in WORKERS:
        threading.Thread(target=_worker, args=(kind,), daemon=True).start()
    heartbeat = READY / "last_claim"
    heartbeat.touch()
    keep_running = os.environ.get("AGY_NO_IDLE_STOP") == "1"   # batch mode: work through the queue unattended
    while keep_running or time.time() - heartbeat.stat().st_mtime < 7200:
        time.sleep(30)
    _say("prep pool idle for 2 hours, stopping")


def _pool_running() -> bool:
    import os

    try:
        os.kill(int(PIDFILE.read_text()), 0)
        return True
    except Exception:
        return False


def _ensure_pool() -> None:
    import subprocess

    READY.mkdir(parents=True, exist_ok=True)
    if not _pool_running():
        logf = open(ROOT / "data" / "logs" / "prep_pool.log", "a")
        subprocess.Popen([sys.executable, __file__, "prep-pool"], cwd=ROOT, stdout=logf, stderr=logf,
                         start_new_session=True)
        time.sleep(2)


def cmd_next() -> None:
    """Hand out one prepared job. Safe with several agents: each claim is an atomic rename."""
    _ensure_pool()
    (READY / "last_claim").touch()
    waited = 0
    while waited < 1800:
        for f in sorted(READY.glob("*.json"), key=lambda p: p.stat().st_mtime):
            claimed = f.with_suffix(".claimed")
            try:
                f.rename(claimed)          # only one agent can win this rename
            except FileNotFoundError:
                continue
            print(claimed.read_text())
            return
        if not any(READY.glob("*.prep")) and waited > 120 and _reserve_probe_empty():
            break
        if waited % 60 == 0:
            _say(f"Gemma workers are preparing jobs... waited {waited}s")
        time.sleep(5)
        waited += 5
    print(json.dumps({"job_id": None, "message": "No more jobs in the queue. Run Scan + Discover."}))


def _reserve_probe_empty() -> bool:
    taken = _taken()
    return not any(str(j["id"]) not in taken for j in select_queue(5000))


def cmd_status() -> None:
    ready = len(list(READY.glob("*.json")))
    prep = len(list(READY.glob("*.prep")))
    claimed = len(list(READY.glob("*.claimed")))
    counts: dict = {}
    for e in _log().values():
        counts[e["result"]] = counts.get(e["result"], 0) + 1
    print(json.dumps({"pool_running": _pool_running(), "ready": ready, "preparing": prep,
                      "with_agents": claimed, "log": counts}, indent=1))


def cmd_cover(job_id: str, text_file: str) -> None:
    from backend.autoapply.cover_letter import render_pdf

    with db_session() as conn:
        job = dict(conn.execute("SELECT * FROM jobs WHERE id=?", (int(job_id),)).fetchone())
    paras = [p.strip() for p in Path(text_file).read_text().split("\n\n") if p.strip()]
    ctx = SimpleNamespace(answers=load_answers(), job=job, country_code=primary_country(job.get("location") or ""),
                          today=date.today().strftime("%d %B %Y").lstrip("0"))
    out = OUT / f"{job_id}-{datetime.now():%Y%m%d-%H%M}"
    pdf = render_pdf(ctx, {"paragraphs": paras}, out)
    print(pdf)


def cmd_done(job_id: str, note: str = "") -> None:
    import httpx

    r = httpx.patch(f"http://127.0.0.1:8787/api/jobs/{int(job_id)}",
                    json={"status": "applied", "notes": f"Applied with Antigravity. {note}".strip()}, timeout=20)
    r.raise_for_status()
    _record(job_id, "applied", note)
    print("marked applied:", job_id)


def _set_status(job_id: str, status: str) -> None:
    import httpx

    httpx.patch(f"http://127.0.0.1:8787/api/jobs/{int(job_id)}", json={"status": status}, timeout=20).raise_for_status()


def cmd_skip(job_id: str, reason: str = "") -> None:
    """Not suitable / can't apply: hidden from the dashboard's open list (status 'ignored')."""
    _record(job_id, "skipped", reason)
    _set_status(job_id, "ignored")
    _say(f"skipped: {job_id} {reason}")


def cmd_needs_me(job_id: str, reason: str = "") -> None:
    """A real fit that needs Dhinesh (CAPTCHA, code, a question only he can answer, unsure if submitted):
    moved to the dashboard's Saved list so he can finish it."""
    _record(job_id, "needs_me", reason)
    _set_status(job_id, "saved")
    _say(f"needs you: {job_id} {reason}")


if __name__ == "__main__":
    args = sys.argv[1:] or ["help"]
    if args[0] == "prep-pool":
        cmd_prep_pool()
    elif args[0] == "status":
        cmd_status()
    elif args[0] == "next":
        cmd_next()
    elif args[0] == "answers":
        print(answers_as_context())
    elif args[0] == "cover" and len(args) == 3:
        cmd_cover(args[1], args[2])
    elif args[0] == "done" and len(args) >= 2:
        cmd_done(args[1], " ".join(args[2:]))
    elif args[0] == "needs-me" and len(args) >= 2:
        cmd_needs_me(args[1], " ".join(args[2:]))
    elif args[0] == "skip" and len(args) >= 2:
        cmd_skip(args[1], " ".join(args[2:]))
    else:
        print(__doc__)
