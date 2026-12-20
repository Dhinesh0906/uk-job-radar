"""High-concurrency, checkpointed async ATS & career portal discovery across 50,000+ UK companies."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urldefrag, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from backend.db import normalize_company_name, utcnow_iso
from backend.filter_rules import classify_role_cluster
from backend.scrapers.ats import strip_html
from backend.scrapers.vacancy_identity import employers_match, public_url

DISCOVERY_LOCK = asyncio.Lock()

# (ats_type, pattern, subdomains/slugs that are platform infrastructure rather than a company board)
_ATS_EXTRACTORS: list[tuple[str, re.Pattern[str], frozenset[str]]] = [
    ("workday", re.compile(r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)", re.I), frozenset()),
    ("greenhouse", re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?for=([a-z0-9_-]+)", re.I), frozenset()),
    ("greenhouse", re.compile(r"https?://(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/([a-z0-9_-]+)", re.I), frozenset({"embed"})),
    ("lever", re.compile(r"https?://jobs(?:\.eu)?\.lever\.co/([a-z0-9_-]+)", re.I), frozenset()),
    ("ashby", re.compile(r"https?://jobs\.ashbyhq\.com/([a-z0-9_.-]+)", re.I), frozenset({"api"})),
    ("smartrecruiters", re.compile(r"https?://(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_.-]+)", re.I), frozenset({"oneclick-ui", "sr-jobs"})),
    ("workable", re.compile(r"https?://apply\.workable\.com/([a-z0-9_-]+)", re.I), frozenset({"j", "api", "static"})),
    ("workable", re.compile(r"https?://([a-z0-9-]+)\.workable\.com", re.I), frozenset({"www", "apply", "careers", "resources", "help", "jobs", "static", "workable"})),
    ("teamtailor", re.compile(r"teamtailor\.com/?\?utm_campaign=poweredby&(?:amp;)?utm_content=([a-z0-9.-]+\.[a-z]{2,})", re.I), frozenset()),
    ("teamtailor", re.compile(r"https?://([a-z0-9-]+\.teamtailor\.com)", re.I), frozenset({"app.teamtailor.com", "www.teamtailor.com", "career.teamtailor.com", "support.teamtailor.com", "media.teamtailor.com"})),
    ("bamboohr", re.compile(r"https?://([a-z0-9-]+)\.bamboohr\.com", re.I), frozenset({"www", "app", "help", "api", "partners"})),
    ("pinpoint", re.compile(r"https?://([a-z0-9-]+)\.pinpointhq\.com", re.I), frozenset({"www", "app", "help", "support"})),
    ("recruitee", re.compile(r"https?://([a-z0-9-]+)\.recruitee\.com", re.I), frozenset({"www", "app", "careers-analytics", "api", "support", "d3l6uvwf2gm2vq"})),
    ("personio", re.compile(r"https?://([a-z0-9-]+\.jobs\.personio\.(?:de|com))", re.I), frozenset()),
    ("breezy", re.compile(r"https?://([a-z0-9-]+)\.breezy\.hr", re.I), frozenset({"www", "app", "assets-cdn", "help", "api", "attachments"})),
    ("rippling", re.compile(r"ats\.rippling\.com/(?:[a-z]{2}-[A-Z]{2}/)?([a-z0-9_-]+)/jobs", re.I), frozenset({"api"})),
]

_CAREER_LINK_PAT = re.compile(r"\b(career|careers|jobs|join[- ]us|work[- ]with[- ]us|vacancies|openings|hiring)\b", re.I)
_NON_JOB_PATH_PAT = re.compile(r"/(?:blog|news|resources|services|solutions|platform|products|case-studies|about|pricing|contact|penetration-testing|seo)/", re.I)
_PARKED_DOMAIN = re.compile(r"(?:domain (?:name )?(?:is )?for sale|buy this domain|domain parking|domain is parked)", re.I)


_COUNTRY_TLDS = {"NL": ".nl", "IE": ".ie", "CA": ".ca"}


def _domain_candidates(name_norm: str, countries: str = "") -> list[str]:
    tokens = [t for t in (name_norm or "").split() if t]
    if not tokens or len(tokens) > 4:
        return []
    joined = "".join(tokens)
    dashed = "-".join(tokens)
    cands = [
        f"https://{joined}.co.uk",
        f"https://{joined}.com",
        f"https://{joined}.io",
        f"https://{joined}.ai",
        f"https://{joined}.uk",
    ]
    if len(tokens) > 1:
        cands[2:2] = [f"https://{dashed}.co.uk", f"https://{dashed}.com"]
    # Employers from another country's sponsor list usually live on that country's domain.
    local = [f"https://{joined}{_COUNTRY_TLDS[c]}" for c in (countries or "").split(",") if c in _COUNTRY_TLDS]
    if local:
        cands = local + [c for c in cands if ".co.uk" not in c and not c.endswith(".uk")]
    return cands


def _detect_ats_in_html(html_text: str) -> dict[str, str] | None:
    for ats_type, pat, ignored in _ATS_EXTRACTORS:
        m = next((mm for mm in pat.finditer(html_text) if mm.group(1).lower() not in ignored), None)
        if not m:
            continue
        if ats_type == "workday":
            tenant, wd, site = m.group(1), m.group(2), m.group(3)
            return {
                "ats_type": "workday",
                "ats_slug": site,
                "workday_api_url": f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs",
                "workday_site_url": f"https://{tenant}.{wd}.myworkdayjobs.com/en-US/{site}",
            }
        slug = m.group(1).lower() if ats_type in ("teamtailor", "personio") else m.group(1)
        return {"ats_type": ats_type, "ats_slug": slug, "workday_api_url": "", "workday_site_url": ""}
    return None


def _site_names_company(soup: BeautifulSoup, name: str) -> bool:
    if not name:
        return False
    names = [soup.title.get_text(" ", strip=True) if soup.title else ""]
    if _PARKED_DOMAIN.search(soup.get_text(" ", strip=True)[:2500]):
        return False
    names.extend(str(tag.get("content") or "") for tag in soup.select('meta[property="og:site_name"], meta[property="og:title"]'))
    names.extend(tag.get_text(" ", strip=True) for tag in soup.select("h1")[:2])
    for text in names:
        normalized = normalize_company_name(text)
        compact = name.replace(" ", "")
        if employers_match(name, text) or f" {name} " in f" {normalized} " or compact in normalized.split():
            return True
    return False


def _career_links(soup: BeautifulSoup, page_url: str) -> list[str]:
    paths: dict[str, bool] = {}
    for link in soup.find_all("a", href=True):
        href = link["href"].strip()
        if not href or href.startswith("#"):
            continue
        try:
            url = urldefrag(urljoin(page_url, href)).url
            parsed = urlparse(url)
        except ValueError:
            continue
        if not public_url(url) or url.rstrip("/") == page_url.rstrip("/"):
            continue
        has_career_path = bool(_CAREER_LINK_PAT.search(f"{parsed.netloc}{parsed.path}"))
        if has_career_path or _CAREER_LINK_PAT.search(link.get_text(" ", strip=True)):
            paths[url] = has_career_path
    return sorted(paths, key=paths.__getitem__, reverse=True)[:3]


async def _probe_single_company(client: httpx.AsyncClient, comp: dict[str, Any]) -> dict[str, Any]:
    known_urls = []
    if comp.get("careers_url"):
        known_urls.append(comp["careers_url"])
    if comp.get("domain"):
        dom = comp["domain"]
        known_urls.append(dom if dom.startswith("http") else f"https://{dom}")
    name = comp.get("name_norm") or ""
    candidates = dict.fromkeys([*known_urls, *_domain_candidates(name, comp.get("sponsor_country") or "")])

    checked_domain = ""
    network_issue = ""
    for base_url in candidates:
        if not public_url(base_url):
            continue
        try:
            r = await client.get(base_url, timeout=4.5)
        except httpx.RequestError as exc:
            if base_url in known_urls or isinstance(exc, httpx.TimeoutException):
                network_issue = type(exc).__name__
            continue
        if r.status_code != 200:
            if r.status_code in (403, 408, 429) or r.status_code >= 500:
                network_issue = f"HTTP {r.status_code}"
            continue
        page_url = str(r.url)
        text = r.text[:200_000]
        soup = BeautifulSoup(text, "lxml")
        if base_url not in known_urls and not _site_names_company(soup, name):
            continue
        found_domain = f"{r.url.scheme}://{r.url.netloc.decode()}"
        checked_domain = checked_domain or found_domain

        ats = _detect_ats_in_html(page_url) or _detect_ats_in_html(text)
        if ats:
            return {
                "id": comp["id"], "domain": found_domain, "careers_url": page_url,
                "discover_status": "ats_found", "priority_tier": 1, **ats,
            }
        custom_url = page_url if _looks_like_careers_page(text, page_url, found_domain) else ""
        for link_url in _career_links(soup, page_url):
            try:
                career = await client.get(link_url, timeout=5.0)
            except httpx.RequestError as exc:
                network_issue = type(exc).__name__
                continue
            if career.status_code != 200:
                if career.status_code in (403, 408, 429) or career.status_code >= 500:
                    network_issue = f"Careers page HTTP {career.status_code}"
                continue
            career_url = str(career.url)
            career_html = career.text[:200_000]
            ats = _detect_ats_in_html(career_url) or _detect_ats_in_html(career_html)
            if ats:
                return {
                    "id": comp["id"], "domain": found_domain, "careers_url": career_url,
                    "discover_status": "ats_found", "priority_tier": 1, **ats,
                }
            if not custom_url and _looks_like_careers_page(career_html, career_url, found_domain):
                source_host = urlparse(found_domain).hostname or ""
                target_host = career.url.host
                if source_host.removeprefix("www.") == target_host.removeprefix("www.") or target_host.endswith("." + source_host.removeprefix("www.")) or _site_names_company(BeautifulSoup(career_html, "lxml"), name):
                    custom_url = career_url
        if custom_url:
            return {
                "id": comp["id"], "domain": found_domain, "careers_url": custom_url,
                "ats_type": "custom", "discover_status": "custom_careers",
                "priority_tier": 1 if comp.get("is_uk_sponsor") else 2,
            }

    if network_issue:
        return {"id": comp["id"], "domain": checked_domain, "discover_status": "retry", "last_error": network_issue,
                "discovery_failures": comp.get("discovery_failures", 0) + 1}
    if comp.get("careers_url"):
        # A failed recheck does not erase a previously saved career page.
        return {"id": comp["id"], "careers_url": comp["careers_url"], "ats_type": "custom", "discover_status": "custom_careers"}
    if checked_domain:
        return {"id": comp["id"], "domain": checked_domain, "discover_status": "checked"}
    return {"id": comp["id"], "discover_status": "no_site"}


async def run_discovery_batch(
    _unused_conn: Any = None,
    *,
    batch_size: int = 1000,
    concurrency: int = 75,
    reprobe_before: str = "",
) -> dict[str, int]:
    """Probe the next batch of pending companies concurrently without holding a DB lock.

    With ``reprobe_before`` (ISO timestamp) it instead re-checks already-discovered custom/plain
    sites last probed before that time, upgrading them when a supported job platform is found.
    """
    from backend.db import db_session

    with db_session() as conn:
        if reprobe_before:
            rows = conn.execute(
                """
                SELECT id, name, name_norm, domain, careers_url, is_uk_sponsor, discovery_failures, sponsor_country
                FROM companies
                WHERE discover_status IN ('custom_careers', 'checked')
                  AND (last_discovered_at IS NULL OR last_discovered_at < ?)
                  AND (discovery_retry_at = '' OR discovery_retry_at <= ?)
                ORDER BY is_uk_sponsor DESC, priority_tier ASC, id ASC
                LIMIT ?
                """,
                (reprobe_before, utcnow_iso(), batch_size),
            ).fetchall()
        else:
            recheck_size = batch_size // 5
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
            rows = conn.execute(
                """
                SELECT id, name, name_norm, domain, careers_url, is_uk_sponsor, discovery_failures, sponsor_country
                FROM companies
                WHERE (discovery_retry_at != '' AND discovery_retry_at <= ?)
                   OR (discovery_retry_at = '' AND is_uk_sponsor = 1 AND discover_status IN ('checked', 'no_site')
                       AND (last_discovered_at IS NULL OR last_discovered_at < ?))
                ORDER BY last_discovered_at ASC, priority_tier ASC, id ASC
                LIMIT ?
                """,
                (utcnow_iso(), cutoff, recheck_size),
            ).fetchall()
            rows += conn.execute(
                """
                SELECT id, name, name_norm, domain, careers_url, is_uk_sponsor, discovery_failures, sponsor_country
                FROM companies
                WHERE discover_status = 'pending'
                ORDER BY company_number IS NULL DESC, is_uk_sponsor DESC, sponsor_country != '' DESC,
                         priority_tier ASC, id ASC
                LIMIT ?
                """,
                (batch_size - len(rows),),
            ).fetchall()
    if not rows:
        return {"processed": 0, "ats_found": 0, "custom_careers": 0, "no_site": 0}

    targets = [dict(row) for row in rows]
    sem = asyncio.Semaphore(concurrency)
    stats = {"processed": 0, "ats_found": 0, "custom_careers": 0, "no_site": 0, "checked": 0}

    def save_batch(results: list[dict[str, Any]]) -> None:
        if not results:
            return
        now = utcnow_iso()
        stats["processed"] += len(results)
        with db_session() as conn:
            for res in results:
                st = res["discover_status"]
                stats[st] = stats.get(st, 0) + 1
                failures = res.get("discovery_failures", 0)
                retry_at = (datetime.now(timezone.utc) + timedelta(hours=min(72, 2 ** min(failures, 7)))).isoformat() if failures else ""
                conn.execute(
                    """
                    UPDATE companies SET
                        domain = COALESCE(NULLIF(?, ''), domain),
                        careers_url = COALESCE(NULLIF(?, ''), careers_url),
                        ats_type = COALESCE(NULLIF(?, ''), ats_type),
                        ats_slug = COALESCE(NULLIF(?, ''), ats_slug),
                        workday_api_url = COALESCE(NULLIF(?, ''), workday_api_url),
                        workday_site_url = COALESCE(NULLIF(?, ''), workday_site_url),
                        priority_tier = COALESCE(?, priority_tier),
                        discover_status = CASE WHEN discover_status='ats_found' AND ?!='ats_found' THEN 'ats_found' WHEN ?='retry' THEN CASE WHEN discover_status='pending' THEN 'error' ELSE discover_status END ELSE ? END,
                        discovery_retry_at = ?, discovery_failures = ?, last_error = ?,
                        last_discovered_at = ?
                    WHERE id = ?
                    """,
                    (
                        res.get("domain", ""),
                        res.get("careers_url", ""),
                        res.get("ats_type", ""),
                        res.get("ats_slug", ""),
                        res.get("workday_api_url", ""),
                        res.get("workday_site_url", ""),
                        res.get("priority_tier"),
                        st,
                        st,
                        st,
                        retry_at, failures, res.get("last_error", ""),
                        now,
                        res["id"],
                    ),
                )

    async with httpx.AsyncClient(
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
        follow_redirects=True,
    ) as client:
        async def probe(company: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                try:
                    return await _probe_single_company(client, company)
                except Exception as exc:  # one broken site (e.g. raw ssl.SSLError) must not abort the batch
                    return {"id": company["id"], "discover_status": "retry", "last_error": type(exc).__name__,
                            "discovery_failures": company.get("discovery_failures", 0) + 1}

        pending = [asyncio.create_task(probe(company)) for company in targets]
        batch = []
        try:
            for completed_task in asyncio.as_completed(pending):
                batch.append(await completed_task)
                if len(batch) >= 75:
                    save_batch(batch)
                    batch.clear()
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            save_batch(batch)
    return stats


def _iter_jsonld_jobpostings(soup: BeautifulSoup) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for n in node:
                _walk(n)
        elif isinstance(node, dict):
            t = node.get("@type")
            if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                found.append(node)
            for key in ("@graph", "itemListElement", "item", "mainEntity"):
                if key in node:
                    _walk(node[key])

    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            _walk(json.loads(tag.string or tag.get_text() or ""))
        except Exception:
            continue
    return found


def _jsonld_location(posting: dict[str, Any]) -> str:
    locs = posting.get("jobLocation") or []
    if isinstance(locs, dict):
        locs = [locs]
    parts: list[str] = []
    for loc in locs:
        addr = (loc or {}).get("address") or {}
        if isinstance(addr, str):
            parts.append(addr)
            continue
        country = addr.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        parts.append(", ".join(x for x in (addr.get("addressLocality"), addr.get("addressRegion"), country) if x))
    if not any(parts) and str(posting.get("jobLocationType", "")).upper() == "TELECOMMUTE":
        req = posting.get("applicantLocationRequirements") or {}
        if isinstance(req, list):
            req = req[0] if req else {}
        return f"Remote, {req.get('name', '')}".strip(", ")
    return " | ".join(p for p in parts if p)


_LOCATION_HINT_PAT = re.compile(
    r"\b(?:united kingdom|uk|england|scotland|wales|london|manchester|edinburgh|remote|hybrid|"
    r"united states|usa|india|canada|germany|ireland|poland|netherlands|singapore|australia|"
    r"pune|bangalore|bengaluru|hyderabad|chennai|new york|san francisco|boston|toronto|berlin|dublin)\b",
    re.I,
)


async def scrape_custom_career_pages(
    companies: list[dict[str, Any]],
    *,
    concurrency: int = 35,
) -> list[dict[str, Any]]:
    """Scan discovered custom UK career pages: schema.org JobPosting data first, link text second.

    Location comes from the posting itself (JSON-LD or the surrounding job card), never from the
    company's registered address, so overseas roles on UK companies' sites are filtered correctly.
    """
    sem = asyncio.Semaphore(concurrency)
    jobs: list[dict[str, Any]] = []
    async with httpx.AsyncClient(
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"},
        follow_redirects=True,
    ) as client:
        async def _worker(comp: dict[str, Any]) -> None:
            url = (comp.get("careers_url") or "").strip()
            if not url:
                return
            async with sem:
                try:
                    r = await client.get(url, timeout=8.0)
                    if r.status_code != 200:
                        return
                    soup = BeautifulSoup(r.text[:400_000], "lxml")
                    base = {
                        "external_id": "",
                        "company_id": comp["id"],
                        "company_name": comp["name"],
                        "posted_at": "",
                        "source": "company_site",
                        "is_uk_sponsor_company": bool(comp.get("is_uk_sponsor")),
                    }
                    postings = _iter_jsonld_jobpostings(soup)
                    for p in postings:
                        title = re.sub(r"\s+", " ", str(p.get("title") or "")).strip()
                        if not title:
                            continue
                        jobs.append({
                            **base,
                            "title": title,
                            "location": _jsonld_location(p),
                            "apply_url": str(p.get("url") or r.url),
                            "description": strip_html(str(p.get("description") or ""))[:6000],
                            "posted_at": str(p.get("datePosted") or ""),
                            "default_uk_location": True,
                        })
                    if postings:
                        return

                    seen: set[str] = set()
                    for a in soup.find_all("a", href=True):
                        title = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
                        if len(title) < 8 or len(title) > 100:
                            continue
                        ok, _ = classify_role_cluster(title)
                        if not ok:
                            continue
                        href = urljoin(str(r.url), a["href"].strip())
                        if href in seen or not href.startswith("http"):
                            continue
                        if _NON_JOB_PATH_PAT.search(href):
                            continue
                        seen.add(href)
                        card = a.find_parent(["li", "article", "tr"]) or a.parent
                        card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True) if card else "")[:240]
                        location = card_text if _LOCATION_HINT_PAT.search(card_text.replace(title, " ")) else ""
                        jobs.append({
                            **base,
                            "title": title,
                            "location": location,
                            "apply_url": href,
                            "description": "",
                            # A UK company's own site with no location info is most likely a UK role;
                            # explicit overseas markers in title/card still reject it.
                            "default_uk_location": True,
                        })
                except Exception:
                    return

        await asyncio.gather(*(_worker(c) for c in companies))
    return jobs


_CAREER_PATHS = ("/careers", "/jobs", "/careers/", "/join-us", "/work-with-us", "/vacancies", "/about/careers",
                 "/company/careers", "/en/careers", "/current-vacancies", "/opportunities", "/join")
_CAREER_SUBDOMAINS = ("careers", "jobs")
_CAREER_PAGE_HINT = re.compile(r"\b(careers?|jobs|vacanc(?:y|ies)|open (?:roles|positions)|join (?:us|our team)|we.re hiring)\b", re.I)


def _looks_like_careers_page(html_text: str, final_url: str, home_url: str) -> bool:
    if final_url.rstrip("/") == home_url.rstrip("/"):
        return False  # unknown paths often just redirect to the homepage
    soup = BeautifulSoup(html_text[:300_000], "lxml")
    if _iter_jsonld_jobpostings(soup):
        return True
    title = (soup.title.get_text(" ", strip=True) if soup.title else "")
    h1 = " ".join(h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2"])[:6])
    return bool(_CAREER_PAGE_HINT.search(f"{title} {h1}"))


async def _probe_career_paths(client: httpx.AsyncClient, comp: dict[str, Any]) -> dict[str, Any]:
    dom = comp["domain"] if comp["domain"].startswith("http") else f"https://{comp['domain']}"
    parsed = urlparse(dom)
    home = f"{parsed.scheme}://{parsed.netloc}"
    bare_host = parsed.netloc.removeprefix("www.")
    urls = [f"{home}{p}" for p in _CAREER_PATHS] + [f"https://{sub}.{bare_host}" for sub in _CAREER_SUBDOMAINS]
    for url in urls:
        try:
            r = await client.get(url, timeout=6.0)
        except Exception:
            continue
        if r.status_code != 200:
            continue
        text = r.text[:300_000]
        ats = _detect_ats_in_html(text)
        if ats:
            return {"id": comp["id"], "careers_url": str(r.url), "discover_status": "ats_found", "priority_tier": 1, **ats}
        if _looks_like_careers_page(text, str(r.url), home):
            return {"id": comp["id"], "careers_url": str(r.url), "ats_type": "custom", "discover_status": "custom_careers",
                    "priority_tier": 1 if comp.get("is_uk_sponsor") else 2}
    return {"id": comp["id"]}


async def run_career_path_probe(*, batch_size: int = 2000, concurrency: int = 60, sponsors_only: bool = True) -> dict[str, int]:
    """For companies whose homepage had no careers link, try the usual careers URLs directly."""
    from backend.db import db_session

    with db_session() as conn:
        rows = conn.execute(
            f"""
            SELECT id, domain, is_uk_sponsor FROM companies
            WHERE paths_probed_at IS NULL AND domain != ''
              AND discover_status = 'checked' AND ats_type IN ('unknown', '')
              {"AND (is_uk_sponsor = 1 OR company_number IS NULL OR sponsor_country != '')" if sponsors_only else ""}
            ORDER BY company_number IS NULL DESC, is_uk_sponsor DESC, sponsor_country != '' DESC, id DESC
            LIMIT ?
            """,
            (batch_size,),
        ).fetchall()
    targets = [dict(r) for r in rows]
    sem = asyncio.Semaphore(concurrency)
    results: list[dict[str, Any]] = []
    async with httpx.AsyncClient(
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"},
        follow_redirects=True,
    ) as client:
        async def _worker(comp: dict[str, Any]) -> None:
            async with sem:
                results.append(await _probe_career_paths(client, comp))

        await asyncio.gather(*(_worker(c) for c in targets))

    now = utcnow_iso()
    stats = {"processed": len(results), "ats_found": 0, "custom_careers": 0}
    with db_session() as conn:
        for res in results:
            st = res.get("discover_status")
            if st:
                stats[st] += 1
                conn.execute(
                    """
                    UPDATE companies SET careers_url = ?, ats_type = ?, ats_slug = COALESCE(NULLIF(?, ''), ats_slug),
                        workday_api_url = COALESCE(NULLIF(?, ''), workday_api_url),
                        workday_site_url = COALESCE(NULLIF(?, ''), workday_site_url),
                        discover_status = ?, priority_tier = ?, paths_probed_at = ?
                    WHERE id = ?
                    """,
                    (res["careers_url"], res["ats_type"], res.get("ats_slug", ""), res.get("workday_api_url", ""),
                     res.get("workday_site_url", ""), st, res["priority_tier"], now, res["id"]),
                )
            else:
                conn.execute("UPDATE companies SET paths_probed_at = ? WHERE id = ?", (now, res["id"]))
    return stats
