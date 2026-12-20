"""Validate a single Gemini field decision against the scoped Answer Bank and live choices.

The suggestions are references that Gemini may explicitly request. Nothing here clicks the browser,
selects the next field, writes a different value on a failed check, or calls another model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from backend.autoapply import filling, guard, markets
from backend.autoapply.answerer import Answer, _rule_answer
from backend.autoapply.form import _norm, city_picker

OTP = re.compile(
    r"\b(?:passcode|verification code|one[ -]time (?:pass ?code|password|code)|otp|security code|confirmation code|email code)\b",
    re.I,
)
WORK = re.compile(
    r"\b(?:right to work|permit to work|sponsor(?:ship|ed|ing)?|visa|work (?:permit|authori[sz]ation|eligibility)|immigration|authori[sz]ed|legally (?:able|eligible|entitled)|eligible to work|permission to work|allowed to work|citizen(?:ship)?|valid work|autorisation de travail|arbeitserlaubnis|permiso de trabajo)\b",
    re.I,
)
_SENSITIVE = re.compile(
    r"\b(?:religion|veteran|related to|relative|relationship|family member|export control|protected individual|us person|disability|sexual orientation|gender|ethnic\w*|marital|race|passport|medical|driving licen[cs]e|criminal|security clearance|political|signature|certif(?:y|ication of)|attest|i agree|declar\w*|acknowledge|consent|terms and conditions|background check|voluntary self|i confirm|proof of|account number|bank details|tax id|ssn|social security|identity number)\b",
    re.I,
)
_PREFERENCE = re.compile(
    r"\b(?:office|country|cit(?:y|ies)|location|region|locations|offices|countries)\b", re.I
)
_CURRENCY_NAMES = {
    "GBP": "sterling|british pound",
    "CAD": "canadian dollar",
    "SGD": "singapore dollar",
    "EUR": "euros?",
    "MYR": "ringgit",
    "PLN": "zloty",
    "SEK": "swedish krona",
    "CHF": "swiss franc",
    "NOK": "norwegian krone",
}


class Rejected(ValueError):
    """The requested change was not authorised or cannot be proven safe."""


@dataclass(frozen=True)
class Constraint:
    source: str = ""
    value: Any = None
    reason: str = ""
    evidence: tuple[str, ...] = ()

    def public(self, redact):
        if self.evidence:
            return {
                "evidence": list(self.evidence),
                "use": "Answer only if the named facts alone prove the exact answer. Otherwise leave unavailable.",
            }
        if self.reason:
            return {"unavailable": self.reason[:150]}
        if self.source:
            data = {"source": self.source}
            if self.source.startswith("file:"):
                data["use"] = "approved file"
            elif self.source == "generated:cover_letter":
                data["use"] = "approved job-specific letter"
            else:
                data["suggestion"] = redact.clean(self.value)
            return data
        return {"use": "value grounded in candidate facts only"}


def _salary(q, ctx):
    pay = ctx.pay
    if not pay:
        return Constraint(reason="Missing numeric salary in the Answer Bank for this job country")
    detail = f"{q.label} {q.placeholder or ''} {q.description or ''}"
    b = pay.bounds(detail)
    if not b:
        return Constraint(reason="Unapproved salary currency, period or kind of pay")
    lo, hi, period = b
    values = q.options or []
    if re.search(r"\bcurrency\b", q.label, re.I) and not q.kind in {"number", "textarea"}:
        pattern = rf"\b(?:{pay.currency}|{_CURRENCY_NAMES.get(pay.currency, pay.currency)})\b"
        good = [o for o in values if re.search(pattern, o, re.I) or markets._ccy(o) == pay.currency]
        val = good[0] if len(good) == 1 else pay.currency if not values else None
    elif re.search(r"\b(?:period|frequency|interval|basis)\b", q.label, re.I):
        good = [o for o in values if markets._unit(o, "") == period]
        val = good[0] if len(good) == 1 else period if not values else None
    elif values:
        # Do not choose a band whose lower end falls below the saved floor.
        good = []
        for o in values:
            amounts = [
                int(re.sub(r"\D", "", v)) * (1000 if v.lower().endswith("k") else 1)
                for v in re.findall(r"\d+(?:[ ,\.]\d{3})*[kK]?", o)
            ]
            if not amounts or not pay.bounds("salary " + o) or markets._unit(o, period) != period:
                continue
            if re.search(r"\b(?:less|under|below|up to)\b|<", o, re.I):
                continue
            if min(amounts) >= lo and (hi is None or max(amounts) <= hi):
                good.append((amounts[0], o))
        val = min(good)[1] if good else None
    else:
        val = str(lo)
    if not val:
        return Constraint(reason="No approved salary option in this currency and period")
    return Constraint("answer_bank:salary_expectation", val)


def _home_region(answers):
    city, country = answers.get("city", ""), answers.get("country", "")
    region = answers.get("region") or answers.get("state") or answers.get("province")
    if not region:
        parts = [v.strip() for v in answers.get("address", "").split(",")]
        for left, right in zip(parts, parts[1:]):
            if city and _norm(left) == _norm(city) and _norm(right) != _norm(country):
                region = re.split(r"\s*[-–]?\s*\d", right)[0].strip()
                break
    return region if region and re.fullmatch(r"[^\W\d_][^\d,;@/]{0,59}", region) else ""


def home_option(choices, answers):
    """Return a unique exact city, region and country match without accepting a prefix or suburb."""
    city, country = _norm(answers.get("city")), _norm(answers.get("country"))
    if not city or not country:
        return ""
    region = _norm(_home_region(answers))
    countries = {country}
    if country == "india":
        countries.add("ind")
    matches = []
    for text in choices:
        parts = [_norm(v) for v in text.split(",")]
        if parts[0] != city:
            continue
        if (
            len(parts) == 3
            and region
            and parts[1] == region
            and (parts[2] in countries or (country == "india" and parts[2] == "in"))
        ):
            matches.append((3, text))
        elif len(parts) == 2 and parts[1] in countries:
            matches.append((2, text))
        elif len(parts) == 1 and len(choices) == 1:
            matches.append((1, text))
    if not matches:
        return ""
    best = max(score for score, _ in matches)
    exact = [value for score, value in matches if score == best]
    return exact[0] if len(exact) == 1 else ""


def observed_constraint(q, ctx, current, choices):
    """Check live evidence before offering the model a reference to a saved fact."""
    hint = constraint(q, ctx)
    if city_picker(q) and hint.source == "answer_bank:city":
        if choices:
            option = home_option(choices, ctx.answers)
            if option:
                return Constraint(hint.source, option)
        elif current:
            option = home_option([current], ctx.answers)
            if option:
                return Constraint(hint.source, option)
    # Only recognise an existing personal link that matches the approved HTTPS URL, including path case.
    if (
        q.kind in ("url", "text")
        and _norm(q.label) in {"other website", "other website url"}
        and not hint.source
        and hint.reason in ("", "no separate answer saved", "An explicit saved fact is required")
        and not hint.evidence
        and not guard._OTHER_PERSON.search(q.section + " " + q.description)
    ):
        portfolio = str(ctx.answers.get("portfolio") or "").strip()
        if portfolio.startswith("https://") and portfolio.rstrip("/") == current.strip().rstrip("/"):
            return Constraint("answer_bank:portfolio", portfolio)
        return Constraint(reason="No matching approved prefilled portfolio")
    return hint


def constraint(q, ctx):
    label = q.label
    if q.kind == "password" or q.autocomplete == "one-time-code" or OTP.search(label):
        return Constraint(reason="Dedicated authentication action only")
    if label.lower() == "message to the hiring team" and ctx.letter_body:
        return Constraint("generated:cover_letter", ctx.letter_body)
    if re.fullmatch(r"(?:your )?(?:facebook|x \(fka twitter\)|twitter|instagram)(?: profile)?", label, re.I):
        return Constraint(reason="No approved social profile")
    reviewed = getattr(ctx, "verified_questions", {}).get(label)
    if reviewed:
        if q.kind == "checkbox" and reviewed != "Yes":
            return Constraint(reason="Applicant left this declaration unchecked")
        return Constraint("reviewed:answer", reviewed)
    detail = f"{label} {q.description or ''}"
    if re.search(
        r"\b(?:certify|attest|i declare|i have read|i.ve read|read and (?:agree|underst\w*)|acknowledge (?:that )?(?:i|having)|by (?:checking|submitting|ticking))\b",
        detail,
        re.I,
    ):
        return Constraint(reason="No applicant approval for this declaration")
    if re.search(
        r"\b(?:right|permission|authori[sz]ation) to (?:live|reside)|legal residen|residence rights|residency rights|pubblica amministrazione|government official|public office|pronouns?\b",
        label,
        re.I,
    ):
        return Constraint(reason="No explicit answer for this personal question")
    if (
        "home_country" in markets.confirmed_facts(ctx.answers)
        and re.search(
            r"\b(?:where (?:do you (?:currently )?live|are you (?:currently )?(?:located|based))|are you (?:currently )?(?:living|based|located) in|do you currently (?:live|reside) in)\b",
            label,
            re.I,
        )
        and q.kind in ("radio", "buttons", "select", "combobox")
        and not WORK.search(label)
    ):
        return Constraint(evidence=("home_country",))
    if sources := markets.status_sources(label, ctx.answers):
        if q.kind in ("text", "select", "radio", "buttons", "combobox", "textarea"):
            return Constraint(evidence=tuple(sorted(sources)))
        return Constraint(reason="An explicit declaration is required")
    if re.search(
        r"\b(?:dual[ -]citizen\w*|permanent residen\w*|green card|protected individual|export[ -]control|u\.?s\.? person|asylee|refugee)\b",
        label,
        re.I,
    ):
        return Constraint(reason="No confirmed answer for this status question")
    if (
        re.search(
            r"\b(?:how (?:did you|have you) (?:first )?(?:hear|learn|find)|where did you (?:hear|find))\b",
            label,
            re.I,
        )
        and q.kind == "combobox"
        and not q.options
    ):
        if not ctx.answers.get("heard_about"):
            return Constraint(reason="No approved application source")
        return Constraint()
    if (
        _norm(label) in {"address", "location", "current address"}
        and q.kind == "text"
        and re.search(
            r"\bcity\b.{0,24}\b(?:state|region|province)\b.{0,24}\bcountry\b", q.description or "", re.I
        )
        and not re.search(r"\b(?:street|postal|full address|house number)\b", detail, re.I)
    ):
        # For a location summary, don't disclose the house number, street or postal code.
        a = ctx.answers
        city, country = a.get("city", "").strip(), a.get("country", "").strip()
        region = _home_region(a)
        if not (city and country and region):
            return Constraint(reason="Missing verified city, region or country")
        return Constraint("answer_bank:city+region+country", ", ".join((city, region, country)))
    if guard.office_schedule(label) and q.kind in ("radio", "buttons", "select", "combobox"):
        if "office_attendance" in markets.confirmed_facts(ctx.answers):
            return Constraint(evidence=("office_attendance",))
        return Constraint(reason="No confirmed attendance preference for this destination")
    if markets.is_salary(label):
        return _salary(q, ctx)
    if re.search(
        r"\b(?:visa|work permit|work authori[sz]ation|visto|permesso di lavoro|permis de travail|arbeitserlaubnis|permiso de trabajo)\b",
        label,
        re.I,
    ) and re.search(
        r"\b(?:if (?:so|yes|no|you)|se s[iì]|se no|si oui|si s[ií]|falls ja|wenn ja|what type|which visa|che tipo|quel type|qu[eé] tipo)\b",
        label,
        re.I,
    ):
        return Constraint(reason="A conditional permit question needs a confirmed permit type")
    if work := markets.work_answer(label, ctx.answers):
        key, value = work
        if q.kind == "checkbox" and len(q.options) <= 1:
            if value == "No" and q.required:
                return Constraint(reason="Required declaration conflicts with work permission")
        elif q.options:
            choice = guard.best_option(q.options, value)
            if not choice:
                return Constraint(reason="No unambiguous listed work-authorisation choice")
            value = choice
        return Constraint("profile:" + key, value)
    if WORK.search(label) or markets._WORK.search(label):
        if (
            ctx.country_code != "GB"
            or re.search(r"citizen|security clearance|permit type", label, re.I)
            or ctx.answers.get("_authorised_only_in")
        ):
            return Constraint(reason="Cannot infer visa details or an ambiguous declaration")
    if _PREFERENCE.search(label) and re.search(
        r"\b(?:prefer\w*|apply(?:ing)? (?:to|for)|desired|work location|job location|work country|which office|choose (?:your|a) location)\b",
        label,
        re.I,
    ):
        picks = [o for o in q.options if markets.countries(o) == {ctx.country_code}]
        if len(picks) > 1:
            picks = [o for o in picks if _norm(o) in _norm(ctx.job["location"])]
        if len(picks) == 1:
            return Constraint("job:destination", picks[0])
        if not q.options and "country" in label.lower():
            return Constraint("job:destination", markets.NAMES.get(ctx.country_code, ""))
        if not q.options and ctx.job.get("location"):
            return Constraint("job:destination", ctx.job["location"])
        return Constraint(reason="No unambiguous posting location listed")
    rule = _rule_answer(q, ctx)
    if rule:
        if rule.source == "skip" or rule.needs_human:
            return Constraint(reason=rule.note or "No approved fact")
        return Constraint(rule.source, rule.value)
    if (
        q.kind in ("file", "email", "tel", "url", "date", "month")
        or _SENSITIVE.search(label)
        or WORK.search(label)
    ):
        return Constraint(reason="An explicit saved fact is required")
    if not label or q.kind == "checkbox" and len(q.options) <= 1:
        return Constraint(reason="No approved answer for this declaration")
    return Constraint()


def answer(q, ctx, decision, hint):
    if hint.reason:
        raise Rejected(hint.reason)
    source = decision.get("source")
    value = decision.get("value")
    if source and value is not None:
        raise Rejected("Request one answer source or one value")
    if hint.source:
        if source == hint.source and value is None:
            value = hint.value
        elif source or hint.source.startswith("file:") or value != hint.value:
            raise Rejected("Use the exact source shown for this field")
    elif source:
        raise Rejected("This field has no such source")
    if not isinstance(value, (str, list)) or not value or (isinstance(value, str) and not value.strip()):
        raise Rejected("No answer provided")
    if not hint.source:
        if re.search(
            r"\b(?:how (?:did you|have you) (?:first )?(?:hear|learn|find)|where did you (?:hear|find))\b",
            q.label,
            re.I,
        ):
            employer = re.escape(ctx.job["company_name"].strip())
            if not isinstance(value, str) or not re.fullmatch(
                rf"(?:online search|search engine|(?:other )?job boards?|(?:company|{employer})(?:'s)? (?:site|website|careers(?: page| site)?)|careers? (?:site|page|website)|google search)",
                value.strip(),
                re.I,
            ):
                raise Rejected("Only the approved search, job board or employer website is supported")
        pieces = value if isinstance(value, list) else [value]
        if any(
            not isinstance(v, str)
            or not v.strip()
            or len(v) > 3000
            or re.search(
                r"\[[a-z_]+\]|[<>{}]|https?://|www\.|@|/Users/|\b(?:password|security code|bank account|social security number)\b",
                v,
                re.I,
            )
            for v in pieces
        ):
            raise Rejected("Use a supported answer without placeholders, personal links or secrets")
        if q.kind == "number" and (
            not str(value).isdigit()
            or not re.search(
                rf"(?<!\d){re.escape(str(value))}(?!\d)", ctx.cv_text + " " + ctx.answer_bank_text
            )
        ):
            raise Rejected("This numeric fact is absent from the CV and Answer Bank")
    if isinstance(value, list) and q.kind not in ("checkbox", "chips", "combobox"):
        raise Rejected("This control accepts one value")
    if q.options and not q.many_options and q.kind in {"select", "radio", "buttons", "checkbox", "combobox"}:
        requested = value if isinstance(value, list) else [value]
        if not (q.kind == "checkbox" and len(q.options) == 1 and value in ("Yes", "No")) and any(
            not isinstance(v, str) or v not in q.options for v in requested
        ):
            raise Rejected("Select an exact visible option")
    a = Answer(q.qid, q.label, value, hint.source or "gemini")
    if not filling.validate(q, a, ctx) or a.value != value:
        raise Rejected("The proposed value conflicts with the Answer Bank")
    return a
