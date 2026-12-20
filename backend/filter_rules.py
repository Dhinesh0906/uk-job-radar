"""Deterministic role matching, UK filtering, sponsorship flags, and warning extraction."""

from __future__ import annotations

import hashlib
import re

from backend.geo import in_target_region, only_excluded_countries
from dataclasses import dataclass

from backend.config import (
    EXCLUDE_SENIORITY_TERMS,
    EXPLICIT_SPONSORSHIP_PATTERNS,
    HARD_NO_SPONSORSHIP_PATTERNS,
    IN_PERSON_ASSESSMENT_PATTERNS,
    RECRUITER_AGENCY_NAMES,
    RECRUITER_NAME_TOKENS,
    TARGET_ROLE_CLUSTERS,
    TRAINING_SCHEME_NAME_TOKENS,
    TRAINING_SCHEME_TEXT_PATTERNS,
    UK_LOCATION_TOKENS,
)
from backend.db import normalize_company_name, normalize_role_title

_NON_UK_MARKERS = (
    "united states",
    "usa",
    "u.s.",
    "canada",
    "toronto",
    "vancouver",
    "montreal",
    "ottawa",
    "germany",
    "berlin",
    "munich",
    "frankfurt",
    "france",
    "paris",
    "netherlands",
    "amsterdam",
    "spain",
    "madrid",
    "barcelona",
    "ireland",
    "dublin",
    "poland",
    "warsaw",
    "krakow",
    "india",
    "bengaluru",
    "bangalore",
    "hyderabad",
    "chennai",
    "pune",
    "mumbai",
    "singapore",
    "australia",
    "sydney",
    "melbourne",
    "japan",
    "tokyo",
    "switzerland",
    "zurich",
    "sweden",
    "stockholm",
    "romania",
    "bulgaria",
    "sofia",
    "hungary",
    "budapest",
    "portugal",
    "lisbon",
    "brazil",
    "mexico",
    "massachusetts",
    "new jersey",
    "texas",
    "washington dc",
    "denver",
    "atlanta",
    "miami",
    "los angeles",
    "palo alto",
    "mountain view",
    "remote us",
    "us remote",
    "americas",
    "emea remote",
    "apac",
    "south africa",
    "cape town",
    "dubai",
    "uae",
    "israel",
    "tel aviv",
    "philippines",
    "manila",
    "vietnam",
    "egypt",
    "cairo",
    "pakistan",
    "lahore",
    "karachi",
    "sri lanka",
    "colombo",
    "noida",
    "gurugram",
    "gurgaon",
    "ukraine",
    "kyiv",
    "lithuania",
    "vilnius",
    "estonia",
    "tallinn",
    "czech",
    "prague",
    "serbia",
    "belgrade",
    "greece",
    "athens",
    "italy",
    "milan",
    "denmark",
    "copenhagen",
    "norway",
    "oslo",
    "finland",
    "helsinki",
    "belgium",
    "brussels",
    "austria",
    "vienna",
    "luxembourg",
    "hong kong",
    "china",
    "shanghai",
    "beijing",
    "korea",
    "seoul",
    "taiwan",
    "malaysia",
    "kuala lumpur",
    "indonesia",
    "jakarta",
    "new zealand",
    "auckland",
    "argentina",
    "buenos aires",
    "chile",
    "colombia",
    "bogota",
)

_EXACT_TITLES_BY_CLUSTER: dict[str, set[str]] = {
    cluster: {t.lower().replace("–", "-") for t in titles}
    for cluster, titles in TARGET_ROLE_CLUSTERS.items()
}

_GRAD_PROGRAMME_PAT = re.compile(
    r"\b(?:technology|software|it|digital|data|ai|analytics|computing|"
    r"r&d.*(?:data|ai|software|tech|digital))\b.*\b"
    r"(?:graduate programme|graduate program|graduate scheme|grad scheme|analyst programme|analyst program|"
    r"graduate consultant|graduate associate)\b|\bearly careers? program(?:me)?\b",
    re.IGNORECASE,
)

_ROLE_NOUN_PAT = re.compile(
    r"\b(?:engineer|developer|scientist|researcher|analyst|consultant|associate|programmer|specialist|technologist|"
    r"sre|officer)\b",
    re.IGNORECASE,
)

_AI_ML_PAT = re.compile(
    r"\b(?:applied ai|generative ai|genai|llm|ai agent|ai software|ai automation|ai evaluation|"
    r"ai research|computer vision|nlp|mlops|machine learning|ai/ml|ml/ai|ai engineer|"
    r"ml engineer|data and ai)\b",
    re.IGNORECASE,
)

_DATA_DS_PAT = re.compile(
    r"\b(data engineer|data platform|data infrastructure|data software|data scientist|"
    r"analytics engineer|etl developer|data analyst)\b",
    re.IGNORECASE,
)

_SWE_BACKEND_PAT = re.compile(
    r"\b(software (?:\w+ )?engineer|software (?:\w+ )?developer|backend engineer|backend developer|"
    r"python developer|python engineer|api developer|application developer|"
    r"full[- ]?stack|platform engineer|cloud engineer|systems engineer|forward deployed engineer|"
    r"(?:net|java|c#|c\+\+|golang|rust|typescript|javascript|node|react|frontend|front[- ]end|web|"
    r"quant|quantitative|mobile|ios|android|php|ruby|scala|kotlin) developer|"
    r"test automation engineer|qa engineer|software test engineer|sdet|"
    r"sre|site reliability engineer|devops engineer|security engineer|security analyst|cyber security analyst|"
    r"information security officer|it engineer|it engineering|developer experience engineer|infrastructure engineer|"
    r"product test engineer|test engineer|quant(?:itative)? researcher|quant(?:itative)? analyst)\b",
    re.IGNORECASE,
)

# Grad-scheme titles often have no role noun ("2027 Software Engineering Graduate",
# "Technology Graduate", "Cloud Operations & Infrastructure Graduate").
_GRAD_TITLE_PAT = re.compile(r"\b(?:graduate|grad scheme|new grad)\b", re.IGNORECASE)
_TECH_TOPIC_PAT = re.compile(
    r"\b(?:software|developer|data|ai|artificial intelligence|machine learning|ml|technology|technical|"
    r"digital|cloud|infrastructure|computing|computer science|it|devops|development operations)\b",
    re.IGNORECASE,
)
# Non-tech professions that mention data/digital/technical in passing.
_NON_TECH_ROLE_PAT = re.compile(
    r"\b(?:planner|planning|accountan\w*|actuar\w*|tax|audit\w*|surveyor|recruit\w*|sales|marketing|"
    r"finance|financial|legal|lawyer|solicitor|safety|civil|mechanical|electrical|electronics?|structural|"
    r"site|quantity|procurement|supply chain|logistics|stylist|nurse|pharmac\w*|chemist\w*|biolog\w*|"
    r"clinical|transport|hr|human resources|business developer|business development|curriculum|property|"
    r"insurance|actuarial|operations graduate|project controls|telecommunications|rail|nuclear|"
    r"aerospace|manufacturing|biomedical|rf|dsp|protection|non[- ]technical|supplier|reporting|risk|"
    r"assurance|business analyst|process engineering|industrial)\b",
    re.IGNORECASE,
)
_COMMERCIAL_ROLE_PAT = re.compile(
    r"\b(?:marketing|sales|recruitment|recruiter|human resources|business development|"
    r"customer success|account manager|public relations|advertising|brand management)\b", re.I
)
_COMMERCIAL_JOB_TITLE_PAT = re.compile(
    r"\b(?:marketing|sales|recruitment|advertising|business development|customer success)\s+"
    r"(?:manager|coordinator|assistant|executive|specialist|representative|associate|officer|consultant)\b", re.I
)
_GENERIC_ENGINEERING_GRAD_PAT = re.compile(r"\bengineering\s+graduate\s+(?:programme|program|scheme)\b", re.I)
_SOFTWARE_WORK_PAT = re.compile(
    r"\b(?:software engineers?|software developers?|software engineering|software development|"
    r"develop(?:ing|ment of)? software|deliver(?:ing|y of)? software|write code|data engineering)\b", re.I
)

_JUNIOR_SIGNAL_PAT = re.compile(
    r"\b(graduate|new grad|grad\b|junior|jr\.?|associate|entry[- ]?level|level 1|\bi\b|2027|early career|trainee)\b",
    re.IGNORECASE,
)

_LEVEL_WORD_PAT = re.compile(r"\b(?:senior|sr\.?|lead|staff|principal|head|manager|director|architect|expert|chief|"
                             r"ii|iii|iv|founding|vp)\b", re.IGNORECASE)
_MID_YOE_PAT = re.compile(r"\b(?:[3-9]|1[0-9])\s*(?:-|–|to)\s*\d+\s*(?:years?|yrs?)\b", re.IGNORECASE)

_HIGH_YOE_PAT = re.compile(r"\b([3-9]|1[0-9])\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:experience|commercial|industry|relevant)\b", re.IGNORECASE)
_EARLY_CAREER_EVIDENCE = re.compile(
    r"\b(?:recent graduates? (?:are )?(?:welcome|encouraged to apply)|"
    r"(?:open to|suitable for|designed for) (?:new or )?recent graduates?|"
    r"(?:[01]\s*(?:to|[-–—])\s*2|up to (?:2|two))\s+(?:years?|yrs?)\s+"
    r"(?:of\s+)?(?:(?:relevant|professional|commercial|industry)\s+){0,2}experience)\b", re.I,
)
_UK_GRAD_2027_PAT = re.compile(r"\b(2027|may 2027|summer 2027|autumn 2027|september 2027|final year)\b", re.IGNORECASE)
_STALE_COHORT_PAT = re.compile(r"\b(2025|2026)\s+(?:graduate|intake|cohort|start)\b", re.IGNORECASE)


_HYPER_SELECTIVE_COMPANIES = frozenset({
    "anthropic",
    "openai",
    "deepmind",
    "google",
    "meta",
    "apple",
    "microsoft",
    "amazon",
    "nvidia",
    "jane street",
    "citadel",
    "two sigma",
    "g research",
    "five rings",
    "hudson river trading",
    "drw",
    "jump trading",
    "optiver",
    "imc trading",
    "imc",
    "isomorphic labs",
    "palantir",
    "databricks",
    "stripe",
    "snowflake",
    "squarepoint capital",
    "marshall wace",
    "goldman sachs",
    "jpmorgan",
    "morgan stanley",
})


def classify_company_tier(company_name: str) -> str:
    norm = normalize_company_name(company_name)
    if norm in _HYPER_SELECTIVE_COMPANIES:
        return "big_tech"
    return "mid_market"


@dataclass
class FilterResult:
    matched: bool
    reject_reason: str
    role_cluster: str
    sponsorship_signal: str
    assessment_warning: bool
    assessment_warning_text: str
    grad_2027_fit: str
    heuristic_score: int
    recommended_resume: str
    company_tier: str = "mid_market"
    work_authorisation_signal: str = "unknown"
    work_authorisation_evidence: str = ""


def make_canonical_key(company_name: str, title: str) -> str:
    """Source-independent identity for a role: the same company + same normalized title.

    Aggregators (Adzuna/Jooble) repost one vacancy per city and the employer's own ATS
    lists it again, so this key collapses those into a single dashboard row.
    """
    c_norm = normalize_company_name(company_name)
    t_norm = normalize_role_title(title)
    t_norm = re.sub(r"\b(?:20\d\d|remote|hybrid|onsite|on site|uk|united kingdom|london|"
                    r"manchester|edinburgh|glasgow|bristol|cambridge|birmingham|leeds|belfast|"
                    r"cardiff|reading|oxford|intake|start|september|july|autumn|summer)\b", " ", t_norm)
    t_norm = re.sub(r"\s+", " ", t_norm).strip()
    digest = hashlib.sha256(f"{c_norm}|{t_norm}".encode("utf-8")).hexdigest()[:20]
    return f"canon_{digest}"


def is_recruiter_or_training_scheme(company_name: str, title: str = "", description: str = "") -> str:
    """Return a reject reason ('recruiter_agency' / 'training_scheme') or '' for a genuine employer."""
    norm = normalize_company_name(company_name)
    raw_low = (company_name or "").lower()
    if norm:
        for agency in RECRUITER_AGENCY_NAMES:
            if norm == agency or (" " in agency and norm.startswith(agency + " ")):
                return "recruiter_agency"
    if any(tok in raw_low for tok in RECRUITER_NAME_TOKENS):
        return "recruiter_agency"
    if any(tok in raw_low for tok in TRAINING_SCHEME_NAME_TOKENS):
        return "training_scheme"
    title_low = (title or "").lower()
    if "trainee" in title_low:
        blob = f"{title_low}\n{(description or '').lower()}"
        if any(p in blob for p in TRAINING_SCHEME_TEXT_PATTERNS):
            return "training_scheme"
    return ""


def make_job_dedup_key(
    company_name: str,
    title: str,
    url: str,
    external_id: str = "",
    *,
    source: str = "",
    location: str = "",
) -> str:
    c_norm = normalize_company_name(company_name)
    t_norm = normalize_role_title(title)
    if source in ("adzuna_uk", "reed_uk"):
        loc_norm = re.sub(r"[^a-z0-9]+", " ", (location or "").lower()).strip()
        raw = f"{c_norm}|{t_norm}|{loc_norm}"
    elif external_id:
        raw = f"{c_norm}|{external_id}"
    else:
        clean_url = url.split("?")[0].rstrip("/").lower()
        raw = f"{c_norm}|{t_norm}|{clean_url}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    return f"job_{digest}"


_EXCLUDE_SENIORITY_PATS = tuple(
    re.compile(rf"\b{re.escape(term.strip())}\b", re.IGNORECASE)
    for term in EXCLUDE_SENIORITY_TERMS
)

_UK_LOCATION_PATS = tuple(
    re.compile(rf"\b{re.escape(tok)}\b", re.IGNORECASE)
    for tok in UK_LOCATION_TOKENS
)

_NON_UK_PATS = tuple(
    re.compile(rf"\b{re.escape(m)}\b", re.IGNORECASE)
    for m in (*_NON_UK_MARKERS, "new york", "new york city", "san francisco", "california", "seattle", "austin", "boston", "chicago", "nyc", "ca", "ny")
)


def is_uk_location(location: str, *, default_uk: bool = False) -> bool:
    raw = (location or "").strip()
    low = raw.lower()
    if not low:
        return default_uk
    # Multi-country search: any target country (TARGET_COUNTRIES) counts, not only the UK.
    if in_target_region(raw):
        return True
    if only_excluded_countries(raw):
        return False
    # Strip UK-safe prefix check BEFORE checking bare tokens; also guard "new york" before "york"!
    has_uk = any(p.search(low) for p in _UK_LOCATION_PATS) or bool(re.search(r"(?:^|[,|/ ]+)gb(?:$|[,|/ ]+)", low))
    # Remove "new york" before testing "york"
    low_no_ny = re.sub(r"\bnew york(?:\s+city)?\b", "", low)
    if low_no_ny != low:
        has_uk = any(p.search(low_no_ny) for p in _UK_LOCATION_PATS)
    if has_uk:
        return True
    if any(p.search(low) for p in _NON_UK_PATS):
        return False
    # Ambiguous single word like "Remote" or "Hybrid" without country
    return default_uk and ("remote" in low or "hybrid" in low)


_EXPLICIT_FOREIGN_LOCATION = re.compile(
    r"\b(?:united states|u\.?s\.?a?\.?|spain|brazil|egypt|argentina|poland|india|ireland|germany|"
    r"france|canada|netherlands|portugal|australia|singapore|florida|san francisco|new york|dublin|"
    r"amsterdam|berlin|paris|warsaw|toronto|ontario)\b", re.I,
)


def employer_location_scope(location: str, country_codes: tuple[str, ...] = ()) -> str:
    """Return UK, overseas, or unknown using only employer-provided location evidence."""
    if in_target_region(location or "", tuple(country_codes)):
        return "uk"   # "uk" here means "inside the search region" (UK + TARGET_COUNTRIES)
    explicit = {code.strip().upper() for code in country_codes if code and code.strip()}
    if explicit & {"GB", "GBR", "UK", "UNITED KINGDOM"}:
        return "uk"
    if explicit:
        return "non_uk"
    location = re.sub(r"\bnorthern ireland\b", "Belfast, UK", location or "", flags=re.I)
    location = re.sub(r"\bnew york\b", "United States", location, flags=re.I)
    segments = re.split(r"\s*(?:\||;|\n|\s[/–—-]\s)\s*", location)
    for part in segments:
        if re.search(r"\b(?:united kingdom|uk|gbr|england|scotland|wales)\b", part, re.I):
            return "uk"
        if is_uk_location(part) and not (_EXPLICIT_FOREIGN_LOCATION.search(part) or any(p.search(part) for p in _NON_UK_PATS)):
            return "uk"
        # Comma-separated offices are common, but a state or province directly after a
        # shared city name specifies that office (London, Ontario; Cambridge, MA).
        if re.search(r"\blondon\b", part, re.I) and not re.search(
            r"\blondon\s*,?\s*(?:ontario|on\b|canada|united states|u\.?s\.?a?\.?\b)", part, re.I,
        ):
            return "uk"
    if _EXPLICIT_FOREIGN_LOCATION.search(location) or any(p.search(location) for p in _NON_UK_PATS):
        return "non_uk"
    return "unknown"


def work_authorisation(*texts: str) -> tuple[str, str]:
    """Classify the role's documented work authorisation independently of the sponsor register."""
    blob = "\n".join(t for t in texts if t)
    normalized = re.sub(r"\bu\.\s?k\.?(?=\W|$)", "uk", blob.lower())
    explicit_refusal = re.search(
        r"(?:\b(?:visa )?sponsorship (?:is |will be )?(?:not available|not offered|not provided|unavailable)\b|"
        r"\b(?:existing|indefinite|unrestricted) (?:uk )?right to work (?:in the uk )?is (?:required|mandatory|essential)\b|"
        r"\b(?:cannot|can.t|will not|won.t|unable to|do not|does not)\s+(?:provide |offer |support )?(?:visa )?sponsor\w*\b|"
        r"\b(?:must|need to|required to) (?:already )?(?:be authori[sz]ed|have (?:an? |the )?(?:existing |full )?right) to work in the uk\b|"
        r"\b(?:must|need to|required to) (?:already )?(?:hold|have) (?:an? )?(?:current|active|valid|existing) "
        r"(?:sc clearance|dv clearance|security clearance|developed vetting)\b|"
        r"\b(?:uk|british) (?:citizens|nationals) only\b)",
        normalized,
    )
    if explicit_refusal:
        return "explicit_no", normalized[max(0, explicit_refusal.start() - 35):explicit_refusal.end() + 40]
    for signal, phrases in (("explicit_no", HARD_NO_SPONSORSHIP_PATTERNS), ("explicit_yes", EXPLICIT_SPONSORSHIP_PATTERNS)):
        for phrase in phrases:
            if (i := normalized.find(phrase)) >= 0:
                return signal, normalized[max(0, i - 40):i + len(phrase) + 45].strip()[:200]
    return "unknown", ""


def has_entry_level_requirements(description: str) -> bool:
    return bool(_EARLY_CAREER_EVIDENCE.search(description) and not _HIGH_YOE_PAT.search(description))


def classify_role_cluster(title: str, *, early_career: bool = False, level_open: bool = False) -> tuple[bool, str]:
    low = (title or "").lower().replace("–", "-").strip()
    if not low:
        return False, "other"
    if any(p.search(low) for p in _EXCLUDE_SENIORITY_PATS):
        return False, "excluded_seniority"

    if _COMMERCIAL_JOB_TITLE_PAT.search(low) or (_COMMERCIAL_ROLE_PAT.search(low) and not any(
        pattern.search(low) for pattern in (_SWE_BACKEND_PAT, _AI_ML_PAT, _DATA_DS_PAT)
    )):
        return False, "other"

    for cluster, exact_set in _EXACT_TITLES_BY_CLUSTER.items():
        if low in exact_set or any(ex in low for ex in exact_set):
            return True, cluster

    if _GRAD_PROGRAMME_PAT.search(low):
        return True, "graduate_programmes"

    has_junior = early_career or bool(_JUNIOR_SIGNAL_PAT.search(low))
    non_tech = bool(_NON_TECH_ROLE_PAT.search(low))
    if _GRAD_TITLE_PAT.search(low) and _TECH_TOPIC_PAT.search(low) and not non_tech:
        if _AI_ML_PAT.search(low):
            return True, "ai_ml"
        if _SWE_BACKEND_PAT.search(low) or re.search(r"\bsoftware\b", low):
            return True, "software_backend"
        return True, "graduate_programmes"
    if has_junior and re.search(r"\bdevelopers?\b", low) and not non_tech:
        return True, "software_backend"
    has_role_noun = bool(_ROLE_NOUN_PAT.search(low))
    if not has_role_noun:
        return False, "not_a_job_role"

    if _AI_ML_PAT.search(low):
        # Allow standalone specialized AI roles (e.g. "Applied AI Engineer", "LLM Engineer") or junior AI roles
        if has_junior or any(k in low for k in ("applied ai", "generative ai", "llm", "ai agent", "ai automation", "ai evaluation", "computer vision", "nlp")):
            return True, "ai_ml"
    if _DATA_DS_PAT.search(low):
        if has_junior or any(k in low for k in ("analytics engineer", "etl developer", "applied data scientist", "data platform", "data infrastructure", "data software")):
            return True, "data_ds"
    if _SWE_BACKEND_PAT.search(low):
        if has_junior or any(k in low for k in ("python developer", "api developer", "application developer", "backend software engineer")):
            return True, "software_backend"

    # A tech role with no stated level ("Software Engineer", "ML Engineer") whose description doesn't ask for
    # 3+ years is often open to graduates; the apply step still checks the posting's real requirements.
    if level_open and not non_tech and not _LEVEL_WORD_PAT.search(low):
        if _AI_ML_PAT.search(low):
            return True, "ai_ml"
        if _DATA_DS_PAT.search(low):
            return True, "data_ds"
        if _SWE_BACKEND_PAT.search(low):
            return True, "software_backend"

    return False, "other"


def evaluate_job_deterministically(
    *,
    company_name: str,
    title: str,
    location: str,
    description: str = "",
    is_uk_sponsor_company: bool = False,
    default_uk_location: bool = False,
) -> FilterResult:
    level_open = bool(description and len(description) > 200 and not _HIGH_YOE_PAT.search(description)
                      and not _MID_YOE_PAT.search(description))
    role_ok, cluster = classify_role_cluster(title, early_career=has_entry_level_requirements(description),
                                             level_open=level_open)
    if (not role_ok and cluster in {"other", "not_a_job_role"} and _GENERIC_ENGINEERING_GRAD_PAT.search(title)
            and not _NON_TECH_ROLE_PAT.search(title) and not _COMMERCIAL_ROLE_PAT.search(title)
            and _SOFTWARE_WORK_PAT.search(description)):
        role_ok, cluster = True, "software_backend"
    if not role_ok:
        return FilterResult(
            matched=False,
            reject_reason=cluster if cluster != "other" else "role_mismatch",
            role_cluster=cluster,
            sponsorship_signal="unknown",
            assessment_warning=False,
            assessment_warning_text="",
            grad_2027_fit="unknown",
            heuristic_score=0,
            recommended_resume="Backend",
        )

    # Titles often carry the real location ("Applied AI Engineer – Massachusetts") even when the
    # source only gives the company's registered UK city, so a non-UK title wins over location.
    title_says_non_uk = (not any(p.search(title.lower()) for p in _UK_LOCATION_PATS)) and any(
        p.search(title.lower()) for p in _NON_UK_PATS
    ) and not in_target_region(title)
    if title_says_non_uk or not is_uk_location(location, default_uk=default_uk_location):
        return FilterResult(
            matched=False,
            reject_reason="non_uk_location",
            role_cluster=cluster,
            sponsorship_signal="unknown",
            assessment_warning=False,
            assessment_warning_text="",
            grad_2027_fit="unknown",
            heuristic_score=0,
            recommended_resume="Backend",
        )

    agency_reason = is_recruiter_or_training_scheme(company_name, title, description)
    if agency_reason:
        return FilterResult(
            matched=False,
            reject_reason=agency_reason,
            role_cluster=cluster,
            sponsorship_signal="unknown",
            assessment_warning=False,
            assessment_warning_text="",
            grad_2027_fit="unknown",
            heuristic_score=0,
            recommended_resume="Backend",
        )

    blob = f"{title}\n{location}\n{description}".lower()
    blob = re.sub(r"\bu\.\s?k\.?(?=\W|$)", "uk", blob)

    # Check hard UK sponsorship blockers
    role_signal, work_evidence = work_authorisation(title, description)
    sponsorship_signal = role_signal
    if role_signal == "unknown" and is_uk_sponsor_company:
        sponsorship_signal = "licensed_sponsor"

    # Check in-person assessment warning (KEEP VISIBLE WITH WARNING!)
    assessment_hit = next((p for p in IN_PERSON_ASSESSMENT_PATTERNS if p in blob), None)
    assessment_warning = assessment_hit is not None
    assessment_warning_text = (
        f"Mentions '{assessment_hit}' — verify online interview option from India before investing time."
        if assessment_hit
        else ""
    )

    # Grad 2027 / experience fit check
    grad_fit = "unclear"
    if _HIGH_YOE_PAT.search(blob):
        grad_fit = "mismatch"
    elif _STALE_COHORT_PAT.search(blob) and not _UK_GRAD_2027_PAT.search(blob):
        grad_fit = "mismatch"
    elif _UK_GRAD_2027_PAT.search(blob) or "graduate" in title.lower() or "new grad" in title.lower():
        grad_fit = "yes"

    # Resume routing
    ai_hits = sum(1 for kw in ("ai", "llm", "ml", "machine learning", "vision", "nlp", "rag", "data scientist") if kw in blob)
    backend_hits = sum(1 for kw in ("backend", "fastapi", "api", "sql", "python", "data engineer", "etl", "java") if kw in blob)
    recommended_resume = "Applied AI" if (cluster == "ai_ml" or ai_hits > backend_hits) else "Backend"

    # Heuristic base score (0-100) before optional local LLM refinement
    score = 45
    if cluster in ("ai_ml", "software_backend", "data_ds"):
        score += 15
    elif cluster == "graduate_programmes":
        score += 10
    if sponsorship_signal == "explicit_yes":
        score += 22
    elif sponsorship_signal == "licensed_sponsor":
        score += 14
    elif sponsorship_signal == "explicit_no":
        score -= 40
    if grad_fit == "yes":
        score += 12
    elif grad_fit == "mismatch":
        score -= 22
    if any(k in blob for k in ("python", "fastapi", "sql", "llm", "computer vision", "duckdb")):
        score += 8
    if assessment_warning:
        score -= 5
    score = max(0, min(100, score))
    company_tier = classify_company_tier(company_name)

    return FilterResult(
        matched=True,
        reject_reason="",
        role_cluster=cluster,
        sponsorship_signal=sponsorship_signal,
        assessment_warning=assessment_warning,
        assessment_warning_text=assessment_warning_text,
        grad_2027_fit=grad_fit,
        heuristic_score=score,
        recommended_resume=recommended_resume,
        company_tier=company_tier,
        work_authorisation_signal=role_signal,
        work_authorisation_evidence=work_evidence,
    )
