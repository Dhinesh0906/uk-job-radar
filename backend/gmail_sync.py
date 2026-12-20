"""Import existing job applications from local tracker logs and live Gmail (OAuth or IMAP)."""

from __future__ import annotations

import email
import imaplib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from email.header import decode_header
from typing import Any

import httpx
import openpyxl

from backend.config import DATA_DIR, OLLAMA_BASE_URL, OLLAMA_MODEL
from backend.db import set_meta, upsert_application, utcnow_iso

LEGACY_TRACKER_MD = DATA_DIR / "imports" / "application_log.md"
LEGACY_SNAPSHOT_MD = DATA_DIR / "imports" / "application_tracker_snapshot_2026-10-31.md"
LEGACY_XLSX = DATA_DIR / "imports" / "International_Job_Application_Tracker_2026-10-20.xlsx"

_STATUS_MAP = (
    ("offer", ("congratulations", "pleased to offer", "job offer")),
    ("interview", ("interview invitation", "schedule an interview", "invited to interview", "superday", "video interview")),
    ("oa_pending", ("hackerrank", "codesignal", "codility", "online assessment", "aptitude test", "assessment invitation")),
    ("rejected", ("unfortunately", "not to move forward", "not moving forward", "will not progress", "other candidates", "regret to inform", "declined")),
    ("acknowledged", ("thank you for applying", "application received", "received your application", "under review", "application confirmation")),
)

_IGNORE_SENDER_DOMAINS = (
    "linkedin.com",
    "indeed.com",
    "glassdoor.com",
    "naukri.com",
    "unstop.com",
    "wellfound.com",
    "newsletter",
    "noreply@github.com",
    "accounts.google.com",
)


def _decode_mime(raw: str) -> str:
    if not raw:
        return ""
    parts = []
    for chunk, enc in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def _infer_status_from_text(text: str) -> str:
    low = (text or "").lower()
    if "cancelled" in low or "will not proceed as originally planned" in low:
        return "withdrawn"
    if "chose not to" in low or "closed by" in low or "withdrawn" in low:
        return "withdrawn"
    if "rejected" in low or "declined" in low:
        return "rejected"
    if "interview" in low and "video interview" in low and "completed" not in low:
        return "interview"
    if any(w in low for w in ("assessment", "hackerrank", "codesignal", "aptitude", "oa_pending")):
        if "completed" in low:
            return "acknowledged"
        return "oa_pending"
    if any(w in low for w in ("acknowledged", "under review", "received", "submitted", "awaiting")):
        return "applied"
    return "applied"


def _infer_country(location: str) -> str:
    low = (location or "").lower()
    if any(k in low for k in ("uk", "london", "edinburgh", "glasgow", "manchester", "cambridge", "windsor", "newcastle", "guildford", "bath", "united kingdom")):
        return "UK"
    if any(k in low for k in ("ireland", "dublin", "galway")):
        return "Ireland"
    if any(k in low for k in ("canada", "toronto", "vancouver", "montreal", "ottawa")):
        return "Canada"
    if any(k in low for k in ("germany", "berlin", "dortmund", "austria", "vienna", "linz", "poland", "warsaw", "netherlands", "amsterdam", "alkmaar", "italy", "milan", "portugal", "porto", "france", "paris", "spain", "barcelona", "bulgaria", "sofia", "hungary", "budapest", "sweden", "romania")):
        return "Europe"
    return "Other"


def _clean_md_link(cell: str) -> tuple[str, str]:
    m = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", cell)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return re.sub(r"\[|\]", "", cell).strip(), ""


def import_legacy_tracker_files(conn: sqlite3.Connection) -> dict[str, int]:
    """Parse and import Dhinesh's Oct–Nov 2026 application logs and Excel tracker."""
    imported = 0

    # 1. Excel tracker (Oct 20 baseline)
    if LEGACY_XLSX.exists():
        try:
            wb = openpyxl.load_workbook(LEGACY_XLSX, read_only=True)
            if "Application Log" in wb.sheetnames:
                ws = wb["Application Log"]
                for row in ws.iter_rows(min_row=5, values_only=True):
                    if not row or not row[1]:
                        continue
                    company = str(row[1]).strip()
                    role = str(row[2] or "Role unspecified").strip()
                    country = str(row[3] or "UK").strip()
                    date_val = row[4]
                    applied_at = (
                        date_val.strftime("%Y-%m-%d")
                        if hasattr(date_val, "strftime")
                        else (str(date_val).strip() if date_val else "2026-10-20")
                    )
                    status = _infer_status_from_text(str(row[5] or "applied"))
                    notes = f"{row[6] or ''} | {row[7] or ''}".strip(" |")
                    upsert_application(conn, {
                        "company_name": company,
                        "role_title": role,
                        "location": country,
                        "country": country,
                        "source": "log_import",
                        "status": status,
                        "applied_at": applied_at,
                        "notes": notes,
                    })
                    imported += 1
        except Exception:
            pass

    # 2. Oct 31 Markdown Snapshot (73 applications)
    if LEGACY_SNAPSHOT_MD.exists():
        text = LEGACY_SNAPSHOT_MD.read_text(encoding="utf-8", errors="replace")
        section = "applied"
        for line in text.splitlines():
            if line.startswith("### Rejected"):
                section = "rejected"
            elif line.startswith("### Not marked rejected"):
                section = "applied"
            if line.startswith("|") and not line.startswith("| Company") and not line.startswith("|---"):
                cols = [c.strip() for c in line.strip("|").split("|")]
                if len(cols) >= 3 and cols[0]:
                    company = cols[0]
                    role_loc = cols[1]
                    latest = cols[2]
                    role, loc = (role_loc.split("—", 1) + [""])[:2] if "—" in role_loc else (role_loc, "")
                    status = "rejected" if section == "rejected" else _infer_status_from_text(latest)
                    upsert_application(conn, {
                        "company_name": company,
                        "role_title": role.strip(),
                        "location": loc.strip(),
                        "country": _infer_country(loc or role),
                        "source": "log_import",
                        "status": status,
                        "applied_at": "2026-10-31",
                        "notes": latest,
                    })
                    imported += 1

    # 3. Full application_log.md (master table rows 1-115+ & Nov 19-30 updates)
    if LEGACY_TRACKER_MD.exists():
        text = LEGACY_TRACKER_MD.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            if not line.startswith("|"):
                continue
            cols = [c.strip() for c in line.strip("|").split("|")]
            # Master table format: | # | Company | Position | Location | Status | Submitted | Notes |
            if len(cols) >= 6 and cols[0].isdigit():
                company = cols[1]
                role, apply_url = _clean_md_link(cols[2])
                location = cols[3]
                status_raw = cols[4]
                submitted = cols[5] if len(cols) > 5 else ""
                notes = cols[6] if len(cols) > 6 else ""
                if "not applied" in status_raw.lower() or "not applied" in role.lower():
                    continue
                gmail_links = re.findall(r"https://mail\.google\.com/[^\s)\]]+", notes or status_raw)
                upsert_application(conn, {
                    "company_name": company,
                    "role_title": role,
                    "location": location,
                    "country": _infer_country(location),
                    "apply_url": apply_url,
                    "source": "log_import",
                    "status": _infer_status_from_text(f"{status_raw} {notes}"),
                    "applied_at": submitted if re.search(r"2026", submitted) else "2026-10-25",
                    "gmail_link": gmail_links[0] if gmail_links else "",
                    "notes": notes or status_raw,
                })
                imported += 1
            # Nov 11 table format: | # | Company | Role | Location | Latest status |
            elif len(cols) == 5 and cols[0].isdigit():
                company = cols[1]
                role, apply_url = _clean_md_link(cols[2])
                location = cols[3]
                latest = cols[4]
                gmail_links = re.findall(r"https://mail\.google\.com/[^\s)\]]+", latest)
                upsert_application(conn, {
                    "company_name": company,
                    "role_title": role,
                    "location": location,
                    "country": _infer_country(location),
                    "apply_url": apply_url,
                    "source": "log_import",
                    "status": _infer_status_from_text(latest),
                    "applied_at": "2026-11-09",
                    "gmail_link": gmail_links[0] if gmail_links else "",
                    "notes": re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", latest),
                })
                imported += 1

        # Extra reconciled applications kept as private data (data/ is never committed):
        # data/imports/nov_late_entries.json = [[company, role, location, status, applied_at, gmail_link], ...]
        late_file = DATA_DIR / "imports" / "nov_late_entries.json"
        nov_late_entries = json.loads(late_file.read_text()) if late_file.exists() else []
        for comp, role, loc, st, dt, glink in nov_late_entries:
            upsert_application(conn, {
                "company_name": comp,
                "role_title": role,
                "location": loc,
                "country": _infer_country(loc),
                "source": "log_import",
                "status": st,
                "applied_at": dt,
                "gmail_link": glink,
                "notes": "Imported from Nov 2026 Gmail reconciliation log",
            })
            imported += 1

    total = conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
    set_meta(conn, "last_legacy_import_at", utcnow_iso())
    return {"processed": imported, "total_applications": total}


def _classify_email_rule(subject: str, sender: str, body: str) -> dict[str, Any] | None:
    low_sender = (sender or "").lower()
    if any(bad in low_sender for bad in _IGNORE_SENDER_DOMAINS):
        return None
    blob = f"{subject}\n{body[:2500]}"
    low = blob.lower()
    if "job alert" in low or "recommended jobs" in low or "jobs matching" in low:
        return None

    matched_status = None
    for st, triggers in _STATUS_MAP:
        if any(t in low for t in triggers):
            matched_status = st
            break
    if not matched_status:
        return None

    # Extract sender display name or domain as company guess
    company = ""
    disp_match = re.match(r'^"?([^"<@]+)"?\s*<', sender or "")
    if disp_match:
        cand = disp_match.group(1).strip()
        cand = re.sub(r"\b(talent|recruiting|recruitment|careers|hr|team|no-?reply|jobs|early careers)\b", "", cand, flags=re.I).strip(" -|@")
        if cand and len(cand) > 1:
            company = cand
    if not company and "@" in (sender or ""):
        dom = sender.split("@")[-1].split(">")[0].split(".")[0]
        if dom not in ("myworkday", "greenhouse", "lever", "ashbyhq", "smartrecruiters", "icims", "successfactors", "gmail"):
            company = dom.capitalize()

    role_match = re.search(
        r"(?:for|position of|role of|application to|applying to|regarding your application for)\s+([A-Z][A-Za-z0-9 /&\-–—]{4,70})",
        blob,
    )
    role_title = role_match.group(1).strip(" .,-") if role_match else "Role unspecified"
    return {
        "company_name": company or "Unknown Employer",
        "role_title": role_title,
        "status": matched_status,
        "raw_snippet": f"{subject} | {body[:220]}",
    }


_LLM_STATUSES = ("applied", "acknowledged", "oa_pending", "interview", "offer", "rejected", "withdrawn")


def _classify_email_llm(subject: str, sender: str, body: str) -> dict[str, Any] | None | bool:
    """Ask the local model what a recruiting email is about.

    Returns the parsed dict, None if it isn't about one of my applications, or False if the model
    couldn't be reached (caller falls back to keyword rules).
    """
    prompt = f"""You read emails from a student's inbox who is applying for graduate tech jobs.
Decide if this email is a direct update about ONE of the student's own job applications
(confirmation, assessment/test invite, interview invite, rejection, offer, withdrawal).
Job alerts, newsletters, recommendations, marketing, events and university mail are NOT.
The company is the EMPLOYER hiring (not the ATS vendor like Greenhouse/Workday, not the recruiter's name).
"offer" only for an actual job offer. "interview" only for an invitation to interview.

From: {sender}
Subject: {subject}
Body:
{body[:2500]}

Return ONLY JSON:
{{"is_application_update": true|false, "company": "<employer>", "role": "<job title or empty>",
  "status": "applied"|"acknowledged"|"oa_pending"|"interview"|"offer"|"rejected"|"withdrawn"}}"""
    try:
        r = httpx.post(
            f"{OLLAMA_BASE_URL}/api/chat",
            json={
                "model": OLLAMA_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "think": False,
                "format": "json",
                "options": {"temperature": 0, "num_predict": 160},
            },
            timeout=90.0,
        )
        if r.status_code != 200:
            return False
        data = json.loads((r.json().get("message") or {}).get("content") or "{}")
    except Exception:
        return False
    if not data.get("is_application_update"):
        return None
    company = str(data.get("company") or "").strip()
    status = data.get("status") if data.get("status") in _LLM_STATUSES else "acknowledged"
    if not company:
        return None
    return {
        "company_name": company,
        "role_title": str(data.get("role") or "").strip() or "Role unspecified",
        "status": status,
        "raw_snippet": f"{subject} | {body[:220]}",
    }


def sync_live_gmail(
    conn: sqlite3.Connection,
    *,
    gmail_address: str | None = None,
    app_password: str | None = None,
    since_imap: str = "20-Oct-2026",
    max_messages: int = 2500,
) -> dict[str, Any]:
    """Connect to Gmail via IMAP App Password (or OAuth token) and ingest Oct 20 -> today job updates."""
    addr = (gmail_address or os.getenv("GMAIL_ADDRESS", "")).strip()
    pw = (app_password or os.getenv("GMAIL_APP_PASSWORD", "")).strip()
    if not addr or not pw:
        return {
            "ok": False,
            "error": "Gmail credentials missing or expired. Provide GMAIL_ADDRESS and a current 16-char Google App Password to scan Dec 1–14+ live.",
            "scanned": 0,
            "imported": 0,
        }

    scanned = 0
    imported = 0
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        mail.login(addr, pw)
        status, _ = mail.select('"[Gmail]/All Mail"', readonly=True)
        if status != "OK":
            mail.select("INBOX", readonly=True)
        # Let Gmail do the filtering (X-GM-RAW = Gmail search syntax) so thousands of newsletters
        # don't push real application emails past the message cap.
        since_dt = datetime.strptime(since_imap, "%d-%b-%Y")
        gmail_query = (
            f"after:{since_dt:%Y/%m/%d} -category:promotions -category:social -from:me "
            "(application OR applying OR applied OR candidacy OR interview OR assessment OR "
            "hackerrank OR codility OR codesignal OR unfortunately OR offer OR position OR role)"
        )
        try:
            typ, data = mail.search(None, "X-GM-RAW", f'"{gmail_query}"')
        except imaplib.IMAP4.error:
            typ, data = mail.search(None, f"SINCE {since_imap}")
        if typ != "OK" or not data or not data[0]:
            mail.logout()
            return {"ok": True, "scanned": 0, "imported": 0}

        msg_ids = data[0].split()[-max_messages:]
        for mid in reversed(msg_ids):
            scanned += 1
            _, msg_data = mail.fetch(mid, "(BODY.PEEK[])")
            if not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            subject = _decode_mime(msg.get("Subject", ""))
            sender = _decode_mime(msg.get("From", ""))
            date_hdr = msg.get("Date", "")
            body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain":
                        payload = part.get_payload(decode=True)
                        if payload:
                            body = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                            break
            else:
                payload = msg.get_payload(decode=True)
                if payload:
                    body = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")

            if addr.lower() in sender.lower() or any(bad in sender.lower() for bad in _IGNORE_SENDER_DOMAINS):
                continue
            parsed = _classify_email_llm(subject, sender, body)
            if parsed is False:  # model unavailable: keyword rules
                parsed = _classify_email_rule(subject, sender, body)
            if not parsed:
                continue
            try:
                dt_iso = email.utils.parsedate_to_datetime(date_hdr).astimezone(timezone.utc).strftime("%Y-%m-%d")
            except Exception:
                dt_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")

            upsert_application(conn, {
                "company_name": parsed["company_name"],
                "role_title": parsed["role_title"],
                "source": "gmail",
                "status": parsed["status"],
                "applied_at": dt_iso,
                "last_email_at": dt_iso,
                "gmail_message_id": msg.get("Message-ID", ""),
                "raw_snippet": parsed["raw_snippet"],
                "notes": f"Gmail IMAP sync ({dt_iso}): {subject[:120]}",
            })
            # Commit per email: classifying takes seconds each, and holding one write transaction
            # for the whole sync would lock scans out of the database.
            conn.commit()
            imported += 1

        mail.logout()
        set_meta(conn, "last_gmail_sync_at", utcnow_iso())
        return {"ok": True, "scanned": scanned, "imported": imported}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "scanned": scanned, "imported": imported}
