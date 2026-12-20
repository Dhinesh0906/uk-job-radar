"""Public community job lists and UK graduate vacancy trackers."""

from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from bs4 import BeautifulSoup

from backend.filter_rules import evaluate_job_deterministically, is_uk_location
from backend.scrapers.posting import verify_posting
from backend.scrapers.vacancy_identity import employers_match, junior_title, platform_for, titles_match

GITHUB_LISTS = (
    ("notify-careers/new-grad-2027-jobs-international", "README.md"),
    ("foundrole/uk-graduate-jobs", "README.md"),
    ("grind-fyi/Software-NewGrad-UK", "README.md"),
    ("Hirly-Me/New-Grad-Software-Engineer-Jobs", "README.md"),
    ("simonesiega/european-tech-opportunities-2027", "README.md"),
    ("Tar-ive/ML_Newgrad_2027", "INTERNATIONAL.md"),
)
KVANTA_URL = "https://kvanta.app/roles/tech/graduate"
WARWICK_URL = "https://warwicktracker.com/graduate-schemes/tech"
OPEN_TO_JUNIORS_URL = "https://opentojuniors.webbyjordan.co.uk/"
_MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\(<?(https?://[^\s)>]+)>?\)")
_REPO_NAME = re.compile(r"[\w.-]+/[\w.-]+")
_INVISIBLE = re.compile(r"[\u200b-\u200f\u2060-\u206f]")
_CLOSED = re.compile(r"🔒|\b(?:closed|filled|expired|opening soon)\b", re.I)
_OVERSEAS = re.compile(r"\b(?:ireland|dublin|paris|antwerp|madrid|usa|united states|germany|india|china)\b", re.I)


def clean_apply_url(url: str) -> str:
    try:
        parts = urlsplit(url.replace("&amp;", "&"))
    except ValueError:
        return ""
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username is not None:
        return ""
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if not key.startswith("utm_") and key not in {"ref", "embed"}]
    return parts._replace(query=urlencode(query), fragment="").geturl()


def public_job(company: str, title: str, location: str, url: str, source: str, *,
               posted_at: str = "", description: str = "", **extra) -> dict:
    return {
        "external_id": "", "company_id": None, "company_name": company, "title": title,
        "location": location, "apply_url": url, "source": source, "description": description,
        "posted_at": posted_at, "is_uk_sponsor_company": False, "default_uk_location": False,
        **extra,
    }


def _plain(markdown: str) -> str:
    return _MARKDOWN_LINK.sub(r"\1", markdown).strip(" *_`")


def parse_github_table(markdown: str) -> list[dict]:
    """Read vacancy tables by their column names, preserving link and row provenance."""
    jobs = []
    columns: dict[str, int] = {}
    company = ""
    for line in markdown.splitlines():
        if not line.lstrip().startswith("|"):
            columns = {}
            company = ""
            continue
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        fields = {cell.lower(): i for i, cell in enumerate(cells)}
        if "company" in fields and "location" in fields and ({"role", "position", "title"} & fields.keys()):
            columns, company = fields, ""
            continue
        if not columns or len(cells) <= max(columns.values()) or all(re.fullmatch(r":?-+:?", c) for c in cells):
            continue
        company_text = _plain(cells[columns["company"]])
        if company_text and company_text not in {"↳", "↑", "〃"}:
            company = company_text
        title_idx = next(columns[key] for key in ("role", "position", "title") if key in columns)
        title = _plain(cells[title_idx])
        location = _plain(cells[columns["location"]])
        if "<" in location:
            location = BeautifulSoup(location, "lxml").get_text(", ", strip=True)
        link = next((match.group(2) for key in ("apply", "listing", "link", "posting")
                     if key in columns and (match := _MARKDOWN_LINK.search(cells[columns[key]]))), "")
        if not link and (match := _MARKDOWN_LINK.search(cells[title_idx])):
            link = match.group(2)
        status = cells[columns["status"]] if "status" in columns else ""
        url = clean_apply_url(link)
        if not (company and title and url and is_uk_location(location)) or "🔒" in line or _CLOSED.search(status):
            continue
        posted = next((_plain(cells[columns[key]]) for key in ("posted", "extracted", "date") if key in columns), "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", posted):
            posted = ""
        if posted and posted < (date.today() - timedelta(days=60)).isoformat():
            continue
        jobs.append(public_job(company, title, location, url, "github_job_lists", posted_at=posted))
    return jobs


async def fetch_github_job_lists(client: httpx.AsyncClient) -> list[dict]:
    repos = dict(GITHUB_LISTS)
    since = (date.today() - timedelta(days=60)).isoformat()
    try:
        res = await client.get("https://api.github.com/search/repositories", params={
            "q": f"graduate jobs UK in:name,description pushed:>={since} archived:false fork:false",
            "sort": "updated", "per_page": 6,
        }, timeout=8)
        if res.is_success:
            for repo in res.json().get("items", []):
                name = repo.get("full_name", "")
                if _REPO_NAME.fullmatch(name):
                    repos.setdefault(name, "README.md")
    except (httpx.HTTPError, ValueError):
        pass  # The maintained lists still run when search is unavailable or rate limited.

    async def read_table(name: str, path: str) -> list[dict]:
        raw_url = f"https://raw.githubusercontent.com/{name}/HEAD/{path}"
        try:
            res = await client.get(raw_url, timeout=12)
            if res.is_success:
                jobs = parse_github_table(res.text[:750_000])
                for job in jobs:
                    job["description"] = f"Listing found in https://github.com/{name}."
                return jobs
        except httpx.HTTPError:
            pass
        return []

    results = await asyncio.gather(*(read_table(name, path) for name, path in repos.items()))
    jobs = {}
    for batch in results:
        for job in batch:
            jobs.setdefault(job["apply_url"], job)
    return list(jobs.values())


def _tracker_location(value: str) -> str:
    value = _INVISIBLE.sub("", value).strip()
    if is_uk_location(value) or _OVERSEAS.search(value):
        return value
    return f"{value}, United Kingdom" if value else ""


def parse_kvanta(html: str) -> list[dict]:
    jobs = []
    for row in BeautifulSoup(html, "lxml").select("li.kr-row"):
        link, company, location = row.select_one("a.rt[href]"), row.select_one("a.fn"), row.select_one(".r .rm")
        if not link or not company or not location:
            continue
        closing = row.select_one(".cl")
        if closing and _CLOSED.search(closing.get_text(" ", strip=True)):
            continue
        for hidden in link.select(".sr"):
            hidden.decompose()
        title = link.get_text(" ", strip=True)
        url = clean_apply_url(link["href"])
        if url and title:
            jobs.append(public_job(company.get_text(" ", strip=True), title,
                                   _tracker_location(location.get_text(" ", strip=True)), url, "kvanta_uk"))
    return jobs


def parse_warwick(html: str) -> list[dict]:
    jobs = []
    for entry in BeautifulSoup(html, "lxml").select("[data-seo-summary] li"):
        title = entry.select_one('a[href^="/programmes/"]')
        company = entry.select_one('a[href^="/companies/"]')
        if title is None or company is None:
            continue
        tail = " ".join(str(node) for node in company.next_siblings).strip(". ")
        location = re.split(r"\.\s+(?:Deadline|No deadline|Rolling)", tail, maxsplit=1, flags=re.I)[0].strip(". ")
        jobs.append(public_job(company.get_text(" ", strip=True), title.get_text(" ", strip=True),
                               _tracker_location(location), "https://warwicktracker.com" + title["href"], "warwick_tracker"))
    return jobs


async def _get_parsed(client: httpx.AsyncClient, url: str, parser) -> list[dict]:
    res = await client.get(url, timeout=15)
    res.raise_for_status()
    return parser(res.text)


async def fetch_kvanta(client: httpx.AsyncClient) -> list[dict]:
    return await _get_parsed(client, KVANTA_URL, parse_kvanta)


async def fetch_warwick(client: httpx.AsyncClient) -> list[dict]:
    return await _get_parsed(client, WARWICK_URL, parse_warwick)


async def fetch_open_to_juniors(client: httpx.AsyncClient) -> list[dict]:
    response = await client.get(OPEN_TO_JUNIORS_URL, timeout=12)
    response.raise_for_status()
    soup = BeautifulSoup(response.content, "lxml")
    candidates = []
    for role in soup.select('ul.roles[aria-label] li.role-item[data-route="job"]'):
        deadline = role.get("data-closes") or ""
        if deadline and deadline < date.today().isoformat():
            continue
        employer = role.find_parent("ul", class_="roles")["aria-label"].removeprefix("Open roles at ")
        link = role.select_one("a.role-link[href]")
        if link is None:
            continue
        for hidden in link.select(".sr-only"):
            hidden.decompose()
        title = link.get_text(" ", strip=True)
        if junior_title(title):
            candidates.append((employer, title, clean_apply_url(link["href"])))

    async def one(employer: str, title: str, url: str) -> dict | None:
        if not url:
            return None
        verified = await verify_posting(client, url, company_hint=employer)
        if verified.state != "open" or verified.scope != "uk" or not employers_match(employer, verified.company):
            return None
        role = evaluate_job_deterministically(company_name=employer, title=verified.title, location=verified.location,
                                              description=verified.description)
        if not role.matched or not titles_match(title, verified.title):
            return None
        return public_job(employer, verified.title, verified.location, verified.url, "open_to_juniors",
                          posted_at=verified.posted_at, description=verified.description,
                          external_id=verified.external_id, verified_vacancy=True,
                          source_url=OPEN_TO_JUNIORS_URL, resolved_via="employer_verification", vacancy_evidence=verified.evidence)

    candidates.sort(key=lambda item: not bool(platform_for(item[2])))
    jobs = await asyncio.gather(*(one(*candidate) for candidate in candidates[:20]), return_exceptions=True)
    return [job for job in jobs if isinstance(job, dict)]
