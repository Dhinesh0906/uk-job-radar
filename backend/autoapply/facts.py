"""Map common job form controls to saved facts before asking a language model.

The return value is (value, provenance, reason). None is reserved for open questions.
An explicit empty answer is a decision to leave the control alone.
"""

from __future__ import annotations

import calendar
import re
from datetime import date
from pathlib import Path

from backend.autoapply import guard
from backend.autoapply.form import Question, _best_match, _norm


def document_key(q: Question) -> str:
    """A real, local label beats a heading left over from the previous upload."""
    own = re.sub(r"[_./-]", " ", f"{q.label} {q.elementId} {q.name}").lower()
    for text in (own, q.context.lower(), q.section.lower()):
        if re.search(
            r"autofill|easy apply|auto.?complete your application|import (?:your )?resume|parse resume", text
        ):
            return ""
        if re.search(
            r"profile (?:image|photo|picture)|avatar|headshot|passport|proof of|letter of recommendation|additional files|certificate of|work sample",
            text,
        ):
            return ""
        if re.search(r"cover (?:letter|note)|coverletter|motivation letter", text):
            return "cover_letter"
        if re.search(r"transcript|mark ?sheet|academic record", text):
            return "transcript"
        if re.search(r"\b(?:resume|résumé|cv|curriculum vitae)\b", text):
            return "cv"
    return ""


def _option(q: Question, literal: str):
    if not q.options or (q.kind == "combobox" and q.many_options):
        return literal
    if len(q.options) == 1 and q.kind == "checkbox":
        return q.options[0] if guard._polarity(literal) == "yes" else None
    index = _best_match(q.options, literal)
    if index is not None:
        return q.options[index]
    return guard.best_option(q.options, literal)


def _date(raw: str, q: Question, *, availability=False) -> str:
    """Month and year are enough for month boxes. Never fabricate a day for an academic date."""
    if not raw:
        return ""
    m = re.search(r"\b(?:(\d{1,2})(?:st|nd|rd|th)?\s+)?([a-z]{3,9})\s+(19\d{2}|20\d{2})\b", raw, re.I)
    iso = re.fullmatch(r"(\d{4})-(\d{2})(?:-(\d{2}))?", raw.strip())
    if iso:
        year, month, day = int(iso[1]), int(iso[2]), int(iso[3] or 0)
    elif m and m[2].title()[:3] in calendar.month_abbr:
        year, month, day = int(m[3]), list(calendar.month_abbr).index(m[2].title()[:3]), int(m[1] or 0)
    else:
        return raw if q.kind == "text" and not q.placeholder else ""
    if not 1 <= month <= 12:
        return ""
    label, mask = _norm(q.label), _norm(q.placeholder)
    if "year" in label and "month" not in label or mask == "yyyy":
        return str(year)
    if "month" in label and "year" not in label or mask == "mm":
        name = calendar.month_name[month]
        return next(
            (s for s in q.options if _norm(s) in (name.lower(), name[:3].lower(), str(month), f"{month:02}")),
            f"{month:02}" if mask == "mm" or q.kind == "number" else name,
        )
    if re.fullmatch(r"(?:year of graduation|graduation year|graduation year \(yyyy\))", label) and q.kind in {
        "text",
        "textarea",
        "number",
    }:
        return str(year)
    if q.kind == "month":
        return f"{year:04}-{month:02}"
    if q.kind == "date" or re.fullmatch(r"(?:dd|mm|yyyy)([/.-])(?:dd|mm|yyyy)(?:\1(?:dd|mm|yyyy))?", mask):
        # An availability month does not establish the exact day a candidate can start.
        if not day and (q.kind == "date" or "dd" in mask):
            return ""
        try:
            dt = date(year, month, day or 1)
        except ValueError:
            return ""
        return (
            dt.isoformat()
            if q.kind == "date"
            else dt.strftime(mask.replace("dd", "%d").replace("mm", "%m").replace("yyyy", "%Y"))
        )
    return raw


def languages(a: dict) -> list[tuple[str, str]]:
    pairs = []
    for item in re.split(r"[;\n]", a.get("languages", "")):
        parts = re.split(r"\s*(?:—|–| - |:)\s*", item.strip(), maxsplit=1)
        if len(parts) == 2 and all(parts):
            pairs.append((parts[0], parts[1]))
    return pairs


def language_choice(a: dict, options: list[str]) -> tuple[str, str] | None:
    """Use an explicitly stated proficiency, e.g. native. Don't assign a guessed CEFR level."""
    for name, level in languages(a):
        known = [x.strip(" .)") for x in re.split(r"[(,/]", _norm(level))]
        for option in options:
            if _norm(option) in known or (_norm(option).startswith("native ") and "native" in known):
                return name, option
    return None


def lookup(q: Question, ctx):
    a = ctx.answers
    label = _norm(q.label).replace("’", "'")
    choice = q.kind in ("select", "radio", "combobox", "buttons", "checkbox")
    text = q.kind in ("text", "email", "tel", "url", "textarea", "richtext")

    def skip(reason):
        return "", "skip", reason

    def answer(key, value=None):
        v = a.get(key, "") if value is None else value
        if v in ("", None, []):
            return skip(f"missing or incompatible answer for {key}")
        if choice and not isinstance(v, list):
            v = _option(q, str(v))
            if not v:
                return skip(f"no matching {key} option")
        return v, "answer_bank:" + key, ""

    if (
        q.kind in ("textarea", "richtext")
        and re.fullmatch(r"(?:your )?cover(?:ing)? letter(?: text)?", label)
        and getattr(ctx, "letter_body", "")
    ):
        return ctx.letter_body, "generated:cover_letter", "same text as the job-specific letter"
    if q.kind == "file":
        key = document_key(q)
        if not key:
            return skip("no matching document for this upload")
        path = {
            "cv": ctx.cv_path,
            "cover_letter": ctx.cover_letter_path,
            "transcript": a.get("transcript"),
        }.get(key)
        return (path, "file:" + key, "") if path and Path(path).is_file() else skip(f"{key} unavailable")
    if q.kind == "password" or re.search(
        r"\b(passcode|pass ?word|security code|verification code|one.time code|otp|recruitment code)\b", label
    ):
        return skip("authentication control")
    if not label or guard._OTHER_PERSON.search(label) or guard._OTHER_PERSON.search(q.section):
        return skip("no authorised answer for an unnamed or third-party field")
    if re.search(
        r"\b(sms|newsletter|text messages?|marketing (?:communications|email)|email alerts?|subscribe)\b",
        label,
    ):
        return skip("no permission to opt into optional messages")
    if re.search(
        r"\b(?:referral|referr?ed by|referring employee|employee id|referred you)\b", label
    ) and not label.startswith("how "):
        return skip("no referral details")
    if re.search(
        r"\b(?:how did you (?:first )?(?:hear|find|learn|come across|discover)|where did you (?:hear|find|learn)|how (?:have|do) you (?:hear|find))\b",
        label,
    ) or label in ("source", "referral source", "how did you find us?"):
        if not a.get("heard_about"):
            return skip("missing source preference")
        if not choice:
            return answer("heard_about", a["heard_about"].split(" (")[0].split(".")[0])
        for pat in (
            r"\b(?:online|internet|web|google) search|\bsearch engine",
            r"\bjob boards?\b",
            r"\b(?:company|careers?) (?:site|page|website)\b",
        ):
            hit = next(
                (
                    o
                    for o in q.options
                    if re.search(pat, o, re.I)
                    and not re.search(r"linkedin|referral|event|friend|employee", o, re.I)
                ),
                None,
            )
            if hit:
                return answer("heard_about", hit)
        if q.options and not q.many_options:
            return skip("no supported source channel")
        return None
    for k, v in a.items():
        if k.startswith("custom:") and _norm(k[7:]).strip(" ?*:") == label.strip(" ?*:"):
            return answer(k, v)
    if choice and re.search(r"\b(?:location|locations|office|offices|cities|countries|regions)\b", label):
        if re.search(
            r"closest|nearest|where (?:do you (?:live|reside)|are you (?:located|based))|current (?:location|city|address)",
            label,
        ):
            # A preference to relocate is not a statement of current residence.
            for saved in ("city", "country"):
                home = a.get(saved, "")
                if home and _best_match(q.options, home) is not None:
                    return answer(saved, home)
            if q.options and not q.many_options:
                return skip("none of the offices matches the saved home location")
        elif (
            re.search(
                r"prefer|interested|would you (?:like|consider)|willing|open to|apply(?:ing)? (?:to|for)|want to|relocate",
                label,
            )
            and not re.search(
                r"eligible|right to work|already|currently|without|residen|citizen|permit", label
            )
            and re.search(r"\b(?:uk|united kingdom)\b", a.get("preferred_locations", ""), re.I)
        ):
            uk = [
                v
                for v in q.options
                if re.search(
                    r"\b(?:UK|United Kingdom|Great Britain|England|Scotland|Wales|Northern Ireland|London|Edinburgh|Manchester)\b",
                    v,
                    re.I,
                )
                and not re.search(r"\b(?:Canada|Ontario|USA|US|not|outside|excluding)\b", v, re.I)
            ]
            if len(uk) == 1 or (uk and q.kind == "checkbox" and re.search("select all|multiple", label)):
                return answer("preferred_locations", uk if q.kind == "checkbox" else uk[0])
    if q.kind == "checkbox" and len(q.options) == 1:

        def consent(key):
            if not q.required and guard._polarity(a.get(key, "")) == "no":
                return "No", "answer_bank:" + key, "saved preference to leave unchecked"
            return answer(key)

        if re.search(
            r"talent pool|future (?:job |employment )?opportunities|future (?:roles|positions|vacancies)",
            label,
        ):
            return consent("consent_talent_pool")
        if re.search(
            r"privacy (?:notice|statement|policy|policies)|personal (?:information|data)|data processing|data protection",
            label,
        ) and not re.search(
            r"certify|declar|attest|legally|terms (?:of|and)|background check|verify|accuracy|accurate", label
        ):
            return consent("consent_data_processing")
        return skip("no explicit permission for this declaration")
    if re.search(r"\b(?:consent|agree|acknowledge)\b", label) and re.search(
        r"\b(?:terms|marketing|transfer|declaration|certify|background check)\b", label
    ):
        return skip("no explicit permission for this declaration")
    if label in ("subject", "application subject", "email subject") and text:
        return answer("role", ctx.job.get("title", ""))
    if choice and re.fullmatch(
        r"(?:(?:website|careers?|page|job|vacant|open|available|desired|applying for|select|the) )*(?:job|role|vacancy|position)(?: (?:applying|applied) for)?\??",
        label,
    ):
        title = ctx.job.get("title", "")
        if q.options:
            exact = [v for v in q.options if _norm(v) == _norm(title)]
            if len(exact) != 1:
                return skip("no exact match for the selected vacancy")
            return answer("role", exact[0])
        return answer("role", title)
    if n := guard.numbered_link(label):
        return answer(f"_link_{n}", guard._expected(f"_link_{n}", a))
    if q.kind == "chips" and "skills" in label:
        source = re.search(r"YES skills .{0,15}from CVs:\s*([^\n.]+)", a.get("anything_else", ""), re.I)
        if source:
            skills = [s.strip() for s in source[1].split(",") if s.strip() and len(s.strip()) < 36]
            return answer("skills", skills[:8])
    if choice and any(re.search(r"\b[A-C][12]\b", option, re.I) for option in q.options):
        # A qualitative description such as "fluent" alone does not attest a CEFR band.
        if re.search(r"\b(?:language|proficiency|level|fluency)\b", label):
            levels = [
                level
                for name, level in languages(a)
                if re.search(r"\b" + re.escape(_norm(name)) + r"\b", label)
            ]
            codes = re.findall(r"\b[A-C][12]\b", levels[0].upper()) if len(levels) == 1 else []
            matches = [
                o
                for o in q.options
                if len(codes) == 1 and codes[0] in re.findall(r"\b[A-C][12]\b", o.upper())
            ]
            if len(matches) == 1:
                return answer("languages", matches[0])
            return skip("no explicit saved proficiency for this language and scale")
    if label in ("language", "proficiency", "language proficiency") and getattr(ctx, "language_entry", None):
        return answer("languages", ctx.language_entry[int(label != "language")])
    if re.fullmatch(r"(?:spoken )?languages?(?: spoken)?", label) and text:
        return answer("languages")
    if text and re.fullmatch(
        r"(?:please (?:enter|list|provide) )?(?:your )?(?:legal )?first(?: name)? (?:and|&) last names?",
        label,
    ):
        return answer("first_name+last_name", guard._expected("_full_name", a))
    if label in ("preferred name", "preferred first name", "known as"):
        return answer("preferred_name")
    if label in ("first name", "forename", "given name", "given names", "legal first name"):
        return answer("first_name")
    if label in ("surname", "last name", "family name", "legal last name"):
        return answer("last_name")
    if label in (
        "name",
        "full name",
        "your name",
        "legal name",
        "your full name",
        "candidate name",
        "full legal name",
    ):
        return answer("first_name+last_name", guard._expected("_full_name", a))
    if text and re.fullmatch(
        r"(?:current |primary |personal )?(?:city|city/town|town|town/city|town or city|city of residence|home city)",
        label,
    ):
        return answer("city")
    if label in (
        "your location (city, country)",
        "location (city, country)",
        "current location (city, country)",
        "current city and country",
        "city, country",
        "city and country",
    ) or (text and re.fullmatch(r"where are you (?:currently )?(?:located|based)\??", label)):
        if q.kind == "combobox":
            return answer("city")
        if text and a.get("city") and a.get("country"):
            return answer("city+country", a["city"] + ", " + a["country"])
    if label in (
        "city",
        "location",
        "location (city)",
        "current location",
        "city, state",
        "city / town",
        "where are you based?",
        "city of residence",
    ):
        if choice or "city" in label:
            return answer("city")
        return answer("city+country", ", ".join(v for v in (a.get("city"), a.get("country")) if v))
    if label in (
        "country/region",
        "country of residence",
        "country",
        "country or region",
        "country of current residence",
    ):
        return answer("country")
    if label in (
        "address",
        "address line 1",
        "street address",
        "postal address",
        "home address",
        "full address",
        "address 1",
    ):
        return answer("address")
    if label in (
        "address line 2",
        "address 2",
        "middle name",
        "middle names",
        "fax",
        "twitter url",
        "other website",
    ):
        return skip("no separate answer saved")
    if label in ("county", "state", "province", "state / province", "state/province", "region"):
        for key in ("state", "province", "county", "region"):
            if a.get(key):
                return answer(key)
        # A province may be present in a saved full postal address.
        region = a.get("address", "").split(",")[-1].strip()
        if (
            region
            and region != a.get("address")
            and region not in (a.get("city"), a.get("country"))
            and not re.search(r"\d", region)
        ):
            return answer("address", region)
        return skip("no province or region in address")
    if text and re.fullmatch(
        r"(?:personal |your )?(?:website(?:,? blog)?(?: or (?:portfolio|gh))?|portfolio(?: url| link| website)?|website url|portfolio/website)",
        label,
    ):
        return answer("portfolio")
    if label in ("current company", "company name (current)", "current employer", "most recent employer"):
        return answer("current_employer")
    if label in ("current role", "current job title", "current title"):
        return answer("current_title")
    if "notice period" in label and not choice:
        value = a.get("notice_period", "")
        if q.kind == "number" or re.search(r"\b(?:in|of) (?:days|weeks|months)\b", label):
            if re.match(r"^(?:no(?:ne)?|0)\b", value, re.I):
                return answer("notice_period", "0")
            if not value.isdigit():
                return skip("no numeric notice period saved in these units")
        return answer("notice_period")
    if re.fullmatch(
        r"(?:do you have (?:a |an )?)?(?:current )?(?:uk )?(?:visa|immigration) status\??", label
    ):
        return answer("current_visa")
    if re.fullmatch(
        r"(?:what (?:kind|type) of )?visa (?:type )?(?:(?:do|will|would) you )?(?:need|require|needed|required)\??",
        label,
    ):
        return answer("visa_type_needed")
    if (
        re.search(r"\byears?\b", label)
        and re.search(r"\bexperience\b", label)
        and not re.search(r"describe|tell us|explain|minimum|at least|more than|do you have \d", label)
    ):
        spec = a.get("years_experience", "")
        paid = re.search(r"\b(?:paid|commercial|professional|industry|employment)\b", label)
        n = None
        if paid and (
            re.match(r"^0\b", spec)
            or re.search(r"(?:professional|paid|commercial).{0,110}:\s*0\b", spec, re.I)
        ):
            n = 0
        elif (
            not paid
            and re.search(r"\b(?:software (?:engineering|development)|engineering)\b", label)
            and re.search(r"\bchoose 1\b", spec, re.I)
            and not re.search(
                r"\b(?:in|with|using) (?:python|java|go|react|c\+\+|node|sql|aws|swift)\b", label
            )
        ):
            n = 1
        if n is not None:
            if not choice or not q.options:
                return answer("years_experience", str(n))
            for pattern in (
                rf"^{n}(?:\.0)?(?: years?)?$",
                r"^no (?:prior |professional )?experience$" if not n else r"^1\s*[-–]\s*2(?: years?)?$",
                r"^0\s*[-–]\s*(?:1|2)(?: years?)?$",
            ):
                v = next((o for o in q.options if re.fullmatch(pattern, o.strip(), re.I)), None)
                if v:
                    return answer("years_experience", v)
            return skip("no range includes the recorded experience")
    if re.search(
        r"\b(?:salary (?:currency|denomination)|currency of (?:your )?(?:salary|compensation))\b", label
    ) and not re.search(r"current|previous|last|base", label):
        if "£" in a.get("salary_expectation", "") or "GBP" in a.get("salary_expectation", ""):
            return answer(
                "salary_expectation",
                next(
                    (
                        o
                        for o in q.options
                        if re.search(r"\bGBP\b|pound sterling|british pound|united kingdom pound", o, re.I)
                    ),
                    "GBP",
                ),
            )
    if label == "salary period":
        return answer(
            "salary_expectation", next((o for o in q.options if re.match("annual|year", o, re.I)), "Yearly")
        )
    if (
        re.search(r"\b(salary|compensation|desired pay|pay expectations?)\b", label)
        and re.search(r"expect|desired|minimum|seeking|target|looking for", label)
        and not re.search(r"hour|month|per day|current|previous|usd|eur|equity|bonus|benefit", label)
    ):
        amount = re.search(r"\d[\d,]*", a.get("salary_expectation", ""))
        if amount and not choice:
            return answer("salary_expectation", amount[0].replace(",", ""))
    if re.search(
        r"^(?:available (?:from|date)|date available|earliest (?:possible )?start(?: date)?|when (?:could|can) you start\??|availability date)$",
        label,
    ):
        return answer("earliest_start", _date(a.get("earliest_start", ""), q, availability=True))
    if text and re.fullmatch(
        r"(?:what|which) (?:university|college|college/university|university/college) (?:did you attend|do you attend|are you attending)\??",
        label,
    ):
        return answer("university")
    if re.search(r"\b(?:school|university|college|institution)(?: name)?$", label) and not re.search(
        r"high school|secondary|primary|which type|country", label
    ):
        return answer("university")
    if label in (
        "major",
        "field of study",
        "degree subject",
        "discipline",
        "degree discipline",
        "degree title / subject",
    ):
        return answer("field_of_study")
    if re.search(
        r"\b(?:uk (?:degree )?classification|degree classification|uk degree equivalent|uk equivalent grade)\b",
        label,
    ):
        return answer("uk_grade_equivalent")
    if label in ("degree", "degree title", "qualification", "degree type", "degree name") and not choice:
        return answer("degree")
    if re.search(
        r"\bgraduation (?:date|year|month)|(?:month|year) of graduation|when (?:will|do|did) you graduate",
        label,
    ):
        return answer("graduation_date", _date(a.get("graduation_date", ""), q))
    if re.search(
        r"\b(?:education|school|university|degree|college|academic)\b", q.section, re.I
    ) and re.fullmatch(r"(start|end|from|to)(?: date| year| month)?", label):
        k = "education_start" if label.startswith(("start", "from")) else "graduation_date"
        return answer(k, _date(a.get(k, ""), q))
    if re.fullmatch(r"(?:are you |would you be )?(?:willing|open) to travel(?: for work)?\??", label):
        return answer("willing_to_travel")
    if re.match(r"(?:are you |would you be )?(?:willing|open) to relocate\b", label) and not re.search(
        r"\b(?:cost|assistance|without|before|by)\b", label
    ):
        return answer("willing_to_relocate")
    rule = guard.personal_rule(q.label, q.kind)
    if rule:
        k, mode = rule
        if mode == "skip":
            return skip("AI-use question requires personal review")
        v = guard._expected(k, a)
        if mode == "country_code":
            if q.kind == "combobox" and q.many_options:
                return answer(k, v)
            return answer(k, next((o for o in q.options if guard._is_india_code(o)), v) if v == "+91" else v)
        if mode == "choice" and q.options and not guard.best_option(q.options, v) and not q.many_options:
            return skip(f"no unambiguous option for {k}")
        return answer(k, v)
    if q.kind == "email" and label in ("e-mail", "email", "email address", "your email address"):
        return answer("email")
    if q.kind in ("date", "month") or re.search(
        r"birth|national insurance|passport number|ssn|ucas points|driving licen[cs]e|medical condition|government id",
        label,
    ):
        return skip("no exact personal fact recorded for this control")
    return None
