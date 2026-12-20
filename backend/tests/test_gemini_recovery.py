"""Small invariants taken from real ATS observations. These tests never start an application."""

import pytest

from backend.autoapply import form, guard, intent, navigation
from backend.autoapply.context import posting_brand
from backend.autoapply.recovery import Recovery, diagnose_exception


def test_home_location_disambiguates_suggestions():
    saved = {"city": "Chennai", "region": "Tamil Nadu", "country": "India"}
    result = "Chennai, Tamil Nadu, IND"
    options = [result, "Chennai, Tamil Nādu, IND", "Chennai, Cheyyur, Chengalpattu, Tamil Nadu, IND"]
    assert intent.home_option(options, saved) == result
    assert intent.home_option(options[1:], saved) == ""
    assert intent.home_option([result, result], saved) == ""
    assert intent.home_option(["Chennai, Texas, US"], saved) == ""
    assert intent.home_option(["Chennai, Tamil Nadu, India"], saved) == "Chennai, Tamil Nadu, India"
    assert intent.home_option(["Chennai, Tamil Nadu, India"], {}) == ""
    assert intent.home_option([result], {**saved, "country": "Canada"}) == ""
    assert form.city_picker(form.Question("q8", "combobox", "Your Location (City, Country)"))
    assert not form.city_picker(form.Question("q8", "combobox", "Preferred work location"))


def test_tools_cannot_change_arguments_or_replay_a_previous_photo():
    state = Recovery()
    action = {"action": "choose", "id": "q0", "source": "answer_bank:city"}
    state.tools = {"p12t0": action}
    assert state.use({"tool": "p12t0"}) == action
    for invalid in (
        {"tool": "p11t0"},
        {"tool": "p12t0", "id": "q1"},
        {"tool": "p12t0", "action": "final"},
        {"tool": "p12t0", "value": "Override"},
        {"tool": ["p12t0"]},
    ):
        with pytest.raises(intent.Rejected):
            state.use(invalid)
    state.tools = {}
    with pytest.raises(intent.Rejected):
        state.use({"tool": "p12t0"})


def test_diagnostics_do_not_copy_browser_arguments():
    for msg in (
        "Timeout exceeded",
        "overlay intercepts pointer events",
        "not visible",
        "not enabled",
        "unknown error",
    ):
        result = diagnose_exception(
            RuntimeError(msg + " fill('private@example.invalid') /Users/owner/CV.pdf")
        )
        assert "private" not in result and "/Users" not in result and "CV.pdf" not in result


def test_live_cookie_labels_and_combined_legal_name():
    assert navigation.classify("Necessary Only", in_form=True) == "cookie"
    assert navigation.classify("Only Necessary Cookies", in_form=False) == "cookie"
    assert not navigation.classify("Accept All", in_form=True)
    assert not navigation.classify("Customize Settings", in_form=True)
    assert guard.personal_rule("Please list legal first and last name") == ("_full_name", "exact")


def test_brand_is_bound_to_tenant_title_and_vacancy():
    url = "https://jobs.ashbyhq.com/decagon/28366d07-ae89-428c-8593-1840591bfc18"
    job = {"title": "Software Engineer, Product", "company_name": "DECAGON AI UK LTD.", "apply_url": url}
    page = {"title": "Software Engineer, Product @ Decagon", "url": url}
    assert posting_brand(job, page) == "Decagon"
    assert not posting_brand(job, {**page, "url": url[:-1] + "7"})
    assert not posting_brand(job, {**page, "title": "Software Engineer, Product @ Other"})
    assert not posting_brand(job, {**page, "title": "Other @ Decagon"})
    assert not posting_brand({**job, "company_name": "Different"}, page)
