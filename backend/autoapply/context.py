"""Everything the bot knows for one application: answer bank, chosen CV, job description, research."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from pypdf import PdfReader

from backend.answer_bank import QUESTION_SECTIONS, load_answers
from backend.autoapply import markets

_AI_ROLE_PAT = re.compile(
    r"\b(ai|a\.i\.|ml|machine learning|llm|genai|generative|nlp|computer vision|vision|deep learning|"
    r"research engineer|research scientist|data scientist|applied scientist)\b",
    re.I,
)

# Hard eligibility blockers in job text or form questions. Applying past these means either
# lying on the form (never) or an automatic rejection, so the bot stops before filling anything.
_BLOCKER_PATTERNS = [
    (
        re.compile(r"only (?:hire|consider|accept)[^.?]{0,40}\bu\.?k\.? (?:citizens|nationals)", re.I),
        "UK citizens only",
    ),
    (
        re.compile(
            r"\bu\.?k\.? (?:citizens|nationals) only\b|must be a (?:british|u\.?k\.?) (?:citizen|national)",
            re.I,
        ),
        "UK citizens only",
    ),
    (re.compile(r"british citizenship (?:is )?required", re.I), "British citizenship required"),
    (
        re.compile(
            r"(?:must|need to|required to) (?:already )?(?:be authori[sz]ed|have (?:the|an existing|existing|full)? ?right) to work in the u\.?k",
            re.I,
        ),
        "Existing UK right to work required",
    ),
    (
        re.compile(
            r"(?:ability|right) to work in the u\.?k\.? without (?:visa )?(?:restrictions|sponsorship) is (?:essential|required|mandatory)",
            re.I,
        ),
        "UK work without sponsorship required",
    ),
    (
        re.compile(
            r"\b(?:unable|not able|cannot|can't|do not|does not|won't|will not) (?:to )?(?:offer |provide )?(?:visa )?sponsor",
            re.I,
        ),
        "No visa sponsorship",
    ),
    (re.compile(r"\bno (?:visa )?sponsorship\b", re.I), "No visa sponsorship"),
    (
        re.compile(
            r"\b(?:sc|dv|security) clearance (?:is )?(?:required|essential|mandatory)|(?:must|need to) (?:hold|obtain) (?:sc|dv|security) clearance",
            re.I,
        ),
        "Security clearance required",
    ),
]


def find_blockers(*texts: str) -> list[str]:
    blob = "\n".join(t for t in texts if t)
    found = []
    for pat, reason in _BLOCKER_PATTERNS:
        m = pat.search(blob)
        if m and reason not in found:
            found.append(f"{reason}: “…{blob[max(0, m.start() - 60) : m.end() + 40].strip()}…”")
    return found


def html_to_text(raw: str) -> str:
    if not raw:
        return ""
    text = BeautifulSoup(html.unescape(raw), "lxml").get_text("\n", strip=True)
    return re.sub(r"\n{3,}", "\n\n", text)


def posting_brand(job, page):
    """A display name must agree with the exact posting, title, ATS tenant and saved employer."""
    original = urlsplit(job.get("apply_url", ""))
    live = urlsplit(page.get("url", ""))
    if (
        original.scheme != "https"
        or original.netloc != "jobs.ashbyhq.com"
        or live.netloc != original.netloc
        or live.scheme != "https"
        or live.path.rstrip("/") != original.path.rstrip("/").removesuffix("/application")
    ):
        return ""
    parts = live.path.strip("/").split("/")
    if len(parts) != 2 or not re.fullmatch(r"[0-9a-f-]{32,36}", parts[1], re.I):
        return ""
    title, sep, name = page.get("title", "").rpartition(" @ ")
    if not sep or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .&'-]{1,62}", name):
        return ""
    normal = lambda v: " ".join(v.casefold().split())
    slug = lambda v: re.sub(r"[^a-z0-9]", "", v.casefold())
    if (
        normal(title) != normal(job.get("title", ""))
        or slug(parts[0]) != slug(name)
        or not re.match(re.escape(normal(name)) + r"(?:$|\s|[.,])", normal(job.get("company_name", "")))
    ):
        return ""
    return name


def fetch_page_text(url: str, *, metadata=None) -> str:
    """Visible text of a job page (rendered in headless Chrome, so JS-built pages work too)."""
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=35000)
            if response and response.status in (404, 410):
                return "This job is no longer available"
            try:
                page.wait_for_load_state("networkidle", timeout=6500)
            except Exception:
                if page.is_closed():
                    return ""
            text = page.inner_text("body", timeout=4000)
            if metadata is not None and response and 200 <= response.status < 300:
                metadata.update(url=page.url, title=page.title())
            browser.close()
        return re.sub(r"\n{3,}", "\n\n", text).strip()
    except Exception:
        return ""


def pdf_text(path: str) -> str:
    try:
        return "\n".join((p.extract_text() or "") for p in PdfReader(path).pages).strip()
    except Exception:
        return ""


@dataclass
class ApplyContext:
    job: dict[str, Any]
    answers: dict[str, str]
    answer_bank_text: str
    cv_kind: str  # "Applied AI" | "Backend"
    cv_path: str
    cv_text: str
    job_description: str
    research: str = ""
    cover_letter_path: str = ""
    today: str = field(default_factory=lambda: date.today().strftime("%d %B %Y").lstrip("0"))

    country_code: str = ""
    pay: markets.Salary | None = None
    letter_body: str = ""
    verified_questions: dict[str, str] = field(default_factory=dict)
    posting_brand: str = ""

    def _approvals(self):
        if not self.verified_questions:
            return ""
        return "Answers confirmed directly by the applicant for this vacancy only:\n" + "\n".join(
            f"- {label} → {value}" for label, value in self.verified_questions.items()
        )

    def prompt_block(self) -> str:
        """Shared context every generation prompt starts with."""
        return f"""=== CANDIDATE ANSWER BANK (facts, preferences and rules you must follow) ===
{self.answer_bank_text}
{self._approvals()}
{chr(10).join(markets.confirmed_facts(self.answers).values())}

=== CANDIDATE CV ({self.cv_kind} version — the one being submitted) ===
{self.cv_text}

=== JOB ===
Company: {self.posting_brand or self.job["company_name"]}
Title: {self.job["title"]}
Location: {self.job["location"]}
Application country: {markets.NAMES.get(self.country_code, "unconfirmed")}. The current residence in the answer bank is separate.
{("Candidate explicitly confirms current work authorisation in India only. For this destination the candidate needs sponsorship and does not already have work permission. Do not assume a particular visa category." if self.answers.get("_authorised_only_in") == "IN" else "Do not infer work permission.")}
Description:
{self.job_description[:9000]}

=== COMPANY RESEARCH (DuckDuckGo) ===
{self.research or "(none found)"}

Today's date: {self.today}"""


def choose_cv(job: dict[str, Any], answers: dict[str, str]) -> tuple[str, str]:
    """Applied AI CV for AI/ML/LLM/CV/research roles, Backend CV for everything else (answer-bank rule)."""
    text = f"{job.get('title', '')} {job.get('role_cluster', '')}"
    if job.get("role_cluster") == "ai_ml" or _AI_ROLE_PAT.search(text):
        return "Applied AI", answers["resume_applied_ai"]
    return "Backend", answers["resume_backend"]


def build_context(job: dict[str, Any], job_description: str) -> ApplyContext:
    raw = load_answers()
    code = markets.resolve(job.get("location", ""), job_description)
    cv_kind, cv_path = choose_cv(job, raw)
    answers = markets.scoped_answers(raw, code)
    labels = {k: label for _, qs in QUESTION_SECTIONS for k, label, *_ in qs}
    labels["salary_expectation"] = "Expected salary for this job"
    lines = [
        f"- {labels.get(k, k)}: {value}"
        for k, value in answers.items()
        if value and k not in markets._PATHS and not k.startswith("_")
    ]
    if not Path(cv_path).exists():
        raise FileNotFoundError(f"CV not found: {cv_path}")
    return ApplyContext(
        job=job,
        answers=answers,
        answer_bank_text="\n".join(lines),
        country_code=code,
        pay=markets.salary(code, raw),
        cv_kind=cv_kind,
        cv_path=cv_path,
        cv_text=pdf_text(cv_path),
        job_description=job_description,
    )
