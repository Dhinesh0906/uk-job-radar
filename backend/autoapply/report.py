"""Daily Auto Apply report: what was submitted (with proof), skipped and why, what needs the user,
and which questions the answer bank couldn't answer. Written to data/reports/auto-apply-YYYY-MM-DD.md
after every run (and on demand via /api/auto-apply/report)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.config import DATA_DIR
from backend.db import db_session

REPORTS_DIR = DATA_DIR / "reports"
_IST = ZoneInfo("Asia/Kolkata")


def _reason(run_dir: str) -> tuple[str, str]:
    """(reason, tab url) from a job's run log."""
    log_path = Path(run_dir or "") / "run.log"
    if not run_dir or not log_path.exists():
        return "", ""
    reason, tab, human = "", "", ""
    for line in log_path.read_text(errors="replace").splitlines():
        if "needs a human" in line:
            human = line.split("needs a human):", 1)[-1].strip()
        if (
            "STOP" in line
            or "skipping this job" in line
            or "no application form found" in line
            or "audit still" in line
            or "posting is gone" in line
            or "limit reached" in line
        ):
            reason = re.sub(r"^\[\d\d:\d\d:\d\d\]\s*", "", line).strip()
        if "Leaving this tab open for you:" in line:
            tab = line.split("Leaving this tab open for you:", 1)[1].strip()
    if human and re.search(r"captcha|robot", human, re.I):
        reason = 'CAPTCHA — the form is filled: tick "I\'m not a robot" in the tab and press Submit'
    elif human:
        reason = f"needs you: {human}"
    return reason[:260], tab


def _proof(run_dir: str) -> str:
    d = Path(run_dir or "")
    try:
        receipt = json.loads((d / "submission.json").read_text())
        if receipt.get("channel") == "email" and receipt.get("state") == "accepted":
            return f"Gmail accepted the application email with two PDFs. Delivery record in {d / 'submission.json'}"
    except (OSError, ValueError, AttributeError):
        pass
    if (d / "submitted.png").exists():
        return f"confirmation screenshot: {d / 'submitted.png'}"
    log_path = d / "run.log"
    if log_path.exists() and "SUBMITTED" in log_path.read_text(errors="replace"):
        return f"confirmed in log: {log_path}"
    return "no proof found — check manually"


def write_daily_report(day: str | None = None) -> Path:
    day_ist = (
        datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=_IST)
        if day
        else datetime.now(_IST).replace(hour=0, minute=0, second=0, microsecond=0)
    )
    start = day_ist.astimezone(timezone.utc).isoformat()
    end = (day_ist + timedelta(days=1)).astimezone(timezone.utc).isoformat()
    with db_session() as conn:
        rows = conn.execute(
            """SELECT company_name, title, outcome, run_dir, started_at FROM apply_attempts
               WHERE started_at >= ? AND started_at < ? ORDER BY id""",
            (start, end),
        ).fetchall()
    resumed = {r["run_dir"] for r in rows if r["run_dir"] and r["outcome"] == "applied"}
    groups: dict[str, list] = {
        "applied": [],
        "blocked": [],
        "needs_you": [],
        "error": [],
        "running": [],
        "aborted": [],
    }
    for r in rows:
        if r["outcome"] == "needs_you" and r["run_dir"] in resumed:
            continue
        groups.setdefault(r["outcome"], []).append(r)

    def when(ts: str) -> str:
        try:
            return datetime.fromisoformat(ts).astimezone(_IST).strftime("%H:%M")
        except Exception:
            return ""

    lines = [
        f"# Auto Apply — {day_ist:%A %d %B %Y}",
        "",
        f"**Submitted by the bot:** {len(groups['applied'])} · **Skipped (not eligible / not allowed):** "
        f"{len(groups['blocked'])} · **Needs you:** {len(groups['needs_you'])} · **Errors:** {len(groups['error'])}",
        "",
    ]
    lines += ["## ✅ Submitted", ""]
    for r in groups["applied"] or []:
        lines.append(
            f"- {when(r['started_at'])} **{r['company_name']}** — {r['title']}  \n  {_proof(r['run_dir'])}"
        )
    if not groups["applied"]:
        lines.append("- none")
    lines += ["", "## 🙋 Needs you (tab left open in the bot's Chrome)", ""]
    for r in groups["needs_you"] or []:
        reason, tab = _reason(r["run_dir"])
        lines.append(
            f"- **{r['company_name']}** — {r['title']}  \n  why: {reason or 'see run log'}  \n  "
            f"tab: {tab or '—'}  \n  log: {r['run_dir']}/run.log"
        )
    if not groups["needs_you"]:
        lines.append("- none")
    lines += ["", "## ⏭️ Skipped", ""]
    for r in groups["blocked"] or []:
        reason, _ = _reason(r["run_dir"])
        lines.append(f"- **{r['company_name']}** — {r['title']}: {reason or 'not eligible'}")
    if not groups["blocked"]:
        lines.append("- none")
    if groups["error"]:
        lines += ["", "## ⚠️ Errors (retried once automatically)", ""]
        for r in groups["error"]:
            reason, _ = _reason(r["run_dir"])
            lines.append(
                f"- **{r['company_name']}** — {r['title']}: {reason or 'see run log'} ({r['run_dir']})"
            )
    try:
        from backend.autoapply.guard import missing_facts_summary

        missing = missing_facts_summary()[:12]
    except Exception:
        missing = []
    lines += ["", "## 📝 Questions your answer bank couldn't answer (add them once to stop seeing them)", ""]
    lines += [f"- ({m['times']}×) {m['question']} — {m['reason'][:120]}" for m in missing] or ["- none"]
    try:
        from backend.autoapply import gemini

        usage = gemini.usage_summary()["per_day"]
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        lines += [
            "",
            f"_Gemini requests today (UTC): {usage.get(today_utc, 0)} · keys available now: "
            f"{gemini.keys_available() if gemini.enabled() else 'n/a'}_",
        ]
    except Exception:
        pass
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORTS_DIR / f"auto-apply-{day_ist:%Y-%m-%d}.md"
    path.write_text("\n".join(lines) + "\n")
    return path


_SENT_FLAG = DATA_DIR / "reports" / ".emailed"


def email_daily_report_if_due() -> bool:
    """Once a day after 21:00 IST, email today's report to the candidate's OWN Gmail (no one else).
    Disable with AUTO_APPLY_EMAIL_REPORT=0."""
    import os
    import smtplib
    from email.message import EmailMessage

    if os.getenv("AUTO_APPLY_EMAIL_REPORT", "1") == "0":
        return False
    now = datetime.now(_IST)
    if now.hour < 21:
        return False
    today = now.strftime("%Y-%m-%d")
    try:
        if _SENT_FLAG.exists() and _SENT_FLAG.read_text().strip() == today:
            return False
    except Exception:
        pass
    addr = os.getenv("GMAIL_ADDRESS", "").strip()
    pw = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    if not addr or not pw:
        return False
    path = write_daily_report()
    body = path.read_text()
    first = next((l for l in body.splitlines() if l.startswith("**Submitted")), "")
    msg = EmailMessage()
    msg["Subject"] = f"UK Job Radar — {now:%d %b}: " + re.sub(r"\*", "", first)[:120]
    msg["From"] = addr
    msg["To"] = addr
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(addr, pw)
        smtp.send_message(msg)
    _SENT_FLAG.parent.mkdir(parents=True, exist_ok=True)
    _SENT_FLAG.write_text(today)
    return True
