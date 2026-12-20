"""Strict data guard: answers must agree with the answer bank; nothing about other people is invented."""

import re

from backend.autoapply import guard
from backend.answer_bank import load_answers

A = load_answers()


def test_referees_required_skip_job_optional_left_blank():
    assert guard.check("Primary Referee: Contact Name", "Dr. Academic Advisor", A, required=True).action == "skip_job"
    assert guard.check("Contact Number", "+91 9876543210", A, required=True, context="Primary References").action == "skip_job"
    v = guard.check("Email address", "advisor@panimalar.edu.in", A, required=False, context="Secondary Reference")
    assert v.action == "refuse" and v.value == ""


def test_candidate_identity_fields_are_forced_to_the_answer_bank():
    me = {**A, "email": "candidate@example.com", "phone": "+91 9000000000"}
    assert guard.check("Email", "candidate@example.com", me).action == "ok"
    v = guard.check("Confirm your email", "someone@gmail.com", me)
    assert v.action == "fix" and v.value == me["email"]
    assert guard.check("Mobile number", "90000 00000", me).action == "ok"
    assert guard.check("Phone", "+91 9876543210", me).action == "fix"
    assert guard.check("First name", "Dinesh", A).value == A["first_name"]
    assert guard.check("LinkedIn profile", "linkedin.com/in/dhinesh-kumar-b-876a90320", A).action == "ok"


def test_choices_follow_the_answer_bank():
    opts = ["Prefer not to say", "Male", "Female"]
    v = guard.check("What is your Legal Sex?", "Prefer not to say", A, options=opts)
    assert v.action == "fix" and v.value == "Male"
    v = guard.check("With which ethnic group do you most identify?", "Prefer not to say", A,
                    options=["Prefer not to say", "Asian or Asian British - Indian", "White - British"])
    assert v.value == "Asian or Asian British - Indian"
    assert guard.check("Do you have the right to work in the UK?", "Yes", A, options=["Yes", "No"]).value == "No"
    assert guard.check("Will you require visa sponsorship?", "Yes", A).action == "ok"
    assert guard.check("Do you have any pending prosecutions?", "No", A).action == "ok"
    assert guard.check("Do you have any unspent criminal convictions?", "Yes", A, options=["Yes", "No"]).value == "No"


def test_free_text_cannot_carry_invented_contacts():
    assert guard.check("Anything else?", "Contact my mentor at mentor@uni.edu", A).action == "refuse"
    assert guard.check("Why this role?", "I built GTM Engine and want to grow in ML infrastructure.", A).action == "ok"


def test_audit_flags_rule_and_model_problems():
    me = {**A, "email": "candidate@example.com"}
    given = [("Gender", "Female"), ("Email", "candidate@example.com"), ("Why us?", "I led a team of 40 at Google")]
    problems = guard.audit(given, me, "facts", model_check=lambda p: {"problems": ["Why us?: invented Google experience"]})
    assert any("Gender" in p for p in problems)
    assert any("Google" in p for p in problems)
    assert not any(p.startswith("Email") for p in problems)


def test_audit_never_passes_silently_when_the_auditor_is_down():
    def down(_):
        raise RuntimeError("503")
    assert guard.audit([("Why us?", "Because...")], A, "facts", model_check=down)


def test_country_code_accepts_any_india_format():
    for ok in ("+91", "91", "India (+91)", "IN +91", "India", "+91 (India)"):
        assert guard.check("Phone country code", ok, A).action == "ok", ok
    v = guard.check("Country code", "+44", A, options=["United Kingdom (+44)", "India (+91)", "Ireland (+353)"])
    assert v.action == "fix" and v.value == "India (+91)"
    v = guard.check("Dialling code", "+44", A, options=["+44", "+91", "+1"])
    assert v.value == "+91"
    # the phone NUMBER field is still checked against the real number
    assert guard.check("Phone number", re.sub(r"\D", "", A["phone"])[-10:] or "9000000000",
                       {**A, "phone": A["phone"] or "+91 9000000000"}).action == "ok"
    assert guard.check("Mobile", "+91 9876543210", A).action == "fix"


def test_country_of_residence_must_be_india():
    v = guard.check("Country", "United Kingdom", A, options=["United Kingdom", "India", "Ireland"])
    assert v.action == "fix" and v.value == "India"
    assert guard.check("Country *", "India", A).action == "ok"
    assert guard.check("Which country do you currently live in?", "India", A).action == "ok"
    # a question that merely mentions a country isn't forced
    assert guard.check("Are you willing to relocate to the country of the job?", "Yes", A).action == "ok"


def test_block_text_is_not_mistaken_for_a_field():
    block = ("Personal Details Full Name* A full name is required Email Address* An email is required Phone Number "
             "Address City Postcode — please make sure all details are correct before you continue to the next step")
    assert guard.check(block, "Yes", A).action == "ok"
    assert guard.check(block + " references available", "Yes", A, required=True).action == "ok"


def test_truncated_block_text_is_still_recognised():
    block = "Personal Details Full Name* A full name is required Email Ad"
    assert guard.check(block, "Yes", A).action == "ok"
    assert guard.check("Do you require visa sponsorship for the right to work in the UK?", "No", A,
                       options=["Yes", "No"]).value == "Yes"
    assert guard.check("Confirm your email address", "x@y.com", A).action == "fix"
