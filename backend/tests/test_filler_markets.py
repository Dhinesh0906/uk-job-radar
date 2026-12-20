"""Test application-only geography, consent, pay and past submissions without touching a live service."""

from types import SimpleNamespace

import pytest

from backend import config, geo
from backend.autoapply import guard, intent, markets, runner, service
from backend.autoapply.form import Question

POLICY = """UK: £35,000–£40,000 (visa minimum £33,400)
Germany: €48,000–€55,000
Netherlands: €4,400+ per month, about €53,000/year (HSM minimum €4,357/month under 30)
France: €45,000–€60,000 (agreed minimum about €59,373; junior market about €35,000)
Canada: C$70,000–C$77,000 (higher floor about C$77,000)
Singapore: S$5,600–6,500 per month (Employment Pass minimum S$5,600)
Malaysia: confirm Employment Pass minimum (reported raised in June 2026)
Denmark / Finland: at least national minimum"""


@pytest.fixture(autouse=True)
def default_countries(monkeypatch):
    monkeypatch.setenv("TARGET_COUNTRIES", geo.DEFAULT_TARGETS + ",MX,US")


@pytest.mark.parametrize(
    "location,expected",
    [
        ("Ottawa, Canada", "CA"),
        ("Toronto, ON", "CA"),
        ("London, Ontario", "CA"),
        ("Montréal, QC", "CA"),
        ("Vancouver, Washington, USA", ""),
        ("Cambridge, MA", ""),
        ("Vancouver, BC", "CA"),
        ("Vancouver, WA", ""),
        ("San Francisco, CA", ""),
        ("London, UK", "GB"),
        ("Dublin, Ireland", "IE"),
        ("Seattle, US", ""),
        ("Mexico City, Mexico", ""),
        ("Belfast, Northern Ireland", "GB"),
        ("Berlin, CT", ""),
        ("Sydney, NSW", "AU"),
        ("Auckland, New Zealand", "NZ"),
        ("Germany", "DE"),
        ("Berlin, DE", "DE"),
        ("Vienna, Austria", "AT"),
        ("Kuala Lumpur", "MY"),
        ("Singapore", "SG"),
        ("Remote EMEA", ""),
        ("Remote US", ""),
        ("Remote", ""),
        ("London | Berlin", ""),
        ("London, UK (unverified)", ""),
    ],
)
def test_precise_destination(location, expected):
    assert markets.resolve(location) == expected


def test_scope_requires_one_country_and_honours_scanner_restrictions(monkeypatch):
    assert markets.resolve("London | Berlin", "Location: Berlin, Germany") == "DE"
    assert not markets.resolve("England", "Location: New York, United States")
    assert not markets.resolve("", "Registered office: London, UK")
    assert markets.resolve("", "Job location: Singapore") == "SG"
    monkeypatch.setenv("TARGET_COUNTRIES", "GB,US,AU")
    assert markets.targets() == {"GB", "AU"}  # US is never a filler market
    assert not markets.resolve("Toronto, Canada")


@pytest.mark.parametrize(
    "code,label,currency,amount",
    [
        ("GB", "Expected annual salary", "GBP", 35000),
        ("DE", "Monthly salary", "EUR", 4000),
        ("CA", "Minimum yearly salary (CAD)", "CAD", 77000),
        ("CA", "monthly salary", "CAD", 6417),
        ("NL", "Annual salary", "EUR", 53000),
        ("NL", "monthly salary", "EUR", 4400),
        ("FR", "Salary expectations", "EUR", 59373),
        ("SG", "Salary in S$ per month", "SGD", 5600),
        ("SG", "Annual salary", "SGD", 67200),
    ],
)
def test_salary_is_bound_to_destination_and_units(code, label, currency, amount):
    a = {"salary_by_country": POLICY, "salary_expectation": "£35,000"}
    pay = markets.salary(code, a)
    assert pay.currency == currency
    assert pay.bounds(label)[0] == amount
    ctx = SimpleNamespace(pay=pay, answers=markets.scoped_answers(a, code), country_code=code)
    q = Question("q1", "number", label, required=True)
    hint = intent.constraint(q, ctx)
    assert hint.value == str(amount)
    assert intent.answer(q, ctx, {"source": hint.source}, hint).value == hint.value
    with pytest.raises(intent.Rejected):
        intent.answer(q, ctx, {"value": "1"}, hint)
    assert a["salary_expectation"] == "£35,000"


def test_unknown_salary_is_never_uk_pay():
    a = {
        "salary_by_country": POLICY,
        "salary_expectation": "£35,000",
        "current_visa": "UK only",
        "why_uk": "London",
    }
    for code in ("MY", "DK", "FI", "CH", ""):
        assert markets.salary(code, a) is None
        scoped = markets.scoped_answers(a, code)
        assert not set(scoped) & {"salary_by_country", "salary_expectation", "current_visa", "why_uk"}
    ca = markets.salary("CA", a)
    for lab in (
        "salary GBP",
        "hourly salary",
        "previous salary",
        "desired salary in USD",
        "net salary",
        "current compensation",
    ):
        assert ca.bounds(lab) is None


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Are you currently authorized to work in Canada?", "No"),
        ("Do you need a visa sponsor for this position?", "Yes"),
        ("Will you require visa sponsorship in the future?", "Yes"),
        ("Are you legally entitled to work in India?", "Yes"),
        ("Do you need visa sponsorship to work in India?", "No"),
        ("Can you work in the UK without needing visa sponsorship?", "No"),
        ("Are you legally authorised to work in Ireland without requiring sponsorship?", "No"),
        ("Do you NOT require visa sponsorship?", "No"),
        ("Do you require VISA support?", "Yes"),
        ("Do you have unrestricted work rights in Singapore?", "No"),
        ("Do you have a valid work permit for Malaysia?", "No"),
        ("Do you have the right to work in Germany?", "No"),
    ],
)
def test_permission_and_sponsorship_come_from_direct_statement(label, expected):
    a = markets.scoped_answers({"needs_sponsorship": "No", "uk_right_to_work": "Yes"}, "CA")
    ctx = SimpleNamespace(answers=a, country_code="CA")
    q = Question("q1", "radio", label, options=["Yes", "No"], required=True)
    hint = intent.constraint(q, ctx)
    assert hint.value == expected
    assert intent.answer(q, ctx, {"source": hint.source}, hint).value == expected
    opposite = "No" if expected == "Yes" else "Yes"
    assert guard.audit([(label, opposite)], a, "")
    with pytest.raises(intent.Rejected):
        intent.answer(q, ctx, {"value": opposite}, hint)


def test_no_country_assumptions_about_visa_type_or_compound_question():
    a = markets.scoped_answers({"visa_type_needed": "Skilled Worker visa"}, "IE")
    ctx = SimpleNamespace(answers=a, country_code="IE")
    assert "visa_type_needed" not in a
    for question in (
        "What type of visa do you hold?",
        "Are you authorized to work in Ireland AND will you need sponsorship?",
    ):
        q = Question("q1", "text", question, required=True)
        assert intent.constraint(q, ctx).reason


def test_recover_exact_application_from_original_tracker(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    (tmp_path / "imports").mkdir()
    original = "https://jobs.ashbyhq.com/example/one"
    pending = "https://jobs.ashbyhq.com/example/two"
    (tmp_path / "imports" / "application_log.md").write_text(
        f"| 40 | Example Insights | [Graduate engineer]({original}) | Ottawa | Submitted | Oct 2026 |\n"
        f"| 41 | Another | [Other job]({pending}) | London | Not submitted | Nov 2026 |\n"
    )
    assert service._imported_postings() == {service._url_key(original + "/application")}
    assert not runner.still_eligible(
        {"apply_url": original + "/application", "company_name": "Example.ai"}, tmp_path
    )
