"""Employer and requisition identities used by job imports and link verification."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from backend.db import normalize_company_name, normalize_role_title

PLATFORMS = {
    "greenhouse": ("greenhouse.io",), "ashby": ("ashbyhq.com",), "lever": ("lever.co",),
    "workable": ("workable.com",), "teamtailor": ("teamtailor.com",), "recruitee": ("recruitee.com",),
    "pinpoint": ("pinpointhq.com",), "bamboohr": ("bamboohr.com",), "breezy": ("breezy.hr",),
    "smartrecruiters": ("smartrecruiters.com",), "workday": ("myworkdayjobs.com",),
    "rippling": ("ats.rippling.com",), "personio": ("jobs.personio.de", "jobs.personio.com"),
    "successfactors": ("successfactors.eu", "successfactors.com"),
    "oracle_hcm": ("oraclecloud.com", "jobs.comparethemarketcareers.com"),
}
PREFERRED_PLATFORMS = frozenset(PLATFORMS) - {"workday", "successfactors", "rippling", "personio", "oracle_hcm"}
_ORACLE_HOST_ALIASES = {"jobs.comparethemarketcareers.com": "ebet.fa.em3.oraclecloud.com"}
_ORACLE_SITE_PATH = re.compile(
    r"/(?:hcmUI/CandidateExperience/)?[a-z]{2}(?:-[a-z]{2})?/sites/([a-z0-9_-]+)(?:/|$)", re.I,
)
_ORACLE_VACANCY_PATH = re.compile(r"/(?:job|jobs/preview|requisitions/preview)/(\d+)/?$", re.I)
AGGREGATOR_SOURCES = ("gradcracker", "brightnetwork", "adzuna_uk", "jooble", "reed_uk", "arbeitnow",
                      "adzuna_de", "adzuna_nl", "adzuna_fr", "adzuna_es", "adzuna_it", "adzuna_pl", "adzuna_be",
                      "adzuna_at", "adzuna_ch", "adzuna_sg", "adzuna_ca", "adzuna_au", "adzuna_nz",
                      "tokyodev", "japandev", "relocate_me", "landing_jobs", "mycareersfuture", "jobbank_ca",
                      "berlinstartupjobs", "yc_jobs", "wanted_kr")
AGGREGATOR_DOMAINS = (
    "gradcracker.com", "brightnetwork.co.uk", "adzuna.co.uk", "adzuna.de", "adzuna.nl", "adzuna.fr", "adzuna.es",
    "adzuna.it", "adzuna.pl", "adzuna.be", "adzuna.at", "adzuna.ch", "adzuna.sg", "adzuna.ca", "adzuna.com.au",
    "adzuna.co.nz", "tokyodev.com", "japan-dev.com", "relocate.me", "landing.jobs", "mycareersfuture.gov.sg",
    "jobbank.gc.ca", "berlinstartupjobs.com", "ycombinator.com", "wanted.co.kr", "adzuna.com", "jooble.org", "reed.co.uk",
    "doubleclick.net", "safelinks.protection.outlook.com", "linkedin.com", "indeed.com",
    "glassdoor.co.uk", "glassdoor.com", "hirly.me", "grind.fyi", "foundrole.com", "warwicktracker.com",
    "simplyhired.co.uk", "simplyhired.com", "arbeitnow.co.uk", "arbeitnow.com",
    "debut.careers", "zeroxp.tech", "trylitos.com", "aiexpatjobs.com",
    "targetjobs.co.uk", "the-inroad.com", "jorb.ai", "diversejobsmatter.co.uk",
    "gregradjobs.co.uk", "gradovio.com", "jobs.generalcatalyst.com",
)
_TRACKING = {"ref", "source", "embed", "gh_src", "lever-source"}
_YEARS = re.compile(r"\b20\d\d\b")
_JUNIOR = re.compile(r"\b(?:new grad|graduate|entry[- ]level|early careers?|junior|trainee|associate|(?:engineer|developer|analyst) i)\b")
_SENIOR = re.compile(r"\b(?:senior|staff|lead|principal|head of|manager|director|engineer ii+|developer ii+)\b")
_NOISE = re.compile(
    r"\b(?:20\d\d|intake|start|programme|program|scheme|technology|graduate|junior|"
    r"new|entry|level|early|career|associate|uk|united kingdom|london|manchester|"
    r"birmingham|bristol|cambridge|edinburgh|glasgow|leeds|the|and|of|in|for)\b"
)


def host_matches(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def public_url(value: str) -> str:
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if url.scheme not in ("https", "http") or not host or url.username is not None or url.port not in (None, 80, 443):
            return ""
        ip = None
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            pass
        if (ip is not None and not ip.is_global) or "." not in host or host.endswith((".localhost", ".local", ".internal")):
            return ""
    except ValueError:
        return ""
    return url._replace(fragment="").geturl()


def platform_for(url: str) -> str:
    if not public_url(url):
        return ""
    parts = urlsplit(url)
    host = parts.hostname or ""
    for platform, domains in PLATFORMS.items():
        if host_matches(host, domains):
            return platform
    if dict(parse_qsl(parts.query)).get("gh_jid", "").isdecimal():
        return "greenhouse"
    return ""


def is_aggregator_url(url: str) -> bool:
    return bool(public_url(url) and host_matches(urlsplit(url).hostname or "", AGGREGATOR_DOMAINS))


def oracle_career_site(url: str) -> tuple[str, str] | None:
    if not public_url(url):
        return None
    parts = urlsplit(url)
    host = _ORACLE_HOST_ALIASES.get(parts.hostname or "", parts.hostname or "")
    if not host_matches(host, ("oraclecloud.com",)) or not (match := _ORACLE_SITE_PATH.match(parts.path)):
        return None
    return host, match[1]


def oracle_requisition(url: str) -> tuple[str, str, str] | None:
    site = oracle_career_site(url)
    match = _ORACLE_VACANCY_PATH.search(urlsplit(url).path) if site else None
    return (*site, match[1]) if site and match else None


def posting_key(url: str) -> str:
    if not public_url(url):
        return ""
    parts = urlsplit(url)
    host = parts.hostname or ""
    path = parts.path.rstrip("/")
    query = sorted((key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                   if not key.startswith("utm_") and key not in _TRACKING)
    params = dict(query)
    platform = platform_for(url)
    if platform == "greenhouse":
        match = re.search(r"/jobs/(\d+)(?:/|$)", path)
        job_id = params.get("gh_jid", "") or (match[1] if match else "")
        if job_id.isdecimal():
            return f"greenhouse:{job_id}"
    if platform == "workable" and (match := re.search(r"/j/([a-z0-9]+)(?:/|$)", path, re.I)):
        return f"workable:{match[1].lower()}"
    if platform == "smartrecruiters" and (match := re.search(r"/(\d{10,})(?:[-/]|$)", path)):
        return f"smartrecruiters:{match[1]}"
    if platform in {"ashby", "lever"} and (match := re.search(r"/([0-9a-f-]{36})(?:/|$)", path, re.I)):
        return f"{platform}:{match[1].lower()}"
    if platform == "pinpoint" and (match := re.search(r"/postings/([0-9a-f-]{36})(?:/|$)", path, re.I)):
        return f"pinpoint:{match[1].lower()}"
    if platform == "rippling" and (match := re.search(r"/jobs/([0-9a-f-]{36})(?:/|$)", path, re.I)):
        return f"rippling:{match[1].lower()}"
    if platform == "workday" and (match := re.search(r"/job/.*_([a-zA-Z0-9-]+)$", path)):
        return f"workday:{host}:{match[1].lower()}"
    if platform == "successfactors" and params.get("career_job_req_id"):
        return f"successfactors:{params.get('company', host)}:{params['career_job_req_id']}"
    if platform == "oracle_hcm" and (oracle := oracle_requisition(url)):
        return f"oracle_hcm:{oracle[0]}:{oracle[2]}"
    if platform == "recruitee":
        path = path.removesuffix("/c/new").removesuffix("/apply")
    if platform in {"teamtailor", "pinpoint", "bamboohr", "breezy", "recruitee"}:
        query = []
    return urlunsplit(("", host.removeprefix("www."), path, urlencode(query), ""))


def employer_keys(name: str) -> set[str]:
    name = re.sub(r"\s+[–—-]\s+(?:careers|graduate.*|open positions).*$", "", name, flags=re.I)
    name = re.sub(r"\s+(?:graduate schemes|early careers|career opportunities|careers)$", "", name, flags=re.I)
    plain = normalize_company_name(name)
    compact = plain.replace(" ", "")
    keys = {compact} if compact else set()
    if match := re.search(r"\(([A-Za-z0-9]{2,8})\)", name):
        keys.add(match[1].lower())
    aliases = {
        "londonstockexchange": "lseg", "mclarenracing": "mclaren", "soliriusreply": "soliriusconsulting",
        "ensono": "ensono", "baskhealth": "baskhealth", "jpmorganchaseandco": "jpmorganchase",
        "teamwillconsulting": "teamwill", "genesisglobal": "genesis", "genesisglobaltechnology": "genesis",
    }
    return keys | {aliases[key] for key in keys if key in aliases}


def employers_match(expected: str, actual: str) -> bool:
    return bool(employer_keys(expected) & employer_keys(actual))


def posting_employer_matches(expected: str, actual: str, url: str) -> bool:
    if employers_match(expected, actual):
        return True
    if platform_for(url) != "workday":
        return False
    tenant = (urlsplit(url).hostname or "").split(".")[0]
    trading_name = re.sub(r"\s+business solutions(?:\s+ltd|\s+limited)?$", "", actual, flags=re.I)
    return bool(actual and (employers_match(expected, tenant) or employers_match(expected, trading_name)))


_PLACE_WORDS = frozenset(
    "uk united kingdom england scotland wales northern ireland london manchester birmingham leeds glasgow edinburgh "
    "bristol cambridge oxford reading belfast cardiff sheffield newcastle nottingham liverpool leicester coventry "
    "southampton brighton bath york aberdeen dundee guildford milton keynes swindon warrington chester derby exeter "
    "hybrid remote onsite office based or and gb start intake september january 2026 2027 2028 multiple locations "
    "various nationwide".split())


def titles_match(a: str, b: str) -> bool:
    left, right = (normalize_role_title(text.replace("(", " ").replace(")", " ")) for text in (a, b))
    if not left or not right:
        return False
    years, other_years = set(_YEARS.findall(a)), set(_YEARS.findall(b))
    if years and other_years and years.isdisjoint(other_years):
        return False
    if (_SENIOR.search(left) and _JUNIOR.search(right)) or (_SENIOR.search(right) and _JUNIOR.search(left)):
        return False
    if left == right:
        return True
    tokens = [set(_NOISE.sub(" ", text).split()) for text in (left, right)]
    common = tokens[0] & tokens[1]
    if len(common) >= 2 and len(common) / max(len(tokens[0]), len(tokens[1])) >= 0.8:
        return True
    # "Graduate Technology Consultant" vs "Graduate Technology Consultant (Edinburgh/Glasgow)": the shorter
    # title is fully contained and every extra word is a place / work-pattern word, not a different role.
    small, big = sorted((left.split(), right.split()), key=len)
    small_set, big_set = set(small), set(big)
    if len(small_set) >= 2 and small_set <= big_set:
        extra = big_set - small_set
        return all(word in _PLACE_WORDS or word.isdigit() for word in extra)
    return False


def junior_title(title: str) -> bool:
    return bool(_JUNIOR.search(normalize_role_title(title))) and not _SENIOR.search(normalize_role_title(title))
