"""Resolve saved leads to the same open UK vacancy on the employer's site."""

from __future__ import annotations

import asyncio
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from backend.config import UK_LOCATION_TOKENS
from backend.db import db_session, normalize_company_name, utcnow_iso
from backend.filter_rules import evaluate_job_deterministically
from backend.scrapers import ats
from backend.scrapers.community_feeds import clean_apply_url
from backend.scrapers.discover import _iter_jsonld_jobpostings
from backend.scrapers.posting import HTTP_HEADERS, Posting, read_public_page, verify_posting
from backend.scrapers.search_index import indexed_search, search_public
from backend.scrapers.vacancy_identity import (
    AGGREGATOR_SOURCES, PREFERRED_PLATFORMS, employer_keys, employers_match, is_aggregator_url, junior_title,
    platform_for, posting_employer_matches, posting_key, public_url, titles_match,
)

_UA = HTTP_HEADERS["User-Agent"]
# Boards that only list UK jobs: a direct employer link from them is UK by construction.
_UK_ONLY_BOARDS = {"gradcracker", "brightnetwork", "warwick_tracker", "targetjobs", "prospects", "kvanta_uk"}
_SOURCES = (*AGGREGATOR_SOURCES, "github_job_lists", "warwick_tracker", "github_newgrad", "kvanta_uk")
_VERIFIABLE_PORTALS = PREFERRED_PLATFORMS | {"rippling", "personio"}
_CITIES = frozenset(UK_LOCATION_TOKENS[8:-1]) | {"teddington", "crewe", "dundee", "derby", "exeter", "basildon"}
_REPORTED_IDS = (482, 509, 511, 512, 519, 943, 1054, 1074, 1511, 1619, 1744)


def is_resolved(url: str) -> bool:
    return bool(public_url(url) and not is_aggregator_url(url))


def _same_locations(expected: str, actual: str) -> bool:
    def cities(text: str) -> set[str]:
        return {city for city in _CITIES if re.search(rf"\b{re.escape(city)}\b", text, re.I)}
    left, right = cities(expected), cities(actual)
    return not (left and right and left.isdisjoint(right))


def _company_matches(expected: str, posting: Posting, trusted: str = "") -> bool:
    actual = re.sub(r"[-_ ]\d+$", "", posting.company)
    if posting_employer_matches(expected, actual, posting.url):
        return True
    return bool(trusted and employers_match(expected, trusted) and employers_match(trusted, actual))


def _search_results(job: dict, max_results: int = 5) -> list[dict]:
    company = job["company_name"].strip()
    title = job["title"].strip()
    return search_public(f'{company} {title} careers apply', max_results=max_results)


def via_search(job: dict[str, Any]) -> str:
    """Legacy candidate finder. Candidate URLs still require verification before persistence."""
    keys = employer_keys(job["company_name"])
    for result in _search_results(job):
        url, title = result.get("url", ""), result.get("title", "")
        text = re.sub(r"[^a-z0-9]", "", (url + " " + title).lower())
        title_options = [title, *re.split(r"\s+[–—-]\s+", title)]
        if platform_for(url) and any(titles_match(job["title"], option) for option in title_options) and any(key in text for key in keys):
            return url
    return ""


async def _source_links(client: httpx.AsyncClient, url: str) -> tuple[list[str], str]:
    if not public_url(url):
        return [], ""
    response = await read_public_page(client, url)
    if response is None or response.status_code != 200:
        return [], ""
    final = str(response.url)
    if not is_aggregator_url(final):
        return [final], ""
    soup = BeautifulSoup(response.content, "lxml")
    expired = ""
    if (urlsplit(final).hostname or "").removeprefix("www.") in {"brightnetwork.co.uk", "gradcracker.com"}:
        entries = _iter_jsonld_jobpostings(soup)
        if len(entries) == 1:
            deadline = str(entries[0].get("validThrough") or "")[:10]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", deadline) and deadline < datetime.now(timezone.utc).date().isoformat():
                expired = f"Source listing expired on {deadline}"
    # These are links published by the lead source, never URLs assembled from a role title.
    links = []
    for link in soup.select("a[href]"):
        href = link["href"]
        label = link.get_text(" ", strip=True).lower()
        if "/out/" in href or ("apply" in label and "applyiq" not in label and "apply iq" not in label):
            candidate = urljoin(final, href)
            if public_url(candidate) and (not is_aggregator_url(candidate) or "/out/" in urlsplit(candidate).path):
                links.append(candidate)
    results = []
    for link in list(dict.fromkeys(links))[:3]:
        if "/out/" not in urlsplit(link).path or not is_aggregator_url(link):
            results.append(link)
            continue
        out = await read_public_page(client, link)
        if out is None or out.status_code != 200:
            continue
        if not is_aggregator_url(str(out.url)):
            results.append(str(out.url))
            continue
        redirect = BeautifulSoup(out.content, "lxml").select_one('meta[http-equiv="refresh" i]')
        if redirect:
            match = re.search(r"\burl\s*=\s*(.+)", redirect.get("content", ""), re.I)
            if match:
                dest = urljoin(str(out.url), match[1].strip(" '\x22"))
                if is_resolved(dest):
                    results.append(dest)
    return results, expired


@dataclass(frozen=True)
class Resolution:
    state: str
    evidence: str
    posting: Posting | None = None
    method: str = ""


class Resolver:
    def __init__(self, client: httpx.AsyncClient, companies: list[dict], known: list[dict], *,
                 use_search: bool, research: bool = False) -> None:
        self.client = client
        self.use_search = use_search
        self.research = research
        self.companies = defaultdict(list)
        self.known = defaultdict(list)
        self.boards: dict[tuple[str, str], asyncio.Task] = {}
        self.postings: dict[str, asyncio.Task] = {}
        self.search_slots = asyncio.Semaphore(4)
        for company in companies:
            for key in employer_keys(company["name"]):
                self.companies[key].append(company)
        for job in known:
            for key in employer_keys(job["company_name"]):
                self.known[key].append(job)

    def boards_for(self, company_name: str) -> list[dict]:
        unique = {}
        for key in employer_keys(company_name):
            for item in self.companies.get(key, []):
                unique.setdefault((item["ats_type"], item["ats_slug"]), item)
        return list(unique.values())[:3]

    async def _board(self, company: dict) -> list[dict]:
        try:
            return await asyncio.wait_for(ats._FETCHERS[company["ats_type"]](self.client, company), 24)
        except (httpx.HTTPError, ats.BoardGone, TimeoutError, ValueError, TypeError, KeyError):
            return []

    async def _verify(self, url: str, job: dict, board_hint: str = "") -> Posting:
        key = posting_key(url) or url
        if key not in self.postings:
            self.postings[key] = asyncio.create_task(verify_posting(
                self.client, url, company_hint=job["company_name"], board_hint=board_hint,
            ))
        return await asyncio.shield(self.postings[key])

    async def _indexed_candidates(self, job: dict, companies: list[dict]) -> list[dict]:
        async with self.search_slots:
            if not self.research:
                return await asyncio.to_thread(_search_results, job)
            company = job["company_name"].replace('"', '').strip()
            title = job["title"].replace('"', '').strip()
            role = re.sub(r"\s+[–—-]\s+.*$|\s*\(20\d\d[^)]*\)", "", title)
            attempt = job.get("research_attempts", 0)
            network = ("site:job-boards.greenhouse.io OR site:jobs.ashbyhq.com",
                       "site:jobs.lever.co OR site:jobs.eu.lever.co",
                       "site:apply.workable.com OR site:jobs.smartrecruiters.com")[attempt % 3]
            primary = f'"{company}" "{role}" careers UK'
            secondary = f'{company} {role} United Kingdom ({network})'
            if attempt % 2 == 0 and companies and companies[0].get("domain"):
                secondary = f'{role} UK site:{companies[0]["domain"]}'
            primary_results, secondary_results = await asyncio.gather(
                *(asyncio.wait_for(indexed_search(self.client, query, recent=False), timeout=18)
                  for query in (primary, secondary)), return_exceptions=True,
            )
            if isinstance(primary_results, Exception) and isinstance(secondary_results, Exception):
                raise TimeoutError("Could not complete either public search")
            first = primary_results[:4] if isinstance(primary_results, list) else []
            second = secondary_results[:4] if isinstance(secondary_results, list) else []
            return first + second

    async def _linked_page_shows_title(self, url: str, job: dict) -> Resolution | None:
        """A UK-only job board linked straight to this employer page. If the page is live and shows the
        role's title, it is the application page even without structured JobPosting data (TPP, Midsummer)."""
        if not is_resolved(url) or is_aggregator_url(url):
            return None
        page = await read_public_page(self.client, url)
        if page is None or page.status_code != 200:
            return None
        text = BeautifulSoup(page.content, "lxml").get_text(" ", strip=True)
        if re.search(r"no longer (?:available|accepting)|position has been filled|vacancy (?:is )?closed|"
                     r"applications (?:are )?(?:now )?closed", text, re.I):
            return Resolution("closed", f"Employer page says the vacancy is closed ({job['source']} link)")
        heads = [h.get_text(" ", strip=True) for h in BeautifulSoup(page.content, "lxml").select("h1, h2, title")][:8]
        if not any(titles_match(job["title"], h) for h in heads):
            return None
        posting = Posting(url=str(page.url), state="open", title=job["title"], company=job["company_name"],
                          location=job["location"] or "United Kingdom", countries=("gb",),
                          evidence=f"Employer page linked by {job['source']} (UK-only board) shows this role")
        return Resolution("open", posting.evidence, posting, "source_link_page")

    async def check(self, job: dict) -> Resolution:
        original = job["apply_url"]
        companies = self.boards_for(job["company_name"])
        tried = set()
        fallbacks: list[Resolution] = []
        matches: list[Resolution] = []

        async def consider(url: str, method: str, *, trusted: str = "", board_hint: str = "") -> None:
            if not is_resolved(url) or url in tried:
                return
            tried.add(url)
            vacancy = await self._verify(url, job, board_hint)
            if vacancy.state != "open":
                if method in {"stored_link", "source_link"}:
                    fallbacks.append(Resolution(vacancy.state, vacancy.evidence, vacancy, method))
                return
            same_title = titles_match(job["title"], vacancy.title)
            if not same_title or not _company_matches(job["company_name"], vacancy, trusted):
                if method == "stored_link":
                    fallbacks.append(Resolution("mismatch", f"Employer returned {vacancy.company} · {vacancy.title}", vacancy, method))
                return
            if vacancy.scope == "non_uk":
                if method != "indexed_search":
                    fallbacks.append(Resolution("non_uk", f"Employer location: {vacancy.location or ', '.join(vacancy.countries)}", vacancy, method))
                return
            if vacancy.scope == "unknown":
                if method in {"stored_link", "source_link"}:
                    fallbacks.append(Resolution("unverified", "Employer posting did not confirm a UK location", vacancy, method))
                return
            if not _same_locations(job["location"], vacancy.location):
                if method in {"stored_link", "source_link"}:
                    fallbacks.append(Resolution("mismatch", f"Employer UK location differs: {vacancy.location}", vacancy, method))
                return
            matches.append(Resolution("open", f"{vacancy.evidence} · {vacancy.location}", vacancy, method))

        if is_resolved(original):
            hint = next((c["ats_slug"] for c in companies if c["ats_type"] == "greenhouse"), "")
            await consider(original, "stored_link", board_hint=hint)
            if matches:
                return matches[0]
            if job["source"] not in _SOURCES and fallbacks:
                return fallbacks[0]

        source_url = job.get("source_url") or original
        if is_aggregator_url(source_url):
            links, source_expiry = await _source_links(self.client, source_url)
            gh_hint = next((c["ats_slug"] for c in companies if c["ats_type"] == "greenhouse"), "")
            for link in links:
                # Embedded Greenhouse jobs (?gh_jid= on the employer's own domain) are read via the board API.
                await consider(link, "source_link", board_hint=gh_hint)
                if not matches and job["source"] in _UK_ONLY_BOARDS:
                    if found := await self._linked_page_shows_title(link, job):
                        (matches if found.state == "open" else fallbacks).append(found)
            if matches:
                return self._choose(matches)
            if source_expiry and not (job.get("vacancy_state") == "open" and is_resolved(original)):
                fallbacks.append(Resolution("closed", source_expiry, method="source_deadline"))

        candidates = []
        for company in companies:
            key = (company["ats_type"], company["ats_slug"])
            if key not in self.boards:
                self.boards[key] = asyncio.create_task(self._board(company))
            for vacancy in await asyncio.shield(self.boards[key]):
                candidates.append((vacancy, "employer_board", company["name"], company["ats_slug"]))
        for key in employer_keys(job["company_name"]):
            candidates.extend((row, "known_employer", "", "") for row in self.known[key])
        candidates = [entry for entry in candidates if titles_match(job["title"], entry[0].get("title") or "")]
        candidates.sort(key=lambda entry: (
            posting_key(entry[0]["apply_url"]) != posting_key(original),
            platform_for(entry[0]["apply_url"]) not in PREFERRED_PLATFORMS,
        ))
        for vacancy, method, trusted, board in candidates[:6]:
            await consider(vacancy["apply_url"], method, trusted=trusted, board_hint=board)
        if matches:
            return self._choose(matches)
        # A source-confirmed closed posting or an exact overseas vacancy does not need a web search.
        for state in ("non_uk", "closed", "mismatch"):
            if result := next((item for item in fallbacks if item.state == state), None):
                return result

        if self.use_search and job["source"] in _SOURCES:
            results = await self._indexed_candidates(job, companies)
            for result in results[:8 if self.research else 5]:
                candidate = result.get("url", "")
                if not platform_for(candidate) and len(urlsplit(public_url(candidate)).path.rstrip("/").split("/")) < 2:
                    continue
                await consider(candidate, "indexed_search")
            if matches:
                return self._choose(matches)
            if overseas := next((item for item in fallbacks if item.state == "non_uk"), None):
                return overseas
        if transient := next((item for item in fallbacks if item.state == "transient"), None):
            return transient
        return Resolution("unresolved", "No uniquely matching open employer posting with a confirmed UK location")

    @staticmethod
    def _choose(matches: list[Resolution]) -> Resolution:
        distinct = {posting_key(match.posting.url): match for match in matches}
        if len(distinct) == 1:
            return next(iter(distinct.values()))
        return Resolution("unresolved", "Multiple distinct employer requisitions match this lead")


def _tracked_rows(limit: int, freshness_limit: int, force: bool, *, research: bool = False
                  ) -> tuple[list[dict], list[dict], list[dict]]:
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=12)).isoformat()
    with db_session() as conn:
        rows = [dict(row) for row in conn.execute(
            """SELECT * FROM jobs WHERE status IN ('new','saved') OR
                (status='ignored' AND vacancy_previous_status IN ('new','saved')) ORDER BY id"""
        )]
        attempts = {row["job_id"]: dict(row) for row in conn.execute("SELECT * FROM vacancy_research")} if research else {}
        if force:
            marks = ",".join("?" for _ in _REPORTED_IDS)
            rows += [dict(row) for row in conn.execute(
                f"SELECT * FROM jobs WHERE id IN ({marks}) AND status='ignored' AND vacancy_previous_status=''",
                _REPORTED_IDS,
            )]
        company_rows = [dict(row) for row in conn.execute(
            f"""SELECT * FROM companies WHERE ats_type IN ({','.join('?' for _ in ats.JSON_ATS_TYPES)})
                AND ats_slug!='' ORDER BY is_uk_sponsor DESC, priority_tier ASC, id ASC""",
            ats.JSON_ATS_TYPES,
        )]
        # A previously verified employer account also identifies the board for an
        # unresolved sibling listing, including an overseas account mislabeled by a feed.
        for row in conn.execute(
            """SELECT company_name, company_id, apply_url, is_uk_sponsor_company FROM jobs
               WHERE vacancy_state IN ('open','non_uk') AND apply_url!=''"""
        ):
            url = row["apply_url"]
            platform = platform_for(url)
            parts = urlsplit(url).path.strip("/").split("/")
            if platform not in {"greenhouse", "ashby", "lever", "workable"} or len(parts) < 2:
                continue
            slug = parts[0]
            if not re.fullmatch(r"[a-zA-Z0-9._-]+", slug) or (platform == "workable" and parts[1] != "j"):
                continue
            if platform == "greenhouse" and parts[1] != "jobs":
                continue
            company_rows.append({"id": row["company_id"], "name": row["company_name"],
                                 "name_norm": normalize_company_name(row["company_name"]),
                                 "ats_type": platform, "ats_slug": slug,
                                 "is_uk_sponsor": row["is_uk_sponsor_company"]})
    known = [row for row in rows if is_resolved(row["apply_url"]) and row["source"] not in _SOURCES]
    if research:
        pending = []
        fresh_direct = []
        today = now.astimezone(ZoneInfo("Europe/London")).replace(hour=0, minute=0, second=0, microsecond=0)
        start_of_day = today.astimezone(timezone.utc).isoformat()
        for row in rows:
            is_copy = row["vacancy_state"] == "open" and is_aggregator_url(row["apply_url"])
            if row["status"] not in {"new", "saved"} or (
                not is_copy and row["vacancy_state"] not in {"unverified", "unresolved"}
            ):
                continue
            retry = attempts.get(row["id"], {})
            if force or retry.get("next_check_at", "") <= now.isoformat():
                candidate = {**row, "research_attempts": retry.get("attempts", 0),
                             "next_research_at": retry.get("next_check_at", "")}
                direct = is_resolved(row["apply_url"]) and (
                    platform_for(row["apply_url"]) or row["source"] == "company_site"
                )
                if row["discovered_at"] >= start_of_day and direct:
                    fresh_direct.append(candidate)
                elif is_copy or row["source"] in _SOURCES:
                    pending.append(candidate)
        pending.sort(key=lambda row: (
            row["research_attempts"] > 0, row["source"] not in AGGREGATOR_SOURCES,
            row["next_research_at"], row["discovered_at"], row["id"],
        ))
        source_positions: Counter = Counter()
        for row in pending:
            group = (row["research_attempts"] > 0, row["source"])
            row["research_source_position"] = source_positions[group]
            source_positions[group] += 1
        pending.sort(key=lambda row: (
            row["research_attempts"] > 0, row["source"] not in AGGREGATOR_SOURCES, row["research_source_position"],
        ))
        fresh_direct.sort(key=lambda row: (
            not junior_title(row["title"]), not row["is_uk_sponsor_company"],
            row["next_research_at"], row["id"],
        ))
        reserved = min(limit // 5, len(fresh_direct))
        return (pending[:limit - reserved] + fresh_direct)[:limit], company_rows, known
    eligible = [row for row in rows if force or row["vacancy_checked_at"] < cutoff]
    eligible.sort(key=lambda row: (
        row["id"] not in _REPORTED_IDS, not junior_title(row["title"]),
        not row["is_uk_sponsor_company"], row["vacancy_checked_at"], -row["fit_score"], row["id"],
    ))
    resolve = [row for row in eligible if row["source"] in _SOURCES and
               (is_aggregator_url(row["apply_url"]) or row["vacancy_state"] in {"unverified", "unresolved"})]
    resolver_ids = {row["id"] for row in resolve}
    check = [row for row in eligible if row["id"] not in resolver_ids and is_resolved(row["apply_url"])]
    return resolve[:limit] + check[:freshness_limit], company_rows, known


def _record_research_attempt(job: dict, state: str) -> None:
    if state in {"active_attempt", "changed_while_checking"}:
        return
    attempts = job["research_attempts"] + 1
    delay = min(12, 2 ** min(attempts - 1, 4)) if state == "transient" else min(168, 12 * 2 ** min(attempts - 1, 4))
    next_check = (datetime.now(timezone.utc) + timedelta(hours=delay)).replace(microsecond=0).isoformat()
    with db_session() as conn:
        conn.execute(
            """INSERT INTO vacancy_research(job_id,attempts,next_check_at,last_outcome) VALUES(?,?,?,?)
               ON CONFLICT(job_id) DO UPDATE SET attempts=excluded.attempts,
               next_check_at=excluded.next_check_at,last_outcome=excluded.last_outcome""",
            (job["id"], attempts, next_check, state),
        )


def apply_resolution(job: dict, result: Resolution) -> str:
    now = utcnow_iso()
    state, evidence, vacancy = result.state, result.evidence[:600], result.posting
    with db_session() as conn:
        has_attempts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='apply_attempts'"
        ).fetchone()
        if has_attempts and conn.execute(
            """SELECT 1 FROM apply_attempts t JOIN apply_runs r ON r.id=t.run_id
               WHERE t.job_id=? AND t.outcome='running' AND r.status='running'""", (job["id"],)
        ).fetchone():
            return "active_attempt"
        conditions = "id=? AND apply_url=? AND status=? AND vacancy_checked_at=? AND status!='applied'"
        args = (job["id"], job["apply_url"], job["status"], job["vacancy_checked_at"])
        if state in {"transient", "unresolved", "unverified"}:
            checked_copy = state != "transient" and job["vacancy_state"] == "open" and is_aggregator_url(job["apply_url"])
            if not checked_copy and job["vacancy_state"] in {"open", "closed", "non_uk", "mismatch", "duplicate"}:
                changed = conn.execute(
                    f"UPDATE jobs SET vacancy_checked_at=?, vacancy_check_error=? WHERE {conditions}",
                    (now, evidence, *args),
                ).rowcount
            else:
                changed = conn.execute(
                    f"""UPDATE jobs SET vacancy_checked_at=?, vacancy_check_error=?, vacancy_evidence='',
                        vacancy_state='unresolved' WHERE {conditions}""",
                    (now, evidence, *args),
                ).rowcount
            return state if changed else "changed_while_checking"

        if state == "open" and vacancy:
            verified_url = clean_apply_url(vacancy.url)
            key = posting_key(verified_url)
            duplicate = conn.execute(
                """SELECT id FROM jobs WHERE id!=? AND (
                       (posting_key!='' AND posting_key=?) OR apply_url=?
                   ) AND (status!='ignored' OR vacancy_state='open')
                   ORDER BY status='applied' DESC, is_uk_sponsor_company DESC, id ASC LIMIT 1""",
                (job["id"], key, verified_url),
            ).fetchone()
            if duplicate and not (posting_key(job["apply_url"]) == key and job["source"] not in _SOURCES):
                state, evidence = "duplicate", f"Same employer requisition as Radar job {duplicate['id']}"
            else:
                role = evaluate_job_deterministically(
                    company_name=job["company_name"], title=vacancy.title, location=vacancy.location or "United Kingdom",
                    description=vacancy.description, is_uk_sponsor_company=bool(job["is_uk_sponsor_company"]),
                )
                evidence_signal = role.work_authorisation_signal
                if evidence_signal == "unknown" and job["work_authorisation_signal"] == "explicit_no":
                    evidence_signal = "explicit_no"
                changed = conn.execute(
                    f"""UPDATE jobs SET
                        source_url=CASE WHEN source_url='' AND apply_url!=? THEN apply_url ELSE source_url END,
                        apply_url=?, posting_key=?, resolved_via=?, vacancy_state='open', vacancy_checked_at=?,
                        vacancy_evidence=?, vacancy_check_error='', location=?, posted_at=COALESCE(NULLIF(?,''),posted_at),
                        description=COALESCE(NULLIF(?,''),description),
                        work_authorisation_signal=?,
                        work_authorisation_evidence=COALESCE(NULLIF(?,''),work_authorisation_evidence),
                        sponsorship_signal=CASE WHEN ?='explicit_no' THEN 'explicit_no'
                          WHEN ?='explicit_yes' THEN 'explicit_yes' ELSE sponsorship_signal END,
                        status=CASE WHEN status='ignored' AND vacancy_previous_status!=''
                          THEN vacancy_previous_status ELSE status END,
                        ignore_reason=CASE WHEN vacancy_previous_status!='' THEN '' ELSE ignore_reason END,
                        vacancy_previous_status=''
                    WHERE {conditions}""",
                    (verified_url, verified_url, key, result.method, now, evidence,
                     vacancy.location or "United Kingdom", vacancy.posted_at, vacancy.description, evidence_signal,
                     role.work_authorisation_evidence, evidence_signal, evidence_signal, *args),
                ).rowcount
                if not changed:
                    return "changed_while_checking"
                return "resolved" if is_aggregator_url(job["apply_url"]) else "open"

        if state in {"closed", "non_uk", "mismatch", "duplicate"}:
            location = vacancy.location if vacancy and state == "non_uk" else ""
            changed = conn.execute(
                f"""UPDATE jobs SET vacancy_state=?, vacancy_checked_at=?, vacancy_evidence=?, vacancy_check_error='',
                    location=COALESCE(NULLIF(?,''),location),
                    vacancy_previous_status=CASE WHEN status IN ('new','saved') AND ?!='duplicate'
                        THEN status ELSE vacancy_previous_status END,
                    ignore_reason=CASE WHEN status IN ('new','saved') OR ignore_reason='' THEN ? ELSE ignore_reason END,
                    status='ignored' WHERE {conditions}""",
                (state, now, evidence, location, state, f"vacancy_{state}", *args),
            ).rowcount
            if not changed:
                return "changed_while_checking"
        return state


def seed_posting_keys() -> None:
    with db_session() as conn:
        rows = conn.execute("SELECT id,apply_url FROM jobs WHERE posting_key='' AND apply_url!=''").fetchall()
        keys = ((posting_key(row["apply_url"]), row["id"]) for row in rows if is_resolved(row["apply_url"]))
        conn.executemany("UPDATE jobs SET posting_key=? WHERE id=? AND posting_key=''", keys)


async def reconcile_vacancies(*, limit: int = 45, freshness_limit: int = 35,
                              use_search: bool = True, force: bool = False, write: bool = True,
                              progress=None, research: bool = False) -> dict:
    if write and not research:
        seed_posting_keys()
    jobs, companies, known = _tracked_rows(limit, freshness_limit, force, research=research)
    counts: Counter = Counter()
    platforms: Counter = Counter()
    by_source: dict[str, Counter] = defaultdict(Counter)
    semaphore = asyncio.Semaphore(14)
    async with httpx.AsyncClient(headers=HTTP_HEADERS, follow_redirects=False, limits=httpx.Limits(max_connections=30)) as client:
        resolver = Resolver(client, companies, known, use_search=use_search, research=research)

        async def check(job: dict) -> tuple[dict, Resolution]:
            async with semaphore:
                try:
                    return job, await asyncio.wait_for(resolver.check(job), timeout=73)
                except (TimeoutError, httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
                    return job, Resolution("transient", "Vacancy check timed out or returned unexpected data")

        checking = [asyncio.create_task(check(job)) for job in jobs]
        try:
            for future in asyncio.as_completed(checking):
                job, result = await future
                state = apply_resolution(job, result) if write else result.state
                if write and research:
                    _record_research_attempt(job, state)
                counts[state] += 1
                by_source[job["source"]][state] += 1
                if state in {"open", "resolved"} and result.posting:
                    platforms[platform_for(result.posting.url) or "company_site"] += 1
                if progress:
                    progress(job, result, state)
        finally:
            for task in checking:
                task.cancel()
            await asyncio.gather(*checking, return_exceptions=True)
            shared = [*resolver.boards.values(), *resolver.postings.values()]
            for task in shared:
                task.cancel()
            await asyncio.gather(*shared, return_exceptions=True)
    return {"checked": len(jobs), "states": dict(counts), "platforms": dict(platforms),
            "by_source": {name: dict(totals) for name, totals in by_source.items()}}


async def validate_feed_postings(items: list[dict], *, only_preferred: bool = False) -> list[dict]:
    """Keep weak copies in Raw Leads until the employer supplies a verified vacancy."""
    output = list(items)
    work = []
    for index, row in enumerate(items):
        if row.get("prefilter_reject") or row.get("verified_vacancy"):
            continue
        url = row.get("apply_url") or ""
        if not is_resolved(url) or platform_for(url) not in _VERIFIABLE_PORTALS:
            if only_preferred and row.get("default_uk_location"):
                output[index] = {**row, "default_uk_location": False}
            continue
        if not evaluate_job_deterministically(
            company_name=row.get("company_name") or "", title=row.get("title") or "",
            location=row.get("location") or "", description=row.get("description") or "",
            default_uk_location=row.get("default_uk_location", False),
        ).matched:
            continue
        work.append((index, row))
    work.sort(key=lambda pair: (not junior_title(pair[1]["title"]), not pair[1].get("is_uk_sponsor_company")))
    async with httpx.AsyncClient(headers=HTTP_HEADERS, limits=httpx.Limits(max_connections=22)) as client:
        sem = asyncio.Semaphore(12)
        memo: dict[str, asyncio.Task] = {}

        async def one(index: int, row: dict) -> None:
            async with sem:
                url = row["apply_url"]
                if url not in memo:
                    memo[url] = asyncio.create_task(verify_posting(client, url, company_hint=row["company_name"]))
                try:
                    vacancy = await memo[url]
                except (ValueError, TypeError, httpx.HTTPError):
                    vacancy = Posting("transient", url, "Could not verify provider response")
                if (vacancy.state != "open" or vacancy.scope != "uk" or
                        not _company_matches(row["company_name"], vacancy) or not titles_match(row["title"], vacancy.title) or
                        not _same_locations(row.get("location") or "", vacancy.location)):
                    reason = "non_uk_location" if vacancy.state == "open" and vacancy.scope == "non_uk" else "unverified_employer_link"
                    output[index] = {**row, "prefilter_reject": reason, "description": vacancy.evidence}
                    return
                output[index] = {
                    **row, "apply_url": clean_apply_url(vacancy.url), "title": vacancy.title,
                    "location": vacancy.location or "United Kingdom", "description": vacancy.description or row.get("description", ""),
                    "posted_at": vacancy.posted_at or row.get("posted_at", ""), "default_uk_location": False,
                    "verified_vacancy": True, "vacancy_evidence": vacancy.evidence,
                    "source_url": row.get("source_url") or (url if url != vacancy.url else ""),
                    "resolved_via": "employer_verification",
                }

        await asyncio.gather(*(one(index, row) for index, row in work[:100]))
    for index, row in work[100:]:
        output[index] = {**row, "prefilter_reject": "unverified_employer_link", "description": "Verification deferred to keep the scan bounded"}
    return output


def update_from_complete_boards(conn, companies: list[dict], counts: dict[int, int], items: list[dict], now: str) -> int:
    """Retire absent requisitions only from complete, successful public board snapshots."""
    authoritative = {"greenhouse", "lever", "ashby"}
    covered = {company["id"]: company["ats_type"] for company in companies
               if company["ats_type"] in authoritative and counts.get(company["id"], -1) >= 0}
    if not covered:
        return 0
    seen_ids = defaultdict(set)
    seen_urls = defaultdict(set)
    for item in items:
        cid = item.get("company_id")
        if cid in covered and item.get("source") == covered[cid]:
            seen_ids[cid].add(item.get("external_id"))
            seen_urls[cid].add(posting_key(item.get("apply_url") or ""))
    rows = conn.execute(
        """SELECT id, company_id, source, external_id, apply_url, status, vacancy_state, vacancy_previous_status
           FROM jobs WHERE status IN ('new','saved') OR (status='ignored' AND vacancy_previous_status!='')"""
    ).fetchall()
    closed = 0
    for row in rows:
        cid = row["company_id"]
        if covered.get(cid) != row["source"] or not row["external_id"]:
            continue
        key = posting_key(row["apply_url"])
        if row["external_id"] in seen_ids[cid] or (key and key in seen_urls[cid]):
            continue  # Reopening still needs the exact individual posting and location to be verified.
        closed += conn.execute(
            """UPDATE jobs SET status='ignored', ignore_reason='vacancy_closed',
                   vacancy_state='closed', vacancy_checked_at=?, vacancy_previous_status=status,
                   vacancy_evidence='Requisition absent from a complete employer board snapshot',
                   vacancy_check_error='' WHERE id=? AND status IN ('new','saved')""",
            (now, row["id"]),
        ).rowcount
    return closed
