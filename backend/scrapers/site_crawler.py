"""Crawl any website the user pastes and pull every job out of it, the same way a scan would.

Breadth-first, several links deep. On each page:
  * every job board it links to or embeds (Greenhouse, Lever, Ashby, ...) is registered as a company, so this
    crawl and every later scan reads the whole board;
  * schema.org JobPosting data is read directly;
  * Gemma reads pages that look job-related and says which links lead to more jobs (career pages, listings,
    pagination, company sites on a directory) and which links are job postings.
The jobs then go through the normal scan pipeline (filters, dedup, dashboard).

Directory sites work too: from the pasted site, links out to other sites are followed, and on those sites only
career-looking links are followed further.
"""
from __future__ import annotations

import asyncio
import heapq
import json
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from backend.db import db_session, normalize_company_name, utcnow_iso
from backend.geo import detect_countries
from backend.scrapers import ats
from backend.scrapers.discover import _iter_jsonld_jobpostings, _jsonld_location
from backend.scrapers.embedded_ats import _PATTERNS, _NOT_SLUGS
from backend.scrapers.vacancy_identity import public_url

_LOG = logging.getLogger(__name__)
HISTORY = Path(__file__).resolve().parents[2] / "data" / "site_crawls.json"
CRAWLS: dict[str, dict[str, Any]] = {}

_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/131 Safari/537.36", "Accept-Language": "en-GB,en;q=0.9"}
_CAREER = re.compile(r"career|\bjobs?\b|vacanc|openings|open-roles|open roles|positions?\b|\bjoin(?:[- ]?us|[- ]the[- ]team)\b|"
                     r"we'?re hiring|hiring\b|work[- ]?with[- ]?us|work[- ]at|recruit|opportunities|graduate|early[- ]careers|"
                     r"stellen|emploi|vacature|offres|lavora|empleo|채용|求人|採用", re.I)
# A link to one vacancy: /jobs/123, /careers/position/x-uuid, /vacancy/slug, /o/role, ?gh_jid=...
_JOB_LINK = re.compile(r"/(?:jobs?|careers?|positions?|vacanc(?:y|ies)|openings?|roles?|opportunit(?:y|ies)|o|p|stellen|"
                       r"offres?|vacatures?)/(?:[^/?#]+/)*[^/?#]*(?:\d{3,}|[0-9a-f]{8}-|[a-z]+-[a-z]+-[a-z]+)|gh_jid=|jobid=|job_id=", re.I)
_JOBISH = re.compile(r"engineer|developer|software|backend|frontend|full.?stack|data|machine learning|\bml\b|\bai\b|"
                     r"graduate|junior|intern|analyst|devops|cloud|platform|mobile|python|java|react", re.I)
_SKIP = re.compile(r"/apply/?(?:$|\?)|\.(?:pdf|jpe?g|png|gif|svg|webp|zip|mp4|mp3|docx?|xlsx?|pptx?|ics)(?:$|\?)|^mailto:|^tel:|^javascript:|"
                   r"/(?:login|signin|sign-in|signup|register|cart|privacy|cookie|terms|legal|wp-admin|feed)\b|"
                   r"(?:linkedin|facebook|twitter|x|instagram|youtube|tiktok|glassdoor|indeed)\.com", re.I)
_GENERIC_LABEL = re.compile(r"^(?:apply(?: now| here| for this (?:role|job|position))?|learn more|read more|view(?: job| role| details| all.*)?|"
                            r"see (?:details|more|all.*)|more info(?:rmation)?|details|open|explore.*|find out more|show more)$", re.I)
_TITLE_TAIL = re.compile(r"\s+(?:Office|Remote|Location|Locations|Hybrid|On-?site)\s*:.*$", re.I)
_BOARD_HOSTS = re.compile(r"greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|teamtailor\.com|bamboohr\.com|"
                          r"recruitee\.com|personio\.|smartrecruiters\.com|breezy\.hr|pinpointhq\.com|rippling\.com", re.I)


def _site(host: str) -> str:
    parts = (host or "").lower().removeprefix("www.").split(".")
    keep = 3 if len(parts) > 2 and parts[-2] in {"co", "com", "ac", "org", "gov", "net"} else 2
    return ".".join(parts[-keep:])


def _boards_in(html: str) -> set[tuple[str, str]]:
    found = set()
    for kind, pattern in _PATTERNS.items():
        if kind not in ats.JSON_ATS_TYPES:
            continue
        for m in re.finditer(pattern, html, re.I):
            slug = m.group(1).strip("/")
            if slug.lower() not in _NOT_SLUGS and len(slug) > 1:
                found.add((kind, slug))
    return found


def _company_name(soup: BeautifulSoup, url: str) -> str:
    meta = soup.find("meta", property="og:site_name")
    if meta and (meta.get("content") or "").strip():
        return meta["content"].strip()[:80]
    title = (soup.title.string if soup.title and soup.title.string else "").strip()
    parts = [p.strip() for p in re.split(r"\s[|\-–—·:]\s", title) if p.strip()]
    if parts:
        return min(parts, key=lambda p: (_CAREER.search(p) is not None, len(p)))[:80]
    return _site(urlsplit(url).hostname or "").split(".")[0].title()


def _ask_gemma(page_url: str, text: str, links: list[tuple[str, str]]) -> dict[str, Any]:
    from backend.autoapply import llm

    llm.use_cloud(True)  # cloud Gemma first (fast, free), local Gemma if the cloud is busy
    numbered = "\n".join(f"{i}. {t[:90]} -> {u[:160]}" for i, (t, u) in enumerate(links))
    prompt = (
        "You help a job crawler. Below is a web page (text, then its numbered links).\n"
        "1. List every individual job vacancy on this page: title, location (as written, '' if none), the number of "
        "its link if one exists (else -1), and the hiring company ('' if it is the site owner).\n"
        "2. List the numbers of links worth opening to find MORE jobs: careers/jobs pages, job listing pages, "
        "next-page/pagination, department or location filters, and (on directory/list sites) links to the listed "
        "companies' own websites or career pages. Do not pick news, blog, product, login, legal or social links.\n"
        "3. company: the name of the organisation that owns this page.\n"
        'Answer JSON: {"company": "", "jobs": [{"title": "", "location": "", "link": -1, "company": ""}], '
        '"follow": [numbers]}\n\n'
        f"PAGE: {page_url}\n\nTEXT:\n{text[:9000]}\n\nLINKS:\n{numbered}"
    )
    try:
        out = llm.chat_json(prompt, max_tokens=2500)
        return out if isinstance(out, dict) else {}
    except Exception as exc:  # Gemma busy/unavailable: the crawl continues on rules alone
        _LOG.warning("Gemma failed on %s: %s", page_url, exc)
        return {}


def _save_history() -> None:
    try:
        keep = sorted(CRAWLS.values(), key=lambda c: c["started_at"], reverse=True)[:30]
        HISTORY.write_text(json.dumps([{k: v for k, v in c.items() if k != "_seen"} for c in keep], indent=1))
    except OSError:
        pass


def load_history() -> None:
    try:
        for c in json.loads(HISTORY.read_text()):
            if c.get("status") == "running":
                c["status"] = "stopped"
            CRAWLS[c["id"]] = c
    except (OSError, ValueError):
        pass


def new_crawl(url: str, depth: int, max_pages: int, use_ai: bool) -> dict[str, Any]:
    cid = str(int(time.time() * 1000))
    CRAWLS[cid] = {
        "id": cid, "url": url, "depth": depth, "max_pages": max_pages, "use_ai": use_ai,
        "status": "running", "started_at": utcnow_iso(), "finished_at": "",
        "pages": 0, "ai_pages": 0, "current": url, "boards": [], "jobs_found": 0,
        "jobs_matched": 0, "jobs_new": 0, "log": [], "error": "",
    }
    return CRAWLS[cid]


async def run_crawl(crawl: dict[str, Any]) -> None:
    def log(msg: str) -> None:
        crawl["log"] = (crawl["log"] + [msg])[-60:]

    try:
        await _crawl(crawl, log)
        crawl["status"] = "done"
    except Exception as exc:
        _LOG.exception("Site crawl %s failed", crawl["id"])
        crawl["status"] = "failed"
        crawl["error"] = (str(exc) if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}")[:300]
        log(crawl["error"])
    crawl["finished_at"] = utcnow_iso()
    crawl["current"] = ""
    _save_history()


async def _crawl(crawl: dict[str, Any], log) -> None:
    start = crawl["url"].strip().strip("<>\"'").rstrip(".,;:!?)]")
    if not re.match(r"https?://", start):
        start = "https://" + start
    parts = urlsplit(start)
    start = parts._replace(netloc=parts.netloc.rstrip(".")).geturl()
    if not public_url(start):
        raise ValueError("Not a public web address")
    # The first page must open, or the user gets a clear reason instead of an empty "done".
    async with httpx.AsyncClient(headers=_HEADERS, follow_redirects=True, timeout=20.0) as probe:
        problem = ""
        host = urlsplit(start).hostname or ""
        tries = [start] + ([start.replace("://", "://www.", 1)] if not host.startswith("www.") else [])
        for attempt in tries:
            try:
                r = await probe.get(attempt)
            except httpx.ConnectError as exc:
                problem = ("that website doesn't exist (no DNS record) - check the spelling"
                           if "nodename" in str(exc) or "Name or service" in str(exc) else f"couldn't connect ({exc})")
                continue
            except Exception as exc:
                problem = f"couldn't open it ({type(exc).__name__})"
                continue
            if r.status_code == 200:
                start, problem = attempt, ""
                break
            problem = f"the site answered HTTP {r.status_code}" + (" (it blocks bots)" if r.status_code in (401, 403, 429) else "")
        if problem:
            raise ValueError(f"Couldn't open {start}: {problem}")
    crawl["url"] = start
    home = _site(urlsplit(start).hostname or "")
    max_depth, max_pages, use_ai = crawl["depth"], crawl["max_pages"], crawl["use_ai"]

    seen: set[str] = {start}
    queue: list[tuple[float, int, str, int]] = [(-100.0, 0, start, 0)]  # (-priority, order, url, depth)
    order = 0
    boards: dict[tuple[str, str], str] = {}
    jobs: dict[str, dict[str, Any]] = {}
    custom_pages: dict[str, tuple[str, str]] = {}  # host -> (company, listing url) for sites without a board
    emails: dict[str, tuple[str, str, int, str]] = {}  # hiring inboxes published on the pages it reads
    ai_sem = asyncio.Semaphore(3)
    fetch_sem = asyncio.Semaphore(8)
    max_ai = max(10, max_pages // 3)

    def add_job(title: str, location: str, url: str, company: str, description: str = "") -> None:
        title = _TITLE_TAIL.sub("", re.sub(r"\s+", " ", title or "")).strip()
        if _GENERIC_LABEL.match(title):
            title = ""
        if not title and url in jobs:
            title = jobs[url]["title"]
        if not title or not url or len(title) > 140 or _BOARD_HOSTS.search(url):
            return  # board jobs come from the board's own feed, with full details
        old = jobs.get(url)
        if old and (len(old["location"]) >= len(location or "") and len(old["description"]) >= len(description)):
            return
        if old:
            company = company or old["company_name"]
        jobs[url] = {"title": title, "location": (location or "").strip()[:200], "apply_url": url,
                     "company_name": (company or "").strip()[:80], "description": description[:6000]}

    async with httpx.AsyncClient(headers=_HEADERS, follow_redirects=True, timeout=15.0) as client:
        async def visit(url: str, depth: int) -> None:
            nonlocal order
            async with fetch_sem:
                try:
                    r = await client.get(url)
                except Exception:
                    return
            if r.status_code != 200 or "html" not in r.headers.get("content-type", "html"):
                return
            crawl["pages"] += 1
            crawl["current"] = url
            crawl["visited"] = (crawl.get("visited", []) + [url])[-300:]
            page_url = str(r.url)
            html = r.text[:800_000]
            soup = BeautifulSoup(html, "lxml")
            company = _company_name(soup, page_url)
            host = urlsplit(page_url).hostname or ""
            on_home = _site(host) == home

            if "@" in html:
                from backend.recruiter_contacts import emails_in_page
                for address, inbox, kind in emails_in_page(html, page_url, company):
                    emails.setdefault(address, (company, page_url, inbox, kind))
            for board in _boards_in(html + " " + page_url):
                if board not in boards:
                    boards[board] = company
                    log(f"Found {board[0]} board '{board[1]}' on {host}")
            postings = _iter_jsonld_jobpostings(soup)
            for p in postings:
                add_job(str(p.get("title") or ""), _jsonld_location(p), str(p.get("url") or page_url),
                        company, BeautifulSoup(str(p.get("description") or ""), "lxml").get_text(" ")[:6000])

            links: list[tuple[str, str]] = []
            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                if not href or href.startswith("#") or _SKIP.search(href):
                    continue
                try:
                    link = urldefrag(urljoin(page_url, href)).url
                except ValueError:
                    continue
                if not public_url(link) or _SKIP.search(link):
                    continue
                links.append((re.sub(r"\s+", " ", a.get_text(" ", strip=True))[:100], link))
            links = list(dict(((u, (t, u)) for t, u in links)).values())

            job_links: set[str] = set()
            for a in soup.find_all("a", href=True):
                label = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                try:
                    link = urldefrag(urljoin(page_url, a["href"].strip())).url
                except ValueError:
                    continue
                if not (8 <= len(label) <= 140) or not _JOB_LINK.search(link) or _SKIP.search(link) or not public_url(link):
                    continue
                # The job card: the nearest ancestor with a little more text than the link, never a whole section.
                rest = ""
                for parent in a.parents:
                    text_p = re.sub(r"\s+", " ", parent.get_text(" ", strip=True))
                    if len(text_p) > 350:
                        break
                    if len(text_p) >= len(label) + 6:
                        rest = text_p.replace(label, " ").strip()
                        break
                tail = _TITLE_TAIL.search(label)
                title = _TITLE_TAIL.sub("", label)[:110]
                location = next((t for t in (tail.group(0) if tail else "", rest) if t and detect_countries(t)), "")[:200]
                add_job(title, location, link, company)
                job_links.add(link)

            follow_ai: set[int] = set()
            text = soup.get_text("\n", strip=True)
            detail_page = bool(_JOB_LINK.search(page_url)) and not postings
            if detail_page:
                # One vacancy's own page: title, location and description by rule, no Gemma call needed.
                # Only fills what the job list didn't give: list titles and city lists are usually cleaner.
                known = jobs.get(page_url) or {}
                h1 = soup.find("h1")
                title = known.get("title") or (re.sub(r"\s+", " ", h1.get_text(" ", strip=True)) if h1 else "")
                loc_line = known.get("location") or next(
                    (ln for ln in text[:5000].split("\n") if 3 <= len(ln) <= 120 and detect_countries(ln)), "")
                add_job(re.sub(r"^you are applying for\s+", "", title, flags=re.I), loc_line, page_url,
                        known.get("company_name") or company, text[:6000])
            relevant = on_home or _CAREER.search(page_url) or len(_CAREER.findall(text[:20000])) >= 3
            if use_ai and relevant and crawl["ai_pages"] < max_ai and not postings and not detail_page:
                crawl["ai_pages"] += 1
                async with ai_sem:
                    ai = await asyncio.to_thread(_ask_gemma, page_url, text, links[:150])
                company = str(ai.get("company") or company)[:80]
                for j in ai.get("jobs") or []:
                    if not isinstance(j, dict):
                        continue
                    n = j.get("link")
                    link = links[n][1] if isinstance(n, int) and 0 <= n < len(links) else page_url
                    add_job(str(j.get("title") or ""), str(j.get("location") or ""), link,
                            str(j.get("company") or company))
                follow_ai = {n for n in ai.get("follow") or [] if isinstance(n, int)}
                if ai.get("jobs") and not _boards_in(html):
                    custom_pages.setdefault(host, (company, page_url))

            if depth >= max_depth:
                return
            for i, (label, link) in enumerate(links[:300]):
                if link in seen:
                    continue
                link_host = urlsplit(link).hostname or ""
                same_site = _site(link_host) == _site(host)
                careerish = bool(_CAREER.search(link) or _CAREER.search(label))
                if _BOARD_HOSTS.search(link_host):
                    score = 90  # the board page itself confirms the slug (and lists the jobs)
                elif not same_site and not (on_home or careerish or i in follow_ai):
                    continue  # on other sites only career-looking links are followed
                elif not on_home and not same_site and not careerish and i not in follow_ai:
                    continue
                else:
                    score = ((60 if i in follow_ai else 0) + (30 if careerish else 0) + (10 if _JOBISH.search(label) else 0)
                             + (40 if link in job_links and _JOBISH.search(label) else 0))
                    if not same_site:
                        score += 5
                    if not use_ai and score == 0 and not on_home:
                        continue
                seen.add(link)
                order += 1
                heapq.heappush(queue, (-score + depth * 5, order, link, depth + 1))

        while queue and crawl["pages"] < max_pages and crawl["status"] == "running":
            batch = []
            while queue and len(batch) < 8 and crawl["pages"] + len(batch) < max_pages:
                _, _, url, depth = heapq.heappop(queue)
                batch.append(visit(url, depth))
            await asyncio.gather(*batch)
            crawl["jobs_found"] = len(jobs)
            crawl["boards"] = [f"{k}:{s}" for k, s in boards]

    log(f"Crawled {crawl['pages']} pages ({crawl['ai_pages']} read by Gemma): {len(boards)} job boards, "
        f"{len(jobs)} job links")
    if emails:
        from backend.recruiter_contacts import save_crawler_emails
        log(f"Recruiter emails found: {save_crawler_emails(emails)} new (see the Recruiter Emails tab)")
    crawl["current"] = "Saving jobs through the scan pipeline..."
    company_ids = _register(boards, custom_pages, log)
    items = [{**j, "external_id": "", "company_id": None, "posted_at": "", "source": "site_crawl",
              "is_uk_sponsor_company": False, "default_uk_location": False} for j in jobs.values()]
    for item in items:
        item["company_name"] = item["company_name"] or _site(urlsplit(item["apply_url"]).hostname or "").split(".")[0].title()

    from backend.scrapers.orchestrator import run_full_scan

    result = await run_full_scan(run_type="site_crawl", company_ids=tuple(company_ids), include_feeds=False,
                                 extra_items=items, max_llm_jobs=0)
    crawl["jobs_matched"] = int(result.get("jobs_prefiltered") or result.get("prefiltered") or 0)
    crawl["jobs_new"] = int(result.get("jobs_new") or result.get("new") or 0)
    crawl["fetched"] = int(result.get("jobs_fetched") or 0)
    log(f"Saved: {crawl.get('fetched', 0)} jobs read (boards included), {crawl['jobs_matched']} matched your "
        f"filters, {crawl['jobs_new']} new on the dashboard")


def _register(boards: dict[tuple[str, str], str], custom_pages: dict[str, tuple[str, str]], log) -> list[int]:
    ids: list[int] = []
    now = utcnow_iso()
    with db_session() as conn:
        for (kind, slug), company in boards.items():
            row = conn.execute("SELECT id FROM companies WHERE ats_type = ? AND lower(ats_slug) = lower(?)",
                               (kind, slug)).fetchone()
            if not row:
                name = company or slug
                row = conn.execute(
                    "SELECT id FROM companies WHERE name_norm = ? AND ats_type IN ('unknown', 'custom', '')",
                    (normalize_company_name(name),)).fetchone()
                if row:
                    conn.execute("UPDATE companies SET ats_type=?, ats_slug=?, discover_status='ats_found', "
                                 "priority_tier=1 WHERE id=?", (kind, slug, row[0]))
                else:
                    cur = conn.execute(
                        """INSERT INTO companies (name, name_norm, ats_type, ats_slug, is_uk_sponsor, priority_tier,
                                                  discover_status, created_at) VALUES (?, ?, ?, ?, 0, 1, 'ats_found', ?)""",
                        (name, normalize_company_name(name), kind, slug, now))
                    row = (cur.lastrowid,)
                log(f"Added {kind} board '{slug}' to the scanner (read on every scan from now on)")
            ids.append(row[0])
        for host, (company, url) in custom_pages.items():
            norm = normalize_company_name(company or host)
            if conn.execute("SELECT 1 FROM companies WHERE name_norm = ? AND ats_type NOT IN ('unknown', '')",
                            (norm,)).fetchone():
                continue
            conn.execute(
                """INSERT INTO companies (name, name_norm, careers_url, domain, ats_type, is_uk_sponsor, priority_tier,
                                          discover_status, created_at) VALUES (?, ?, ?, ?, 'custom', 0, 2, 'custom_careers', ?)""",
                (company or host, norm, url, host, now))
            log(f"Added careers page {url} to the scanner")
    return ids


load_history()
