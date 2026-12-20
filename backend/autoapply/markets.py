"""Country scope for applications. Scan can cover more places than the filler.

Country, residence and work permission are independent facts. A salary comes from this
application's Answer Bank snapshot. No exchange rates or immigration rules are inferred.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from math import ceil
from pathlib import Path

from backend import geo
from backend.filter_rules import UK_LOCATION_TOKENS, employer_location_scope

NAMES = dict(
    zip(
        "GB IE DE NL FR ES PT PL SE DK FI NO BE AT CH CZ IT EE LU IS GR HU RO BG HR SI SK LT LV MT CY RS UA BA AL MK ME MD XK LI MC AD SM TR SG MY CA AU NZ JP KR DXB".split(),
        (
            "UK|Ireland|Germany|Netherlands|France|Spain|Portugal|Poland|Sweden|Denmark|Finland|Norway|Belgium|Austria|Switzerland|Czechia|Italy|Estonia|Luxembourg|Iceland|Greece|Hungary|Romania|Bulgaria|Croatia|Slovenia|Slovakia|Lithuania|Latvia|Malta|Cyprus|Serbia|Ukraine|Bosnia and Herzegovina|Albania|North Macedonia|Montenegro|Moldova|Kosovo|Liechtenstein|Monaco|Andorra|San Marino|Turkey|Singapore|Malaysia|Canada|Australia|New Zealand|Japan|South Korea|Dubai"
        ).split("|"),
        strict=True,
    )
)
_UK = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(t) for t in UK_LOCATION_TOKENS) + r"|britain|gb|gbr)(?!\w)", re.I
)
_UK_EXPLICIT = re.compile(
    r"\b(?:united kingdom|uk|u\.k\.?|gb|gbr|britain|england|scotland|wales|northern ireland)\b", re.I
)
_OTHER = re.compile(
    r"\b(?:mexico|méxico|guadalajara|monterrey|tijuana|united states|u\.s\.a?|usa|india|bengaluru|chennai|brazil|buenos aires|argentina|egypt)\b|\bUS\b"
)
_US_STATE = re.compile(
    r",\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)\b"
)
_CANADA = re.compile(
    r"\b(?:canada|toronto|ontario|vancouver|calgary|ottawa|quebec|montreal|montréal|alberta|edmonton|british columbia)\b",
    re.I,
)
_CAN_PROVINCE = re.compile(r",\s*(?:ON|BC|QC|AB|MB|SK|NS|NB|NL|PE|NT|YT|NU)\b")
_OUTSIDE = re.compile(r"\b(?:not (?:in|open to)|excluding|except|outside (?:of )?|unverified)\b", re.I)


def targets():
    return geo.target_countries() & NAMES.keys()


def countries(location: str) -> set[str]:
    """Read an employer's location field, never a generic page/footer or the candidate's country."""
    raw = re.sub(r"\b(?:new south wales|NSW)\b", "Australia", location or "", flags=re.I)
    raw = re.sub(r"\bnorthern ireland\b", "Belfast, UK", raw, flags=re.I)
    if _OUTSIDE.search(raw):
        return set()
    result = set()
    for part in re.split(r"\s*(?:[|;\n]|\s[/–—]\s)\s*", raw):
        part = part.strip()
        if not part:
            continue
        # Canada can be spelt CA by ATSs. A bare US state suffix is never Canadian evidence.
        if _CANADA.search(part) and re.search(r",\s*CA$", part):
            part = part[:-2] + "Canada"
        codes = geo.detect_countries(part)
        if _CAN_PROVINCE.search(part) and ("US" not in codes):
            codes = {"CA"}
        us_state = _US_STATE.search(part)
        if us_state:
            tail = us_state[0].split(",")[-1].strip()
            # Distinguish a supported ISO country from a US state using the accompanying city.
            known_iso = tail in NAMES and tail in geo.detect_countries(part[: us_state.start()])
            if not known_iso and not _CAN_PROVINCE.search(part):
                codes = {"US"}
        if re.search(
            r"\b(?:united states|usa|u\.s\.a?|mexico|méxico|california|florida|washington state)\b",
            part,
            re.I,
        ) or re.search(r"\bUS\b", part):
            codes = {"US"} if "mexico" not in part.lower() else {"outside"}
        if _OTHER.search(part.casefold()) or re.search(r"\bUS\b", part):
            codes.add("outside")
        if "US" not in codes and (_UK_EXPLICIT.search(part) or (not codes and _UK.search(part))):
            codes.add("GB")
        if part.casefold() in ("uk", "united kingdom", "gb", "gbr"):
            codes = {"GB"}
        if not codes and employer_location_scope(part) == "non_uk":
            codes.add("outside")
        result.update(codes)
    return result


def scope(location: str) -> str:
    codes = countries(location)
    if not codes:
        return "unknown"
    return "uk" if codes & targets() else "non_uk"  # legacy scanner vocabulary for in/out of scope


def resolve(location: str, posting: str = "") -> str:
    """A single eligible destination. Prefer a vacancy's actual location line over a country guess."""
    stored = countries(location)
    allowed = targets()
    if stored and not stored & allowed:
        return ""
    provided = set()
    for line in posting.splitlines()[:80]:
        match = re.match(
            r"^\s*(?:(?:job |work |office |role )?locations?|based (?:at|in)|this (?:role|position) is based in|job country)\s*(?:[:\-–—]\s*|\s+)(.{2,110})$",
            line,
            re.I,
        )
        if match and not re.search(
            r"headquarter|registered office|open to|offices worldwide|copyright|privacy", line, re.I
        ):
            provided.update(countries(match[1]))
    choices = (stored & provided if stored and provided else stored or provided) & allowed
    return next(iter(choices)) if len(choices) == 1 else ""


# Only explicitly named currencies are accepted. No conversions between currencies.
_SYMBOLS = {"£": "GBP", "€": "EUR", "S$": "SGD", "C$": "CAD", "CA$": "CAD", "RM": "MYR", "ZŁ": "PLN", "¥": "JPY", "₩": "KRW"}
_CURRENCY = r"(?<![a-zA-Z])(?:CA\$|C\$|S\$|£|€|GBP|EUR|SGD|CAD|MYR|PLN|SEK|NOK|DKK|CHF|CZK|HUF|RON|BGN|ISK|TRY|RM|ZŁ|USD|AUD|NZD|JPY|KRW|AED|¥|₩)(?![a-zA-Z])"
_MONEY = re.compile(r"(" + _CURRENCY + r")\s*(\d{1,3}(?:[ ,.\u00a0]\d{3})+|\d+)([kK]?)(?![\d.,]\d)", re.I)
_MONTH = re.compile(
    r"\b(?:monthly|months?|mo|mensuel|monatlich|mensual|mensile|mês|maand)\b|p\.?m\.?\b", re.I
)
_YEAR = re.compile(
    r"\b(?:annual(?:ly)?|annum|years?|yearly|yr|annuel|jahr|anual|annuo|jaar|ano)\b|p\.?a\.?\b", re.I
)
_UNSUPPORTED = re.compile(
    r"\b(?:hourly|hours?|hr|daily|day|weekly|week|fortnightly|net|take[- ]home|current|previous|last drawn|historical|equity|bonus|commission|stock|total compensation)\b",
    re.I,
)
_SALARY = re.compile(
    r"\b(?:salar(?:y|ies|ial)|pay(?: rate)?|compensation|remuneration|ctc|wage|gehalt\w*|salaire|salaris\w*|sal[aá]rio|retribuzione|stipendio|wynagrodzeni\w*|lön|gaji)\b",
    re.I,
)
_GB_ONLY = {
    "uk_right_to_work",
    "needs_sponsorship",
    "visa_type_needed",
    "current_visa",
    "why_uk",
    "years_in_uk",
    "uk_grade_equivalent",
    "in_person_interview",
    "security_clearance",
    "preferred_locations",
}
_PATHS = {"resume_backend", "resume_applied_ai", "cover_letter_template", "transcript"}


def is_salary(label: str) -> bool:
    return bool(_SALARY.search(label))


def _unit(text: str, default: str) -> str:
    month, year = _MONTH.search(text), _YEAR.search(text)
    if month and year:
        return ""
    return "month" if month else "year" if year else default


def _ccy(symbol: str) -> str:
    return _SYMBOLS.get(symbol.upper(), symbol.upper())


@dataclass(frozen=True)
class Salary:
    currency: str
    minimum: int
    maximum: int | None
    period: str
    annual_hint: int = 0

    def bounds(self, label: str):
        if _UNSUPPORTED.search(label) or not is_salary(label):
            return None
        currencies = {_ccy(s) for s in re.findall(_CURRENCY, label, re.I)}
        if currencies and currencies != {self.currency}:
            return None
        if "$" in label and not currencies and self.currency not in {"CAD", "SGD"}:
            return None
        period = _unit(label, self.period)
        if not period:
            return None
        lo, hi = self.minimum, self.maximum
        if period != self.period:
            if period == "month":
                lo, hi = ceil(lo / 12), (ceil(hi / 12) if hi == lo else hi // 12) if hi else None
            else:
                lo, hi = max(lo * 12, self.annual_hint), hi * 12 if hi else None
        if hi is not None and hi < lo:
            return None
        return lo, hi, period

    def display(self, label="Expected salary"):
        bounds = self.bounds(label)
        if not bounds:
            return ""
        lo, hi, period = bounds
        return f"{self.currency} {lo}" + (f"–{hi}" if hi and hi != lo else "") + f"/{period}"


def bank_line(code: str, answers: dict) -> str:
    if code not in NAMES:
        return ""
    aliases = {code.casefold(), NAMES[code].casefold()}
    if code == "GB":
        aliases.update(["united kingdom", "britain"])
    if code == "CZ":
        aliases.add("czech republic")
    for line in str(answers.get("salary_by_country", "")).splitlines():
        key, sep, value = line.partition(":")
        if sep and aliases & {s.strip().lower() for s in key.split("/")}:
            return value.strip()
    return str(answers.get("salary_expectation") or "") if code == "GB" else ""


def salary(code: str, answers: dict) -> Salary | None:
    """Interpret only an explicit range in the saved line. Never treat a date as a salary."""
    line = bank_line(code, answers)
    base, _, note = line.partition("(")
    found = list(_MONEY.finditer(base))
    if not found or re.search(r"confirm|check before|verify|unknown|tbd", base, re.I):
        return None
    first = found[0]
    currency = _ccy(first[1])
    # USD never (not a target market). AUD/NZD only when written as the code, since a bare "$" is ambiguous.
    if any(_ccy(m[1]) != currency for m in found) or currency == "USD":
        return None

    def number(m):
        return int(re.sub(r"\D", "", m[2])) * (1000 if m[3] else 1)

    minimum = number(first)
    trailer = base[first.end() :]
    high = re.match(
        r"\s*(?:[-–—]|to)\s*(?:" + _CURRENCY + r")?\s*(\d{1,3}(?:[ ,.\u00a0]\d{3})+|\d+)([kK]?)",
        trailer,
        re.I,
    )
    maximum = int(re.sub(r"\D", "", high[1])) * (1000 if high[2] else 1) if high else None
    period = _unit(base.split(", about")[0], "year")
    if not period or minimum <= 0:
        return None
    annual_hint = 0
    if period == "month" and len(found) > 1 and _YEAR.search(base[found[-1].end() :]):
        annual_hint = number(found[-1])
    for part in note.split(";"):
        if re.search(r"\b(?:minimum|floor)\b", part, re.I):
            for m in _MONEY.finditer(part):
                if _ccy(m[1]) != currency:
                    return None
                v = number(m)
                unit = _unit(part, period)
                if not unit:
                    return None
                if unit != period:
                    v = ceil(v / 12) if period == "month" else v * 12
                minimum = max(minimum, v)
    if maximum is not None and maximum < minimum:
        return None
    return Salary(currency, minimum, maximum, period, annual_hint)


PROFILE_PATH = Path(__file__).resolve().parents[2] / "data" / "filler_profile.json"


def profile():
    """Read the applicant's portable, explicit corrections. Never derive them from a home address."""
    raw = json.loads(PROFILE_PATH.read_text())
    if not (raw.get("work_authorisation") == ["IN"] and raw.get("requires_sponsorship_abroad") is True):
        raise ValueError("Reconfirm the application profile before using foreign work permissions")
    return raw


def confirmed_facts(answers):
    facts = {}
    if answers.get("country"):
        facts["home_country"] = (
            "Currently living in " + answers["country"] + ". No other legal residence status implied."
        )
    if (
        answers.get("_application_country") == "GB"
        and answers.get("willing_to_relocate") == "Yes"
        and str(answers.get("work_mode", "")).lower() == "any"
    ):
        facts["office_attendance"] = (
            "Willing to relocate to the UK and accept any working pattern, including office and hybrid work, after graduation and securing sponsorship. This is not present work permission or a current UK address."
        )
    if answers.get("_authorised_only_in") == "IN":
        facts["work_permission"] = (
            "Current work authorisation only in India. Needs sponsorship outside India. No particular visa type implied."
        )
    if country := answers.get("_latest_country"):
        facts["latest_country"] = (
            f"Most recent country of citizenship or permanent residency is {country}. This does not establish any earlier status, dual nationality or birthplace."
        )
    if answers.get("_us_export_person") == "No":
        facts["us_status"] = (
            "No to US citizen, US lawful permanent resident, or US protected individual (refugee or asylee) under 8 USC 1324b(a)(3). No other export facts confirmed."
        )
    return facts


def scoped_answers(answers: dict, code: str) -> dict:
    """Copy, never edit the shared Answer Bank. Missing overseas authorisations stay missing."""
    facts = {k: v for k, v in answers.items() if k not in {"salary_by_country", "salary_expectation"}}
    facts["_application_country"] = code
    if code != "GB":
        for key in _GB_ONLY:
            facts.pop(key, None)
        for key in ("anything_else", "cover_letter_notes"):
            facts[key] = "\n".join(
                line
                for line in str(facts.get(key, "")).splitlines()
                if not re.search(r"\b(?:UK|United Kingdom|Britain|GBP|Skilled Worker)\b|£", line, re.I)
            )
        for key in ("needs_sponsorship", "current_visa", "visa_type_needed", "right_to_work"):
            explicit = answers.get(f"{code.lower()}_{key}")
            if explicit:
                facts[key] = explicit
    # Explicit personal update from the applicant. Keep it local to Auto Apply.
    # The job country is independent of residence and of the visa scheme used.
    if code in NAMES:
        direct = profile()
        facts.update(
            _authorised_only_in=direct["work_authorisation"][0], right_to_work="No", needs_sponsorship="Yes"
        )
        if latest := direct.get("most_recent_citizenship_or_permanent_residence"):
            facts["_latest_country"] = latest
        if direct.get("us_export_person") is False:
            facts["_us_export_person"] = "No"
        if code == "GB":
            facts["uk_right_to_work"] = "No"
    pay = salary(code, answers)
    if pay:
        facts["salary_expectation"] = pay.display()
    return facts


def status_sources(label, answers):
    """Offer only relevant applicant facts for an unfamiliar question. A second review checks entailment."""
    text = " ".join(label.casefold().split())
    # A preamble about the employer's potential license is not an applicant license question.
    text = re.sub(
        r"\b(?:may|might|will|would) (?:need to )?(?:obtain|apply for) an? export licen[sc]e\b", "", text
    )
    if re.search(
        r"\b(?:spouse|family|relative|parents?|related|children|partner|declare|attest|acknowledge|agree|consent|certify|ever|previously|birth|other citizenship|dual|additional|clearance|passport|travel|embargo|licen[cs]e|sanctions?|criminal|history)\b",
        text,
    ):
        return {}
    facts = confirmed_facts(answers)
    keys = set()
    if (
        re.search(r"\b(?:most recent(?:ly)?|last|latest)\b", text)
        and re.search(r"citizen|nationality", text)
        and re.search(r"permanent residen", text)
    ):
        keys.add("latest_country")
    if re.search(r"\b(?:u\.?s\.?a?|united states|american)\b", text) and re.search(
        r"citizen|lawful permanent|green card|protected individual|u\.?s\.? person", text
    ):
        keys.add("us_status")
    return {key: facts[key] for key in keys if key in facts}


# Deliberately separate "needs a sponsor" from "can work without a sponsor".
_WORK = re.compile(
    r"\b(?:right to work|permission to work|(?:work|residen(?:t|ce)) permit|authori[sz]\w*|entitled to work|eligible to work|legally work|allowed to work|work visa|work eligibility|sponsor(?:ship|ed|ing)?|visa support|immigration support|work rights?|employment eligibility|arbeits(?:erlaubnis|berechtigung)|visum|autorisation de (?:travail|travailler)|autoris[ée]e? à travailler|permis de travail|permiso de trabajo|autorizad[oa] para trabajar|patrocinio|autorizza\w* a lavorare|recht om te werken|werkvergunning|diritto di lavorare|permesso di lavoro|parrainage)\b",
    re.I,
)


def work_answer(label: str, answers: dict) -> tuple[str, str] | None:
    """Return a source and polarity only when the applicant's direct statement resolves it."""
    if answers.get("_authorised_only_in") != "IN":
        return None
    text = " ".join(label.lower().replace("’", "'").split()).strip(" ?*:")
    if re.search(
        r"\b(?:if so|if yes|if no|if you|se s[iì]|se no|si oui|si s[ií]|falls ja|wenn ja|che tipo|qual[ei]|quel type|qu[eé] tipo|welche|specificare|indicare|explain|d[eé]tails?|which visa|permit type|what visa)\b",
        text,
    ):
        return None
    if not _WORK.search(text):
        return None
    if re.search(
        r"\b(?:describe|explain|what (?:kind|type)|specify|details|which (?:type|visa|permit|citizenship|passport|nationality|status)|expiry|expiration|how long|how many|when|nationality|citizen\w*|security clearance|refugee|visa category|transfer|attest|i certify|family members?|parents?|spouse)\b",
        text,
    ):
        return None
    if re.search(r"\b(?:india|indien|inde)\b", text) and (countries(text) & set(NAMES) or "outside " in text):
        return None
    india = bool(re.search(r"\b(?:in|for|within) (?:india|indien|inde)\b", text))
    if "india" in text and not india:
        return None
    needs = bool(
        re.search(
            r"(?:(?:need|requires?|requiring|seek|requir(?:e|ing)|depend on|looking for|benötigen|besoin|necesita\w*).{0,80}(?:sponsor|visa|work permit|immigration|visum|parrainage|patrocinio)|(?:sponsor\w*|visa|work permit).{0,40}(?:required|needed|necessary)|(?:sponsor|support) you|(?:do|will|would) (?:we|the company).{0,30}sponsor)",
            text,
        )
    )
    no_need = bool(
        re.search(
            r"\b(?:without|sans|ohne|sin|zonder)\b.{0,60}(?:sponsor|visa|work permit|restriction|immigration|parrainage|patrocinio|visum|limitation)|\b(?:do |will |would )?(?:you )?(?:not |don't |won't |wouldn't )(?:need|require).{0,55}(?:sponsor|visa)|\bno (?:visa )?sponsorship (?:is )?(?:needed|required)\b",
            text,
        )
    )
    permission = bool(
        re.search(
            r"\b(?:right to work|work rights?|(?:work|residence) (?:authori[sz]ation|permit)|authori[sz]ed to (?:legally )?work|eligible to work|legally (?:allowed |able )?(?:to )?work|entitled to work|permission to work|allowed to work|valid (?:work )?visa|employment authori[sz]ation|arbeits(?:erlaubnis|berechtigung)|autorisation de (?:travail|travailler)|autoris[ée]e? à travailler|permis de travail|permiso de trabajo|autorizad[oa] para trabajar|autorizza\w* a lavorare|recht om te werken|werkvergunning|diritto di lavorare|permesso di lavoro)\b",
            text,
        )
    )
    if (
        re.search(r"\b(?:and|or|and/or)\b.{0,45}\b(?:need|require|must|do you)\b.{0,35}sponsor", text)
        and permission
        and not no_need
    ):
        return None
    negative = bool(
        re.search(
            r"\b(?:not (?:currently |legally )?(?:authori[sz]ed|eligible|entitled|allowed)|(?:not|don't) have (?:the )?right to work|lack (?:the )?right to work|unable to work)\b",
            text,
        )
    )
    if negative and permission:
        return "no_current_permission", "No" if india else "Yes"
    if no_need:
        return "can_work_without_sponsorship", "Yes" if india else "No"
    if needs:
        return "needs_sponsorship", "No" if india else "Yes"
    if permission:
        return "right_to_work", "Yes" if india else "No"
    return None
