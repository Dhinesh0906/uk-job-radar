"""Read-only verification of an individual employer vacancy."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from backend.filter_rules import employer_location_scope
from backend.scrapers.ats import strip_html
from backend.scrapers.discover import _iter_jsonld_jobpostings
from backend.scrapers.oracle import CAREER_SITES, application_url, request_oracle
from backend.scrapers.vacancy_identity import is_aggregator_url, oracle_requisition, platform_for, posting_key, public_url

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/131.0 Safari/537.36",
                "Accept": "text/html,application/json,*/*"}
_CLOSED_TEXT = re.compile(
    r"\b(?:this (?:job|position|vacancy|posting|opportunity) (?:is |has been )?(?:no longer (?:available|open|accepting applications)|closed|filled|expired|removed)|"
    r"(?:applications|recruitment) (?:for this (?:role|position|vacancy) )?(?:are|is|have) (?:now )?closed|"
    r"no longer accepting applications for this|job (?:opportunity |posting )?not found|"
    r"job (?:you (?:are|were) looking for|you have requested) is no longer (?:available|open)|"
    r"this posting has expired)\b",
    re.I,
)
_JOB_PATH = re.compile(r"/(?:job|jobs|p|o|careers)/[^/?]+", re.I)


@dataclass(frozen=True)
class Posting:
    state: str
    url: str
    evidence: str
    company: str = ""
    title: str = ""
    location: str = ""
    countries: tuple[str, ...] = ()
    description: str = ""
    posted_at: str = ""
    external_id: str = ""

    @property
    def scope(self) -> str:
        return employer_location_scope(self.location, self.countries)


def publication_is_stale(posted_at: str, now: datetime) -> bool:
    """Keep historical advertisements out of new vacancy discovery."""
    try:
        published = datetime.fromisoformat(posted_at)
    except (ValueError, TypeError):
        return False
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    return published < now - timedelta(days=150)


async def read_public_page(client: httpx.AsyncClient, url: str) -> httpx.Response | None:
    """Follow a bounded chain of HTTP redirects to public URLs."""
    try:
        for _ in range(6):
            if not public_url(url):
                return None
            async with client.stream("GET", url, headers=HTTP_HEADERS, follow_redirects=False, timeout=10) as response:
                if response.is_redirect and response.headers.get("location"):
                    url = urljoin(str(response.url), response.headers["location"])
                    continue
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 2_500_000:
                        return None
                headers = {key: value for key, value in response.headers.items() if key not in {"content-encoding", "content-length"}}
                return httpx.Response(response.status_code, headers=headers, content=bytes(data), request=response.request)
    except (httpx.HTTPError, ValueError):
        return None
    return None


def _contact_location(items: list) -> tuple[str, tuple[str, ...]]:
    locations = []
    codes = []
    for item in items:
        if not isinstance(item, dict) or item.get("hidden"):
            continue
        if country := item.get("countryCode"):
            codes.append(country)
        if label := ", ".join(str(v) for v in (item.get("city"), item.get("region"), item.get("country")) if v):
            locations.append(label)
    return " | ".join(locations), tuple(codes)


def _schema_locations(posting: dict) -> tuple[str, tuple[str, ...]]:
    locations = posting.get("jobLocation") or []
    locations = locations if isinstance(locations, list) else [locations]
    values, codes = [], []
    for location in locations:
        if not isinstance(location, dict):
            continue
        address = location.get("address") or {}
        if isinstance(address, str):
            values.append(address)
            continue
        country = address.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        if country:
            codes.append(str(country))
        if label := ", ".join(str(p) for p in (address.get("addressLocality"), address.get("addressRegion"), country) if p):
            values.append(label)
    requirements = posting.get("applicantLocationRequirements") or []
    requirements = requirements if isinstance(requirements, list) else [requirements]
    if requirements and str(posting.get("jobLocationType", "")).upper() == "TELECOMMUTE":
        restricted = [str(x.get("name", "")) for x in requirements if isinstance(x, dict) and x.get("name")]
        if restricted:
            return "Remote: " + " | ".join(restricted), ()
    return " | ".join(values), tuple(codes)


def _past(deadline: str) -> bool:
    try:
        value = datetime.fromisoformat(deadline)
    except (TypeError, ValueError):
        return False
    return value.astimezone(timezone.utc) < datetime.now(timezone.utc) if value.tzinfo else value.date() < date.today()


def _response_status(r: httpx.Response | None, original: str) -> Posting | None:
    if r is None:
        return Posting("transient", original, "Request failed or server did not return a usable response")
    if r.status_code in (404, 410):
        return Posting("closed", str(r.url), f"HTTP {r.status_code}")
    if r.status_code != 200:
        return Posting("transient", original, f"HTTP {r.status_code}")
    return None


async def _provider_api(client: httpx.AsyncClient, url: str, company_hint: str, board_hint: str) -> Posting | None:
    parts = urlsplit(url)
    platform = platform_for(url)
    if platform == "oracle_hcm":
        return await _oracle_api(client, url, company_hint)
    bits = parts.path.strip("/").split("/")
    params = dict(parse_qsl(parts.query))
    if platform == "greenhouse":
        ghid = params.get("gh_jid") or (bits[2] if len(bits) >= 3 and bits[1] == "jobs" else "")
        slug = bits[0] if len(bits) >= 3 and bits[1] == "jobs" else board_hint
        if not slug and ghid:
            hostname = (parts.hostname or "").removeprefix("www.")
            slug = hostname.split(".")[0]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", slug or "") or not ghid.isdecimal():
            return None
        api = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{ghid}?questions=true"
    elif platform == "lever" and len(bits) >= 2 and re.fullmatch(r"[A-Za-z0-9-]+", bits[0]) and re.fullmatch(r"[0-9a-f-]{36}", bits[1], re.I):
        base = "api.eu.lever.co" if parts.hostname == "jobs.eu.lever.co" else "api.lever.co"
        slug = bits[0]
        api = f"https://{base}/v0/postings/{slug}/{bits[1]}"
    elif platform == "workable" and len(bits) >= 3 and bits[1] == "j" and re.fullmatch(r"[a-zA-Z0-9_-]+", bits[0]) and bits[2].isalnum():
        slug = bits[0]
        api = f"https://apply.workable.com/api/v2/accounts/{slug}/jobs/{bits[2]}"
    elif platform == "ashby" and len(bits) >= 2 and re.fullmatch(r"[a-zA-Z0-9_.-]+", bits[0]) and re.fullmatch(r"[0-9a-f-]{36}", bits[1], re.I):
        slug = bits[0]
        api = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    elif platform == "pinpoint" and "postings" in bits and re.fullmatch(r"[0-9a-f-]{36}", bits[-1], re.I):
        slug = (parts.hostname or "").split(".")[0]
        api = f"https://{parts.hostname}/postings.json"
    elif platform == "workday" and "job" in bits:
        slug = (parts.hostname or "").split(".")[0]
        if re.fullmatch(r"[a-z]{2}-[A-Z]{2}", bits[0]):
            bits = bits[1:]
        if len(bits) < 3 or bits[1] != "job" or not re.fullmatch(r"[a-zA-Z0-9_-]+", bits[0]):
            return None
        api = f"https://{parts.hostname}/wday/cxs/{slug}/{'/'.join(bits)}"
    elif platform == "smartrecruiters" and len(bits) >= 2 and re.fullmatch(r"[a-zA-Z0-9_.-]+", bits[0]) and (job_id := re.match(r"\d+", bits[1])):
        slug = bits[0]
        api = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{job_id[0]}"
    elif platform == "bamboohr" and len(bits) == 2 and bits[0] == "careers" and bits[1].isdigit():
        slug = (parts.hostname or "").split(".")[0]
        api = f"https://{parts.hostname}/careers/list"
    elif platform == "rippling" and len(bits) >= 3 and bits[1] == "jobs" and re.fullmatch(r"[a-zA-Z0-9_-]+", bits[0]):
        slug = bits[0]
        api = f"https://ats.rippling.com/api/v2/board/{slug}/jobs"
    else:
        return None

    response = await read_public_page(client, api)
    status = _response_status(response, url)
    if status:
        # Guessed Greenhouse board names cannot prove a custom-domain requisition closed.
        if platform == "greenhouse" and params.get("gh_jid") and not board_hint and status.state == "closed":
            return None
        return Posting(status.state, url, status.evidence + f" from {platform} posting API")
    try:
        data = response.json()
        if not isinstance(data, dict):
            return None
        evidence = f"{platform} public posting API"
        if platform == "greenhouse":
            if _past(data.get("application_deadline") or ""):
                return Posting("closed", url, f"Employer application deadline {data['application_deadline']}")
            job_url = public_url(str(data.get("absolute_url") or ""))
            canonical = f"https://job-boards.greenhouse.io/{slug}/jobs/{ghid}"
            if platform_for(job_url) == "greenhouse" and posting_key(job_url) == posting_key(canonical) and "greenhouse.io" in (urlsplit(job_url).hostname or ""):
                canonical = job_url
            questions = " ".join(q.get("label") or "" for q in data.get("questions", []))
            return Posting("open", canonical, evidence, data.get("company_name") or slug,
                           data["title"], (data.get("location") or {}).get("name") or "",
                           description=strip_html(data.get("content") or "") + ("\n" + questions if questions else ""),
                           posted_at=data.get("first_published") or "", external_id=f"gh_{ghid}")
        if platform == "lever":
            categories = data.get("categories") or {}
            locations = " | ".join(categories.get("allLocations") or []) or categories.get("location") or ""
            # The country returned by Lever refers to the primary location only.
            countries = (data["country"],) if data.get("country") and len(categories.get("allLocations") or []) <= 1 else ()
            created_at = data.get("createdAt")
            return Posting("open", data.get("hostedUrl") or url, evidence, slug, data["text"], locations, countries,
                           strip_html(" ".join(filter(None, (data.get("descriptionPlain") or data.get("description"),
                                                             data.get("additionalPlain"))))),
                           datetime.fromtimestamp(created_at / 1000, timezone.utc).isoformat() if created_at else "", f"lv_{data['id']}")
        if platform == "workable":
            locations, countries = _contact_location(data.get("locations") or [data.get("location")])
            if str(data.get("state") or data.get("status") or "").lower() in {"closed", "archived", "expired", "unpublished"}:
                return Posting("closed", url, "Workable posting is no longer published")
            company = data.get("company") or data.get("companyName") or slug
            if isinstance(company, dict):
                company = company.get("name") or slug
            return Posting("open", f"https://apply.workable.com/{slug}/j/{bits[2]}/", evidence, company, data["title"],
                           locations, countries, strip_html(data.get("description") or data.get("fullDescription") or ""),
                           data.get("published") or data.get("publishedAt") or "", f"wk_{bits[2]}")
        if platform == "pinpoint":
            items = data.get("data")
            if not isinstance(items, list):
                return None
            match = next((row for row in items if str(row.get("id", "")).lower() == bits[-1].lower()
                          or posting_key(row.get("url") or "") == posting_key(url)), None)
            if not match:
                return None
            location = match.get("location") or {}
            description = " ".join(strip_html(match.get(key) or "") for key in ("description", "key_responsibilities", "skills_knowledge_expertise"))
            return Posting("open", match.get("url") or url, evidence, slug, match["title"],
                           location.get("name") or location.get("city") or "", description=description.strip(),
                           external_id=f"pinpoint_{bits[-1]}")
        if platform == "workday":
            info = data["jobPostingInfo"]
            if info.get("canApply") is False or info.get("posted") is False:
                return Posting("closed", url, "Employer Workday posting is no longer accepting applications")
            primary = info.get("location") or ""
            country = info.get("country") or {}
            country = str(country.get("descriptor") or "") if isinstance(country, dict) else str(country)
            if country and country.casefold() not in primary.casefold():
                primary = ", ".join(filter(None, (primary, country)))
            locs = [primary, *(info.get("additionalLocations") or [])]
            brand = data.get("hiringOrganization") or (data.get("jobPostingInfo") or {}).get("companyName") or slug
            if isinstance(brand, dict):
                brand = brand.get("name") or slug
            brand = re.sub(r"^\d{4,}\s+", "", str(brand))
            official_url = public_url(str(info.get("externalUrl") or ""))
            if platform_for(official_url) != "workday" or posting_key(official_url) != posting_key(url):
                official_url = url
            published = info.get("datePosted") or (info.get("startDate") if info.get("postedOn") else "") or ""
            return Posting("open", official_url, evidence, brand, info["title"], " | ".join(filter(None, locs)),
                           description=strip_html(info.get("jobDescription") or ""),
                           posted_at=published, external_id=info.get("jobReqId") or "")
        if platform == "smartrecruiters":
            if data.get("active") is False:
                return Posting("closed", url, "SmartRecruiters marked the employer vacancy inactive")
            location = data.get("location") or {}
            city, country = location.get("city") or "", location.get("country") or ""
            postal = location.get("postalCode") or ""
            if city.casefold() == "belfast" and re.fullmatch(r"BT\d{1,2}\s*\d[A-Z]{2}", postal, re.I):
                country = "GB"
            name = (data.get("company") or {}).get("name") or slug
            sections = ((data.get("jobAd") or {}).get("sections") or {})
            description = " ".join(strip_html(str(section.get("text") or "")) for section in sections.values() if isinstance(section, dict))
            return Posting("open", data.get("postingUrl") or url, evidence, name, data["name"],
                           ", ".join(filter(None, (city, postal, country))), (country,) if country else (),
                           description, data.get("releasedDate") or "", f"sr_{job_id[0]}")
        if platform == "bamboohr":
            items = data.get("result")
            if not isinstance(items, list):
                return None
            job = next((j for j in items if str(j.get("id")) == bits[1]), None)
            if job is None:
                return Posting("closed", url, "Vacancy absent from the employer's complete BambooHR openings list")
            loc = job.get("location") or {}
            location = ", ".join(filter(None, (loc.get("city"), loc.get("state"), loc.get("country"))))
            return Posting("open", url, evidence, slug, job["jobOpeningName"], location,
                           external_id=f"bamboohr_{bits[1]}")
        if platform == "rippling":
            items = data.get("items")
            if not isinstance(items, list):
                return None
            page_count = int(data.get("totalPages") or 0)
            for page_number in range(1, min(page_count, 10)):
                next_page = await read_public_page(client, f"{api}?page={page_number}")
                if next_page is None or next_page.status_code != 200 or not isinstance(next_page.json().get("items"), list):
                    return Posting("transient", url, "Employer's Rippling list was incomplete")
                items += next_page.json()["items"]
            item = next((j for j in items if str(j.get("id")) == bits[2]), None)
            if item is None:
                return Posting("closed", url, "Vacancy absent from the employer's complete Rippling board") if 0 < page_count <= 10 else None
            location = " | ".join(", ".join(filter(None, (loc.get("city"), loc.get("country"))))
                                  for loc in item.get("locations") or [])
            return Posting("open", item.get("url") or url, evidence, slug, item["name"], location,
                           external_id=f"rippling_{bits[2]}")
        items = data.get("jobs")
        if not isinstance(items, list):
            return None
        item = next((x for x in items if str(x.get("id", "")).lower() == bits[1].lower() or
                     posting_key(x.get("jobUrl") or "") == posting_key(url)), None)
        if item is None:
            return None
        addresses = [item.get("address")] + [x.get("address") for x in item.get("secondaryLocations") or []]
        postal = [(addr.get("postalAddress") or {}) for addr in addresses if isinstance(addr, dict)]
        countries = tuple(str(p["addressCountry"]) for p in postal if p.get("addressCountry"))
        locs = [item.get("location") or ""] + [x.get("location") or "" for x in item.get("secondaryLocations") or []]
        return Posting("open", item.get("jobUrl") or url, evidence, slug, item["title"], " | ".join(filter(None, locs)),
                       countries, strip_html(item.get("descriptionPlain") or item.get("descriptionHtml") or ""),
                       item.get("publishedAt") or "", f"ab_{bits[1]}")
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return Posting("transient", url, f"Unexpected {platform} posting response")


async def _oracle_api(client: httpx.AsyncClient, url: str, company_hint: str) -> Posting | None:
    identity = oracle_requisition(url)
    if not identity:
        return None
    host, site, ident = identity
    try:
        response = await request_oracle(
            client, host, "recruitingCEJobRequisitionDetails", f'ById;Id="{ident}",siteNumber={site}',
            "secondaryLocations",
        )
        if status := _response_status(response, url):
            return status
        items = response.json().get("items")
        if not isinstance(items, list):
            return Posting("transient", url, "Unexpected Oracle recruiting response")
        if not items:
            return Posting("closed", url, "Oracle career site no longer lists this requisition")
        data = next((item for item in items if str(item.get("Id")) == ident), None)
        if not data or not data.get("Title"):
            return Posting("transient", url, "Oracle recruiting response did not identify this requisition")
        end = data.get("ExternalPostedEndDate") or ""
        if _past(end):
            return Posting("closed", url, f"Employer application deadline {end}")
        other_locations = (data.get("secondaryLocations") or {}).get("items") or []
        locations = [data.get("PrimaryLocation"), *(entry.get("Name") for entry in other_locations)]
        countries = [data.get("PrimaryLocationCountry"), *(entry.get("CountryCode") for entry in other_locations)]
        description = "\n".join(
            strip_html(data.get(field) or "") for field in
            ("ExternalDescriptionStr", "ExternalQualificationsStr", "ExternalResponsibilitiesStr")
        ).strip()
        brand = data.get("LegalEmployer") or CAREER_SITES.get((host, site), "")
        if not brand and company_hint:
            employer_text = description + "\n" + strip_html(data.get("CorporateDescriptionStr") or "")
            if re.search(r"\b" + re.escape(company_hint) + r"\b", employer_text, re.I):
                brand = company_hint
        return Posting("open", application_url(host, site, ident), "Oracle public employer requisition",
                       brand, data["Title"], " | ".join(filter(None, locations)), tuple(filter(None, countries)),
                       description, data.get("ExternalPostedStartDate") or "", f"oracle_{host}_{ident}")
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        return Posting("transient", url, "Oracle recruiting detail was unavailable")


def _html_posting(soup: BeautifulSoup, url: str, company_hint: str) -> Posting | None:
    entries = _iter_jsonld_jobpostings(soup)
    if len(entries) > 1:
        entries = [entry for entry in entries if isinstance(entry.get("url"), str) and posting_key(urljoin(url, entry["url"])) == posting_key(url)]
    if len(entries) != 1:
        if platform_for(url) == "successfactors":
            heading = soup.title.get_text(" ", strip=True) if soup.title else ""
            req = dict(parse_qsl(urlsplit(url).query)).get("career_job_req_id", "")
            match = re.fullmatch(r"Career Opportunities:\s*(.+?)\s*\((\d+)\)", heading)
            if match and match[2] == req:
                body = soup.get_text(" ", strip=True)
                about = re.search(r"\bAbout ([\w &'’-]+):", body)
                location = re.search(r"\b(?:office|role|position) (?:is based )?in ([A-Z][a-z]+(?: [A-Z][a-z]+){0,2})\b", body)
                if about:
                    return Posting("open", url, "Employer requisition and vacancy text", about[1], match[1],
                                   location[1] if location else "", description=body[:9000], external_id=f"sf_{req}")
        host = (urlsplit(url).hostname or "").removeprefix("www.")
        if host == "softwire.com" and "/careers/open-roles/" in urlsplit(url).path:
            heading = soup.h1.get_text(" ", strip=True) if soup.h1 else ""
            dates = soup.select('time[datetime]')
            if any(_past(tag["datetime"]) for tag in dates if "deadline" in tag.parent.get_text(" ", strip=True).lower()):
                return Posting("closed", url, "Employer application deadline has passed")
            location = next((tag.parent.get_text(" ", strip=True).split(".", 1)[0].split(":", 1)[-1].strip()
                             for tag in soup.find_all(["b", "strong"]) if tag.get_text(strip=True).lower() in {"locations:", "location:"}), "")
            apply = soup.select_one('a[href^="https://online.softwire.com/apply/form?vacancyCode="]')
            if heading and location and apply:
                return Posting("open", url, "Softwire vacancy, employer location and live application link",
                               "Softwire", heading, location, description=soup.get_text(" ", strip=True)[:9500])
        return None
    data = entries[0]
    if _past(data.get("validThrough") or ""):
        return Posting("closed", url, f"Employer application deadline {data['validThrough']}")
    company = data.get("hiringOrganization") or {}
    company = company.get("name") if isinstance(company, dict) else company
    if not isinstance(data.get("title"), str) or not isinstance(company, str):
        return None
    location, countries = _schema_locations(data)
    return Posting("open", url, "Employer JobPosting schema", company, data["title"], location, countries,
                   strip_html(str(data.get("description") or "")), str(data.get("datePosted") or ""))


@dataclass(frozen=True)
class PageVerdict:
    url: str
    soup: BeautifulSoup | None
    status: Posting | None


async def employer_page(client: httpx.AsyncClient, url: str) -> PageVerdict:
    response = await read_public_page(client, url)
    status = _response_status(response, url)
    if status:
        return PageVerdict(url, None, status)
    final = str(response.url)
    soup = BeautifulSoup(response.content, "lxml")
    q = dict(parse_qsl(urlsplit(final).query))
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    headline = " ".join(h.get_text(" ", strip=True) for h in soup.select("h1,h2")[:8])
    text = soup.get_text(" ", strip=True)[:10_000]
    if (q.get("error") == "true" or q.get("not_found") == "true") and (posting_key(final) != posting_key(url)):
        return PageVerdict(final, soup, Posting("closed", final, "Vacancy redirected to the employer board with a missing-posting flag"))
    if _CLOSED_TEXT.search(f"{title} {headline} {text}"):
        return PageVerdict(final, soup, Posting("closed", final, "Employer page states the posting is closed"))
    if (platform_for(url) and _JOB_PATH.search(urlsplit(url).path) and posting_key(final) != posting_key(url)
            and not _JOB_PATH.search(urlsplit(final).path) and not _iter_jsonld_jobpostings(soup)):
        return PageVerdict(final, soup, Posting("closed", final, "Vacancy redirects to a generic employer page"))
    return PageVerdict(final, soup, None)


async def verify_posting(client: httpx.AsyncClient, url: str, *, company_hint: str = "", board_hint: str = "") -> Posting:
    if not public_url(url) or is_aggregator_url(url):
        return Posting("unverified", url, "Employer vacancy URL unavailable")
    # A confirmed removal on the candidate-facing URL takes precedence over an ATS API that lags.
    page, api = await asyncio.gather(employer_page(client, url), _provider_api(client, url, company_hint, board_hint))
    if page.status and page.status.state == "closed":
        return page.status
    if api and api.state in {"open", "closed"}:
        return api
    if page.soup is not None:
        if schema := _html_posting(page.soup, page.url, company_hint):
            return schema
        if page.url != url and platform_for(page.url) and not page.status:
            if final_api := await _provider_api(client, page.url, company_hint, board_hint):
                return final_api
    return page.status or api or Posting("unverified", page.url, "Employer page did not expose verified vacancy details")
