"""Recruiter emails at small and mid-size employers, so the CV can go straight to a person.

Only addresses the employer published for hiring are kept: an email written in one of its job ads ("send your
CV to jobs@..."), or a careers/HR/contact address on its own website. Nothing is guessed. Hyper-selective
companies and big corporates (200+ open roles on their board) are left out.

Emails are never sent automatically: create_drafts() puts a ready email (CV + cover letter attached) into the
Gmail Drafts folder, the user reviews and presses Send, and refresh_sent() marks what was sent.
"""
from __future__ import annotations

import asyncio
import email.utils
import json
import imaplib
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from backend.db import db_session, normalize_company_name, utcnow_iso
from backend.filter_rules import classify_company_tier, is_recruiter_or_training_scheme

ROOT = Path(__file__).resolve().parents[1]
_EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}(?![\w-])")
_HIRING = re.compile(r"career|job|recruit|talent|hiring|^hr\b|^hr[._-]|humanresources|people|join|^work|apply|applications?|^cv|resume|"
                     r"campus|graduate|early.?career|intern|"
                     r"vacanc|stellen|bewerbung|emploi|candidat|werken|lavora|empleo|rh[._-]|^rh$|saiyo|chaeyong", re.I)
_GENERAL = re.compile(r"^(?:info|hello|hi|contact|office|team|enquir|inquir|mail|admin|kontakt|general|reception|trade|"
                      r"orders?|shop|service|customer|studio|bookings?|events?)", re.I)


def _load_common_words() -> frozenset[str]:
    try:  # lowercase dictionary entries are ordinary words; names are capitalised there ("Andy")
        with open("/usr/share/dict/words", encoding="utf-8", errors="ignore") as f:
            return frozenset(w.strip() for w in f if w.strip() and w.strip().islower())
    except OSError:
        return frozenset()


_COMMON_WORDS = _load_common_words()


def _looks_like_person(local: str) -> bool:
    """sarah.jones / s.jones / sjones / sarah - but not an ordinary word like trade@ or design@."""
    parts = [p for p in re.split(r"[._-]", local.lower()) if p]
    if not parts or any(ch.isdigit() for ch in local) or len(parts) > 3:
        return False
    if len(parts) == 1:
        return 3 <= len(parts[0]) <= 20 and parts[0] not in _COMMON_WORDS
    return all(p.isalpha() for p in parts) and not all(p in _COMMON_WORDS for p in parts)
_NEVER = re.compile(r"no-?reply|do-?not-?reply|privacy|gdpr|dpo|data-?protection|accommodat|accessib|benefits|payroll|"
                    r"invoice|billing|accounts?(?:payable)?$|sales|support|help|press|media|pr$|abuse|security|legal|"
                    r"compliance|unsubscribe|webmaster|postmaster|marketing|partners?|investor|ir$|feedback|complaint|"
                    r"fraud|whistle|ethics|example|sentry|wixpress|domain|test", re.I)
_FREEMAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com", "live.com",
             "proton.me", "protonmail.com", "aol.com", "gmx.de", "web.de", "mail.ru", "qq.com", "naver.com"}
_FILE_EXT = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|css|js)$", re.I)
_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/131 Safari/537.36", "Accept-Language": "en-GB,en;q=0.9"}
_PAGES = ("/careers", "/jobs", "/team", "/our-team", "/people", "/about-us", "/about", "/contact", "/contact-us", "/join-us", "")
# Words around an address that show it belongs to someone who hires (HR, recruiting, talent, people team).
_HR_CONTEXT = re.compile(r"\bhr\b|human resources|recruit|talent|people (?:team|partner|operations|lead|manager)|"
                         r"head of people|people & culture|people and culture|hiring|careers?|personal(?:abteilung|referent)|"
                         r"ressources humaines|\brh\b|reclutamento|recursos humanos|wervings?|채용|人事|採用", re.I)
_NAME_NEAR = re.compile(r"\b([A-Z][a-zà-ÿ'’-]+(?:\s+[A-Z][a-zà-ÿ'’-]+){1,2})\b")
BIG_BOARD = 200  # more open roles than this = big corporate, not the target here


def ensure_table(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS recruiter_contacts (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               company_name TEXT NOT NULL,
               company_norm TEXT NOT NULL,
               company_id INTEGER,
               job_id INTEGER,
               email TEXT NOT NULL,
               kind TEXT NOT NULL,            -- job_ad | careers_page | contact_page
               role_based INTEGER NOT NULL DEFAULT 1,   -- 0 HR person, 1 team inbox (careers@/hr@)
               source_url TEXT NOT NULL DEFAULT '',
               location TEXT NOT NULL DEFAULT '',
               status TEXT NOT NULL DEFAULT 'new',   -- new | drafted | sent | skip
               found_at TEXT NOT NULL,
               drafted_at TEXT NOT NULL DEFAULT '',
               sent_at TEXT NOT NULL DEFAULT '',
               notes TEXT NOT NULL DEFAULT '',
               UNIQUE(email, company_norm)
           )""")
    have = {r[1] for r in conn.execute("PRAGMA table_info(recruiter_contacts)")}
    if "research_json" not in have:
        conn.execute("ALTER TABLE recruiter_contacts ADD COLUMN research_json TEXT NOT NULL DEFAULT ''")
    if "contact_name" not in have:
        conn.execute("ALTER TABLE recruiter_contacts ADD COLUMN contact_name TEXT NOT NULL DEFAULT ''")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)")}
    if "emails_probed_at" not in cols:
        conn.execute("ALTER TABLE companies ADD COLUMN emails_probed_at TEXT")


def _site(host: str) -> str:
    parts = (host or "").lower().removeprefix("www.").split(".")
    keep = 3 if len(parts) > 2 and parts[-2] in {"co", "com", "ac", "org", "net", "gov"} else 2
    return ".".join(parts[-keep:])


_APPLY_CONTEXT = re.compile(r"\bcv\b|résumé|resume|apply|application|send|email|e-mail|contact|questions|bewerb|candidat", re.I)


def judge(address: str, *, company: str, site_host: str = "", from_job_ad: bool = False,
          context: str = "") -> tuple[bool, int]:
    """(keep, role_based). Role-based hiring inboxes always; general inboxes only from the company's own site;
    a named person only when a job ad gave that address for applications."""
    address = address.lower().strip(".")
    local, _, domain = address.partition("@")
    if not domain or _FILE_EXT.search(address) or _NEVER.search(local) or len(local) < 2:
        return False, False
    if domain in _FREEMAIL:
        return (from_job_ad and bool(_HIRING.search(local))), 1
    norm_tokens = [t for t in normalize_company_name(company).split() if len(t) >= 3]
    same_site = bool(site_host) and _site(domain) == _site(site_host)
    named_domain = any(t in domain.replace("-", "") for t in norm_tokens)
    if not (same_site or named_domain):
        return False, 0  # someone else's inbox (an agency, a platform, a parent group)
    if _HIRING.search(local):
        return True, 1  # team inbox: careers@, hr@, recruitment@, talent@ ...
    if _GENERAL.match(local):
        return False, 2  # info@ / hello@ rarely reach anyone who hires
    # A named person: an HR / recruiting / talent person on the company's page, or the address a job ad gives
    # for applications. Never guessed - it has to be written there.
    if not _looks_like_person(local):
        return False, 0
    if from_job_ad:
        return bool(_APPLY_CONTEXT.search(context) or _HR_CONTEXT.search(context)), 0
    return bool(_HR_CONTEXT.search(context)), 0


_AGENCY = re.compile(r"recruit|staffing|personnel|manpower|headhunt|executive search|talent(?:sis| solutions| partners)|"
                     r"\b(?:pasona|akkodis|hays|randstad|adecco|michael page|robert half|kelly services|kforce|"
                     r"harvey nash|hudson|morgan mckinley|nigel frank|jefferson frank|frank recruitment|gi group|"
                     # big consultancies / IT-services giants: not the small-company outreach this is for
                     r"deloitte|pwc|pricewaterhouse|kpmg|ernst|accenture|infosys|tata consultancy|tcs|wipro|hcl|"
                     r"cognizant|capgemini|ibm|tech mahindra|ltimindtree|mindtree|birlasoft|itc infotech|mphasis|"
                     r"hexaware|ntt data|fujitsu|atos|sopra steria|cgi|dxc|bdo|grant thornton|mazars|forvis)\b", re.I)


def _is_big(conn, name: str, company_id: int | None) -> bool:
    """Leave out hyper-selective firms, big corporates and recruitment agencies (the target is the employer)."""
    if classify_company_tier(name) == "big_tech" or is_recruiter_or_training_scheme(name) or _AGENCY.search(name):
        return True
    row = conn.execute("SELECT active_job_count FROM companies WHERE id = ?", (company_id,)).fetchone() if company_id else None
    return bool(row and (row[0] or 0) > BIG_BOARD)


def _save(conn, *, company: str, company_id, job_id, address: str, kind: str, role_based: int, url: str,
          location: str = "", name: str = "") -> bool:
    cur = conn.execute(
        """INSERT INTO recruiter_contacts (company_name, company_norm, company_id, job_id, email, kind, role_based,
                                           source_url, location, found_at, contact_name)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(email, company_norm) DO UPDATE SET
               job_id = COALESCE(recruiter_contacts.job_id, excluded.job_id),
               location = CASE WHEN recruiter_contacts.location = '' THEN excluded.location ELSE recruiter_contacts.location END""",
        (company, normalize_company_name(company), company_id, job_id, address.lower(), kind, int(role_based), url,
         location, utcnow_iso(), name))
    return cur.rowcount == 1 and cur.lastrowid is not None


def harvest_from_jobs() -> dict[str, int]:
    """Emails written in open job ads (descriptions the scanner already stored)."""
    from backend.scrapers.vacancy_identity import is_aggregator_url

    added = 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    with db_session() as conn:
        ensure_table(conn)
        before = conn.execute("SELECT COUNT(*) FROM recruiter_contacts").fetchone()[0]
        rows = conn.execute(
            """SELECT id, company_id, company_name, location, apply_url, description FROM jobs
               WHERE status IN ('new', 'saved', 'applied') AND last_seen_at > ? AND description LIKE '%@%'""",
            (cutoff,)).fetchall()
        for jid, cid, name, location, url, desc in rows:
            if _is_big(conn, name, cid):
                continue
            host = "" if is_aggregator_url(url or "") else (urlsplit(url or "").hostname or "")
            for m in _EMAIL.finditer(desc or ""):
                address = m.group(0)
                context = (desc or "")[max(0, m.start() - 150):m.end() + 60]
                keep, role_based = judge(address, company=name, site_host=host, from_job_ad=True, context=context)
                if keep:
                    _save(conn, company=name, company_id=cid, job_id=jid, address=address, kind="job_ad",
                          role_based=role_based, url=url or "", location=location or "",
                          name=person_name(address, context) if role_based == 0 else "")
        added = conn.execute("SELECT COUNT(*) FROM recruiter_contacts").fetchone()[0] - before
    return {"job_ads_checked": len(rows), "contacts_added": added}


def person_name(address: str, context: str) -> str:
    """The person's name written next to their address, only when it matches the address itself
    ("Sarah Jones ... sarah.jones@acme.com" -> "Sarah Jones")."""
    local = re.sub(r"[^a-z]", "", address.split("@")[0].lower())
    best = ""
    for m in _NAME_NEAR.finditer(context):
        parts = [p.lower() for p in m.group(1).split()]
        if parts and len(parts[0]) >= 3 and parts[0] in local or (len(parts) > 1 and parts[-1] in local and len(parts[-1]) >= 3):
            best = m.group(1)
    return best


def emails_in_page(html: str, page_url: str, company: str) -> list[tuple[str, int, str]]:
    """(email, role_based, kind) published on one of the company's own pages; see contacts_in_page for names."""
    return [(a, rb, k) for a, rb, k, _ in contacts_in_page(html, page_url, company)]


def contacts_in_page(html: str, page_url: str, company: str) -> list[tuple[str, int, str, str]]:
    """(email, role_based, kind, person name) for hiring contacts published on the page."""
    soup = BeautifulSoup(html, "lxml")
    for s in soup(["script", "style", "noscript"]):
        s.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" "))
    contexts: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        if a["href"].lower().startswith("mailto:"):
            address = a["href"][7:].split("?")[0].strip()
            block = a.find_parent(["li", "div", "article", "section", "p", "td"]) or a.parent
            contexts[address.lower()] = re.sub(r"\s+", " ", block.get_text(" ") if block else "")[:600]
    for m in _EMAIL.finditer(text):
        contexts.setdefault(m.group(0).lower(), text[max(0, m.start() - 250):m.end() + 120])
    host = urlsplit(page_url).hostname or ""
    kind = "careers_page" if re.search(r"career|job|join|vacanc|work", page_url, re.I) else (
        "team_page" if re.search(r"team|people|about", page_url, re.I) else "contact_page")
    out = []
    for address, context in contexts.items():
        keep, role_based = judge(address, company=company, site_host=host, context=context)
        if keep:
            out.append((address, role_based, kind, person_name(address, context) if role_based == 0 else ""))
    return out


async def harvest_from_sites(limit: int = 1500, concurrency: int = 30) -> dict[str, int]:
    """Visit each company's own careers/contact pages and keep the hiring inboxes published there.
    Companies with open jobs in the database come first."""
    with db_session() as conn:
        ensure_table(conn)
        rows = [dict(r) for r in conn.execute(
            """WITH open AS (SELECT company_id, COUNT(*) AS n FROM jobs
                             WHERE status IN ('new','saved') AND company_id IS NOT NULL GROUP BY company_id)
               SELECT c.id, c.name, c.domain, c.careers_url, c.active_job_count, COALESCE(open.n, 0) AS open_jobs
               FROM companies c LEFT JOIN open ON open.company_id = c.id
               WHERE c.emails_probed_at IS NULL AND (c.domain != '' OR c.careers_url != '')
                 AND COALESCE(c.active_job_count, 0) <= ?
               ORDER BY open_jobs DESC, c.is_uk_sponsor DESC, c.company_number IS NULL DESC, c.id
               LIMIT ?""", (BIG_BOARD, limit))]
        rows = [r for r in rows if not _is_big(conn, r["name"], r["id"])]
    stats = {"companies": len(rows), "contacts_added": 0, "companies_with_email": 0}
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(headers=_HEADERS, follow_redirects=True, timeout=10.0) as client:
        async def one(r: dict[str, Any]) -> None:
            base = r["domain"] if (r["domain"] or "").startswith("http") else (f"https://{r['domain']}" if r["domain"] else "")
            urls = [u for u in [r["careers_url"]] + [urljoin(base + "/", p.lstrip("/")) for p in _PAGES if base] if u]
            found: dict[str, tuple[int, str, str, str]] = {}
            async with sem:
                for url in dict.fromkeys(urls):
                    try:
                        resp = await client.get(url)
                    except Exception:
                        continue
                    if resp.status_code != 200 or "html" not in resp.headers.get("content-type", "html"):
                        continue
                    for address, role_based, kind, person in contacts_in_page(resp.text[:600_000], str(resp.url), r["name"]):
                        found.setdefault(address, (role_based, kind, str(resp.url), person))
                    if any(rb == 0 for rb, *_ in found.values()):
                        break  # an HR person is the best possible result
            results.append((r, found))
            if found:
                stats["companies_with_email"] += 1

        def flush() -> None:  # one database write per batch, not one connection per company
            with db_session() as conn:
                for r, found in results:
                    for address, (role_based, kind, url, person) in found.items():
                        if _save(conn, company=r["name"], company_id=r["id"], job_id=None, address=address,
                                 kind=kind, role_based=role_based, url=url, name=person):
                            stats["contacts_added"] += 1
                    conn.execute("UPDATE companies SET emails_probed_at = ? WHERE id = ?", (utcnow_iso(), r["id"]))
            results.clear()

        results: list[tuple[dict[str, Any], dict]] = []
        for start in range(0, len(rows), 50):
            await asyncio.gather(*(one(r) for r in rows[start:start + 50]))
            flush()
    return stats


def save_crawler_emails(found: dict[str, tuple[str, str, int, str]]) -> int:
    """Emails the website crawler saw: {email: (company, page_url, role_based, kind)}."""
    added = 0
    with db_session() as conn:
        ensure_table(conn)
        for address, (company, url, role_based, kind) in found.items():
            if not _is_big(conn, company, None) and _save(conn, company=company, company_id=None, job_id=None,
                                                         address=address, kind=kind, role_based=role_based, url=url):
                added += 1
    return added


# ---------- Gmail drafts ----------

def _imap() -> tuple[imaplib.IMAP4_SSL, str]:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    addr, pw = os.getenv("GMAIL_ADDRESS", "").strip(), os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not addr or not pw:
        raise RuntimeError("GMAIL_ADDRESS / GMAIL_APP_PASSWORD missing in .env")
    box = imaplib.IMAP4_SSL("imap.gmail.com")
    box.login(addr, pw)
    return box, addr


def _best_job(conn, contact: dict) -> dict | None:
    if contact.get("job_id"):
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (contact["job_id"],)).fetchone()
        if row:
            return dict(row)
    row = conn.execute(
        """SELECT * FROM jobs WHERE company_norm = ? AND status IN ('new', 'saved')
           ORDER BY (lower(title) LIKE '%graduate%' OR lower(title) LIKE '%junior%' OR lower(title) LIKE '%2027%') DESC,
                    fit_score DESC LIMIT 1""", (contact["company_norm"],)).fetchone()
    return dict(row) if row else None


def _cover_letter_for(job_id: int | None) -> Path | None:
    if not job_id:
        return None
    runs = sorted((ROOT / "data" / "antigravity_runs").glob(f"{job_id}-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for run in runs:
        pdf = next(run.glob("*.pdf"), None)
        if pdf:
            return pdf
    return None


def _page_text(url: str) -> str:
    try:
        r = httpx.get(url, headers=_HEADERS, follow_redirects=True, timeout=15)
        if r.status_code != 200:
            return ""
        soup = BeautifulSoup(r.text[:600_000], "lxml")
        for s in soup(["script", "style", "noscript", "svg"]):
            s.decompose()
        return re.sub(r"\n\s*\n+", "\n", soup.get_text("\n", strip=True))[:8000]
    except Exception:
        return ""


def research(contact: dict) -> dict[str, Any]:
    """What the company does, whether the linked job is really still open, which real role (if any) to name, and
    one or two honest lines linking the candidate to their work. Saved on the contact so it runs once."""
    from backend.answer_bank import load_answers
    from backend.autoapply import llm
    from backend.autoapply.context import fetch_page_text
    from backend.autoapply.research import research_company
    from backend.autoapply.runner import _CLOSED_PAT

    if contact.get("research_json"):
        try:
            return json.loads(contact["research_json"])
        except ValueError:
            pass
    with db_session() as conn:
        job = _best_job(conn, contact)
    job_text, job_open = "", False
    if job:
        job_text = fetch_page_text(re.sub(r"/(application|apply)/?$", "", job["apply_url"])) or ""
        job_open = len(job_text) > 400 and not _CLOSED_PAT.search(job_text[:3000])
    site_url = contact.get("source_url") or ""
    with db_session() as conn:
        row = conn.execute("SELECT domain, careers_url FROM companies WHERE id = ?", (contact.get("company_id"),)).fetchone() \
            if contact.get("company_id") else None
    pages = []
    for url in dict.fromkeys(u for u in (site_url, row["careers_url"] if row else "",
                                         (f"https://{row['domain']}" if row and row["domain"] and not row["domain"].startswith("http")
                                          else (row["domain"] if row else ""))) if u):
        text = _page_text(url)
        if text:
            pages.append(f"[{url}]\n{text[:4000]}")
        if len(pages) >= 2:
            break
    company = _clean_company(contact["company_name"])
    evidence = research_company(company, job["title"] if job_open else "software engineer", contact.get("location") or "")
    answers = load_answers()
    facts = "\n".join(f"- {k}: {(answers.get(k) or '')[:700]}" for k in
                      ("degree", "field_of_study", "university", "strengths", "proudest_project", "extra_projects", "never_claim"))
    llm.use_cloud(True)  # cloud Gemma if the keys are available again, else local Gemma
    llm._THREAD.cloud_wait = 25
    out = llm.chat_json(
        f"""You prepare a short cold email from a graduating student to {company}.
Use ONLY the material below. Never invent products, roles, numbers or skills.

JOB AD (only if marked OPEN):
{("OPEN: " + job['title'] + chr(10) + job_text[:3500]) if job_open else "none / closed"}

COMPANY PAGES:
{chr(10).join(pages)[:7000] or "none"}

WEB RESEARCH:
{(evidence or "none")[:2500]}

CANDIDATE FACTS (true, may be used):
{facts}

Return JSON:
{{"what_they_do": "one plain sentence on what {company} does, from the material",
 "tech_company": true/false (do they build software, data or AI products or have software engineering teams?),
 "role_to_mention": "exact title of a junior/graduate software, data or AI role that the material shows is OPEN now, else empty",
 "focus_area": "the candidate's area that best matches {company}'s work, as a short phrase (e.g. 'AI and LLM applications', 'data engineering', 'backend development', 'iOS apps')",
 "experience_line": "1-2 sentences, first person, describing the candidate's REAL experience in that area using the named projects from the facts, and how it relates to what {company} does; specific, no flattery, no invented facts"}}""",
        max_tokens=700)
    result = {
        "what_they_do": str(out.get("what_they_do") or "").strip(),
        "tech_company": bool(out.get("tech_company", True)),
        "role_to_mention": str(out.get("role_to_mention") or "").strip() if (job_open or pages) else "",
        "focus_area": str(out.get("focus_area") or "").strip(),
        "experience_line": str(out.get("experience_line") or "").strip(),
        "job_id": job["id"] if job and job_open else None,
        "job_closed": bool(job and not job_open),
        "researched_at": utcnow_iso(),
    }
    with db_session() as conn:
        ensure_table(conn)
        conn.execute("UPDATE recruiter_contacts SET research_json = ? WHERE id = ?", (json.dumps(result), contact["id"]))
    return result


DAILY_LIMIT = 5  # a few personal emails a day - nowhere near anything Gmail would flag


def _clean_company(name: str) -> str:
    name = re.sub(r"[,.]?\s+(?:limited|ltd\.?|plc|llp|inc\.?|gmbh|b\.v\.|pte\.? ltd\.?|s\.?a\.?s?|ag|llc)$", "", name.strip(), flags=re.I)
    return name.title() if name.isupper() and len(name) > 4 else name


def _clean_title(title: str, location: str) -> str:
    title = re.split(r"\s+[·|]\s+", title)[0].strip()
    city = re.split(r"[,(/|-]", location or "")[0].strip()
    if len(city) >= 3:
        title = re.sub(rf"[\s,(-]+{re.escape(city)}\b.*$", "", title, flags=re.I).strip()
    from backend.filter_rules import is_uk_location
    from backend.geo import detect_countries
    words = title.rstrip(" ,-").split()
    while len(words) > 2 and (detect_countries(words[-1]) or is_uk_location(words[-1].strip(",()"))):
        words.pop()  # "Graduate Software Developer Glasgow" -> "Graduate Software Developer"
    return " ".join(words).rstrip(" ,-")


def drafts_today() -> int:
    today = datetime.now().astimezone().date().isoformat()
    with db_session() as conn:
        ensure_table(conn)
        rows = conn.execute("SELECT drafted_at FROM recruiter_contacts WHERE drafted_at != ''").fetchall()
    return sum(1 for (ts,) in rows if datetime.fromisoformat(ts).astimezone().date().isoformat() == today)


def compose(contact: dict, job: dict | None, answers: dict, info: dict | None = None) -> tuple[str, str, list[Path]]:
    from backend.autoapply.context import choose_cv

    name = " ".join(x for x in (answers.get("first_name"), answers.get("last_name")) if x) or "Dhinesh Kumar B"
    degree = answers.get("degree") or "B.E."
    if answers.get("field_of_study") and answers["field_of_study"].lower() not in degree.lower():
        degree = f"{degree} in {answers['field_of_study']}"
    company = _clean_company(contact["company_name"])
    if info is not None:  # research decides: only a role that is really open gets named
        if not info.get("job_id"):
            job = None
        role_named = info.get("role_to_mention") or ""
    else:
        role_named = ""
    if job:
        job = {**job, "title": _clean_title(job["title"], job.get("location") or "")}
    university = answers.get("university") or ""
    role = (job or {}).get("title") or "graduate / junior software engineering roles"
    cv_kind, cv_path = choose_cv(job or {"title": role}, answers)
    focus = ((info or {}).get("focus_area") or "").strip()
    experience = ((info or {}).get("experience_line") or "").strip()
    if job or role_named:
        subject = f"Application: {job['title'] if job else role_named} - {name} (CS graduate, May 2027)"
    else:  # no open role: lead with experience in their field, never name a role they may not have
        subject = f"CS graduate (May 2027) with {focus} experience - {name}" if focus else f"CS graduate (May 2027) - {name}"
    if job:
        opening = f"I'm writing to apply for the {job['title']} role at {company}."
    elif role_named:
        opening = f"I saw that {company} is hiring for a {role_named}, and I'd like to apply."
    elif focus:
        opening = (f"I'm a final-year Computer Science student with hands-on experience in {focus}, and {company}'s work "
                   "is very close to what I've been building, so I wanted to introduce myself.")
    else:
        opening = f"I wanted to introduce myself to {company}."
    personal = experience
    links = " | ".join(x for x in (answers.get("linkedin"), answers.get("github"), answers.get("portfolio")) if x)
    body = (
        f"{('Hi ' + contact['contact_name'].split()[0]) if contact.get('contact_name') else 'Hello ' + company + ' team'},\n\n"
        f"{opening}{' ' + personal if personal else ''}\n\n"
        f"I'm in the final year of a {degree}{' at ' + university if university else ''}, graduating in May 2027 and "
        f"available to start from June 2027. "
        f"{'' if (job or role_named) else 'If there is any graduate or junior opening, now or coming up, I would love to be considered. '}"
        f"My CV is attached"
        f"{' along with a cover letter for this role' if _cover_letter_for((job or {}).get('id')) else ''}.\n\n"
        "I'm an Indian citizen, so I would need visa sponsorship, and I'm fully willing to relocate.\n\n"
        "Thank you for your time - I'd be glad to talk whenever suits you.\n\n"
        f"Best regards,\n{name}\n{answers.get('phone') or ''}\n{links}\n"
    )
    files = [ROOT / cv_path if not Path(cv_path).is_absolute() else Path(cv_path)]
    letter = _cover_letter_for((job or {}).get("id"))
    if letter:
        files.append(letter)
    return subject, body, [f for f in files if f.exists()]


def create_drafts(ids: list[int]) -> dict[str, Any]:
    from backend.answer_bank import load_answers

    answers = load_answers()
    room = DAILY_LIMIT - drafts_today()
    if room <= 0:
        return {"drafted": 0, "problems": [f"Daily limit reached ({DAILY_LIMIT} a day). More tomorrow."]}
    made, problems = 0, []
    # Research first (slow: live pages, web search, Gemma) without holding the database or Gmail open.
    ready = []
    with db_session() as conn:
        ensure_table(conn)
        rows = [dict(r) for r in (conn.execute("SELECT * FROM recruiter_contacts WHERE id = ?", (i,)).fetchone()
                                  for i in ids) if r and r["status"] not in ("drafted", "sent", "skip")]
    for contact in rows[:room]:
        try:
            info = research(contact)
        except Exception as exc:
            problems.append(f"{contact['company_name']}: research failed ({type(exc).__name__}), not drafted")
            continue
        if not info.get("tech_company", True):
            with db_session() as conn:
                conn.execute("UPDATE recruiter_contacts SET status='skip', notes=? WHERE id=?",
                             ("not a tech company: " + info.get("what_they_do", "")[:200], contact["id"]))
            problems.append(f"{contact['company_name']}: not a tech company, skipped")
            continue
        ready.append((contact, info))
    if not ready:
        return {"drafted": 0, "problems": problems}
    box, addr = _imap()
    try:
        with db_session() as conn:
            for contact, info in ready:
                cid = contact["id"]
                job = _best_job(conn, contact)
                subject, body, files = compose(contact, job, answers, info)
                msg = EmailMessage()
                msg["From"], msg["To"], msg["Subject"] = addr, contact["email"], subject
                msg["Date"] = email.utils.formatdate(localtime=True)
                msg.set_content(body)
                for f in files:
                    msg.add_attachment(f.read_bytes(), maintype="application", subtype="pdf", filename=f.name)
                status, _ = box.append('"[Gmail]/Drafts"', "\\Draft", imaplib.Time2Internaldate(time.time()),
                                       msg.as_bytes())
                if status != "OK":
                    problems.append(f"{contact['email']}: Gmail refused the draft")
                    continue
                conn.execute("UPDATE recruiter_contacts SET status='drafted', drafted_at=?, job_id=COALESCE(job_id, ?) "
                             "WHERE id=?", (utcnow_iso(), info.get("job_id"), cid))
                made += 1
    finally:
        box.logout()
    return {"drafted": made, "problems": problems}


def refresh_sent() -> dict[str, int]:
    """Mark drafted contacts as sent once Gmail's Sent folder has a mail to them."""
    box, _ = _imap()
    marked = 0
    try:
        box.select('"[Gmail]/Sent Mail"', readonly=True)
        with db_session() as conn:
            ensure_table(conn)
            for cid, address in conn.execute("SELECT id, email FROM recruiter_contacts WHERE status = 'drafted'").fetchall():
                status, data = box.search(None, "TO", f'"{address}"')
                if status == "OK" and data and data[0].split():
                    conn.execute("UPDATE recruiter_contacts SET status='sent', sent_at=? WHERE id=?", (utcnow_iso(), cid))
                    marked += 1
    finally:
        box.logout()
    return {"marked_sent": marked}
