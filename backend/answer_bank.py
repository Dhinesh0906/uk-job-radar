"""Answer bank: the facts and standard answers the auto-apply bot fills application forms from.

The question catalogue lives here (one source of truth for the page and the bot); answers are
stored in SQLite so they survive restarts and the bot can read them without the UI.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel

from backend.config import ROOT_DIR
from backend.db import db_session, utcnow_iso

FILE_ANSWERS = {
    "resume_applied_ai": "Dhinesh-Kumar-B-Resume.pdf",
    "resume_backend": "Dhinesh-Kumar-B-Resume-2.pdf",
    "cover_letter_template": "cover Letter.pdf",
    "transcript": "Sem.pdf",
}

# (section, [(key, label, kind, default, help)]) — kind: text | textarea | select:<a>|<b>|... | date | file
QUESTION_SECTIONS: list[tuple[str, list[tuple[str, str, str, str, str]]]] = [
    ("Personal details", [
        ("first_name", "First name", "text", "Dhinesh Kumar", ""),
        ("last_name", "Last name", "text", "B", "Forms that split names put this in 'Last name'."),
        ("preferred_name", "Preferred name", "text", "Dhinesh", ""),
        ("email", "Email", "text", "", ""),
        ("phone", "Phone (with country code)", "text", "", "e.g. +91 9XXXXXXXXX"),
        ("city", "Current city", "text", "Chennai", ""),
        ("country", "Current country", "text", "India", ""),
        ("address", "Full postal address", "textarea", "", "Some forms (esp. grad schemes) insist on it."),
        ("postcode", "Postcode / PIN", "text", "", ""),
        ("nationality", "Nationality / citizenship", "text", "Indian", ""),
        ("languages", "Languages spoken (with level)", "text", "English — fluent (professional working proficiency); Tamil — native; Hindi — conversational", "Use these levels when a form asks for languages."),
        ("linkedin", "LinkedIn URL", "text", "", ""),
        ("github", "GitHub URL", "text", "https://github.com/Dhinesh0906", ""),
        ("portfolio", "Portfolio / website URL", "text", "https://github.com/Dhinesh0906/Project-Portfolio", ""),
    ]),
    ("Education", [
        ("university", "University / college", "text", "Panimalar Engineering College (Anna University)", ""),
        ("degree", "Degree", "text", "Bachelor of Engineering (B.E.)", ""),
        ("field_of_study", "Field of study", "text", "Computer Science and Engineering", ""),
        ("education_start", "Start date", "text", "September 2023", ""),
        ("graduation_date", "Graduation date", "text", "May 2027", ""),
        ("grade", "Current grade / CGPA", "text", "7.81/10 (First Class)", ""),
        ("uk_grade_equivalent", "UK grade equivalent if asked (e.g. 2:1)", "select:2:1|First|2:2|Prefer to give CGPA only", "Prefer to give CGPA only", "Only pick a UK grade you can justify if asked."),
        ("grade_12", "Class 12 / A-level equivalent result", "text", "", "Many UK grad schemes ask for this or UCAS points."),
        ("grade_10", "Class 10 / GCSE equivalent result", "text", "", ""),
    ]),
    ("Right to work & visa", [
        ("uk_right_to_work", "Do you currently have the right to work in the UK?", "select:No|Yes", "No", "Must be truthful — false answers can void an offer."),
        ("needs_sponsorship", "Will you now or in future require visa sponsorship?", "select:Yes|No", "Yes", ""),
        ("visa_type_needed", "Visa route you'd need", "text", "Skilled Worker visa", ""),
        ("current_visa", "Current UK visa / immigration status", "text", "None (living in India)", ""),
        ("willing_to_relocate", "Willing to relocate to the UK?", "select:Yes|No", "Yes", ""),
        ("earliest_start", "Earliest start date", "text", "After graduation — June 2027", ""),
        ("notice_period", "Notice period", "text", "Available from May 2027, after graduation", ""),
        ("in_person_interview", "Can you attend in-person interviews / assessment centres in the UK?", "select:Only online|Yes, at my own cost|Yes, if travel is supported", "Only online", ""),
        ("criminal_convictions", "Any unspent criminal convictions?", "select:No|Yes", "No", ""),
        ("pending_prosecutions", "Any pending prosecutions?", "select:No|Yes", "No", "No pending prosecutions (confirmed by the candidate)."),
        ("used_ai_tools", "Have you used AI tools in this application?", "select: NO", "Skip", "no the bot selects no"),
        ("security_clearance", "Hold UK security clearance?", "select:No|Yes", "No", ""),
        ("years_in_uk", "Years lived in the UK", "text", "0", "Clearance-type questions ask this."),
    ]),
    ("Job preferences", [
        ("salary_by_country", "Expected salary by job country", "textarea", """UK: £35,000–£40,000 (visa minimum £33,400 new entrant)
Ireland: €42,000–€48,000 (Critical Skills minimum €40,904)
Germany: €48,000–€55,000 (EU Blue Card minimum €45,934 for IT/recent graduates)
Netherlands: €4,400+ per month, about €53,000/year (HSM minimum €4,357/month under 30)
France: €45,000–€60,000 (Talent Passport/Blue Card minimum about €59,373; junior market about €35,000)
Spain: €41,500–€45,000 (Blue Card/highly-qualified minimum €41,356)
Italy: €32,000–€38,000
Portugal: €28,000–€35,000
Poland: PLN 95,000–110,000
Sweden: SEK 53,625+ per month (Blue Card minimum)
Denmark / Finland / Belgium / Austria / Czechia / other EU: at least the national skilled-work minimum; market rate for junior developers
Norway: NOK 545,400+ per year (skilled worker minimum, bachelor's)
Switzerland: CHF 85,000+ per year (indicative floor; cantonal check)
Singapore: S$5,600–6,500 per month (Employment Pass minimum S$5,600)
Malaysia: confirm current Employment Pass minimum before applying (reported raised in June 2026)
Canada: C$70,000–C$77,000 (LMIA high-wage floor about C$77,000)
Australia: AUD 80,000–90,000 (Skills in Demand visa minimum AUD 79,423 from 1 July 2026)
New Zealand: NZD 75,000–85,000 (immigration median wage NZD 35 per hour, about NZD 72,800 per year)
Japan: JPY 6,000,000–7,000,000 (no fixed visa floor; English-friendly junior market rate)
South Korea: KRW 40,000,000–50,000,000 (E-7-1 visa minimum KRW 31,120,000 in 2026)
Dubai: AED 10,000–14,000 per month (no legal floor; typical junior range AED 8,000–15,000)""",
         "Use the line for the job's country. Never ask below that country's visa minimum."),
        ("salary_expectation", "Expected salary (GBP / year)", "text", "", "e.g. '£30,000–£35,000' or 'Open / in line with your graduate band'."),
        ("work_mode", "Preferred work mode", "select:Any|Hybrid|On-site|Remote", "Any", ""),
        ("preferred_locations", "Preferred UK locations", "text", "Anywhere in the UK", ""),
        ("willing_to_travel", "Willing to travel for work?", "select:Yes|No", "Yes", ""),
        ("years_experience", "Years of professional experience", "text", "0 (projects only)", ""),
        ("current_employer", "Current employer", "text", "Student — Panimalar Engineering College", ""),
        ("current_title", "Current job title", "text", "Student", ""),
        ("heard_about", "How did you hear about us? (default)", "text", "Company careers website", ""),
    ]),
    ("Writing material (for free-text questions & cover letters)", [
        ("why_uk", "Why do you want to work in the UK?", "textarea", "", ""),
        ("strengths", "Key strengths (2–4 sentences)", "textarea", "", ""),
        ("proudest_project", "Project you're proudest of — story with the problem, what you did, result", "textarea", "", ""),
        ("challenge_story", "A time you overcame a technical challenge", "textarea", "", ""),
        ("teamwork_story", "A teamwork / collaboration example", "textarea", "", ""),
        ("extra_projects", "Projects NOT on your CVs the bot may mention (e.g. Winvoy)", "textarea",
         "Winvoy — Windows compatibility project for iOS involving C++, CPU translation and memory management; investigated a concurrency issue with x86 atomic instructions across execution paths.", ""),
        ("never_claim", "Things the bot must NEVER claim", "textarea",
         "No professional/industry experience; no UK right to work; no security clearance.", "Guardrails for generated answers."),
        ("cover_letter_notes", "Cover letter tone notes", "textarea",
         "Plain, specific, first person. Open with what genuinely interests me about the company. Mention graduating May 2027 and willingness to relocate. No buzzwords.", ""),
    ]),
    ("Equal opportunities (UK monitoring forms)", [
        ("eo_gender", "Gender", "select:Prefer not to say|Male|Female|Non-binary", "Male", "Gender identity is the same as assigned at birth: Yes."),
        ("eo_ethnicity", "Ethnicity", "select:Prefer not to say|Asian or Asian British - Indian|Other", "Asian or Asian British - Indian", "Pick the closest Indian / Asian-Indian option."),
        ("eo_disability", "Disability", "select:Prefer not to say|No|Yes", "No", "No reasonable adjustments needed."),
        ("eo_sexual_orientation", "Sexual orientation", "select:Prefer not to say|Heterosexual|Other", "Heterosexual", "Heterosexual / straight."),
        ("eo_religion", "Religion", "select:Prefer not to say|Hindu|Christian|Muslim|None|Other", "Hindu", ""),
        ("eo_age_range", "Age range", "select:Prefer not to say|18-24|25-29", "18-24", ""),
        ("eo_school_type", "Type of school attended (socio-economic)", "select:Prefer not to say|Attended school outside the UK|State-run|Independent", "Attended school outside the UK", ""),
        ("eo_parents_degree", "Did a parent attend university?", "select:Prefer not to say|Yes|No", "Prefer not to say", ""),
    ]),
    ("Consents & bot settings", [
        ("consent_data_processing", "Consent to data processing for recruitment", "select:Yes|No", "Yes", ""),
        ("consent_talent_pool", "Join talent pool / future opportunities", "select:Yes|No", "Yes", ""),
        ("resume_applied_ai", "Applied AI CV (file)", "text", f"data/documents/{FILE_ANSWERS['resume_applied_ai']}", "Used for AI / ML / LLM roles."),
        ("resume_backend", "Backend CV (file)", "text", f"data/documents/{FILE_ANSWERS['resume_backend']}", "Used for software / backend / data roles."),
        ("cover_letter_template", "Cover letter format sample (file)", "text", f"data/documents/{FILE_ANSWERS['cover_letter_template']}", ""),
        ("transcript", "Academic transcript / semester mark sheets (file)", "text", f"data/documents/{FILE_ANSWERS['transcript']}", "Uploaded when a form asks for transcripts or mark sheets."),
        ("anything_else", "Anything else the bot should know", "textarea", "", ""),
    ]),
]

QUESTION_KEYS = {q[0] for _, qs in QUESTION_SECTIONS for q in qs}

router = APIRouter(prefix="/api/answer-bank", tags=["answer-bank"])


def _ensure_table(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS answer_bank (
               key TEXT PRIMARY KEY,
               value TEXT NOT NULL DEFAULT '',
               updated_at TEXT NOT NULL
           )"""
    )


def load_answers(*, resolve_files: bool = True) -> dict[str, str]:
    """Saved answers with catalogue defaults filled in — what the bot reads."""
    with db_session() as conn:
        _ensure_table(conn)
        saved = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM answer_bank").fetchall()}
    out = {q[0]: q[3] for _, qs in QUESTION_SECTIONS for q in qs}
    out.update({k: v for k, v in saved.items() if k in QUESTION_KEYS or k.startswith("custom:")})
    if resolve_files:
        for key in FILE_ANSWERS:
            if out[key]:
                out[key] = str(ROOT_DIR / Path(out[key]).expanduser())
    return out


class AnswerUpdate(BaseModel):
    answers: dict[str, str]


@router.get("")
def get_answer_bank() -> dict[str, Any]:
    answers = load_answers(resolve_files=False)
    sections = [
        {
            "title": title,
            "questions": [
                {"key": k, "label": label, "kind": kind, "help": help_, "value": answers.get(k, default)}
                for k, label, kind, default, help_ in qs
            ],
        }
        for title, qs in QUESTION_SECTIONS
    ]
    custom = {k[len("custom:"):]: v for k, v in answers.items() if k.startswith("custom:")}
    files = {k: bool(answers[k]) and (ROOT_DIR / Path(answers[k]).expanduser()).is_file() for k in FILE_ANSWERS}
    return {"sections": sections, "custom": custom, "files_found": files}


@router.put("")
def save_answer_bank(body: AnswerUpdate) -> dict[str, Any]:
    now = utcnow_iso()
    saved = 0
    with db_session() as conn:
        _ensure_table(conn)
        for key, value in body.answers.items():
            if key not in QUESTION_KEYS and not key.startswith("custom:"):
                continue
            conn.execute(
                """INSERT INTO answer_bank(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                (key, (value or "").strip(), now),
            )
            saved += 1
    return {"ok": True, "saved": saved}


def answers_as_context() -> str:
    """Plain-text block the apply bot / cover-letter writer gets for every job."""
    answers = load_answers()
    lines = []
    for title, qs in QUESTION_SECTIONS:
        lines.append(f"## {title}")
        for k, label, *_ in qs:
            if answers.get(k):
                lines.append(f"- {label}: {answers[k]}")
    custom = {k[len('custom:'):]: v for k, v in answers.items() if k.startswith("custom:") and v}
    if custom:
        lines.append("## Other saved answers")
        lines.extend(f"- {q}: {a}" for q, a in custom.items())
    return "\n".join(lines)
