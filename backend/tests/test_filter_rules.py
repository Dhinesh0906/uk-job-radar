"""Tests for role clustering, UK filtering, sponsorship signals, and assessment warnings."""

from backend.filter_rules import evaluate_job_deterministically


def test_accepts_uk_grad_ai_and_warns_on_assessment_centre():
    res = evaluate_job_deterministically(
        company_name="Wayve",
        title="Graduate AI Engineer",
        location="London, United Kingdom",
        description="May 2027 graduates welcome. Python, PyTorch, computer vision. Final stage is an in-person assessment centre in London.",
        is_uk_sponsor_company=True,
    )
    assert res.matched is True
    assert res.role_cluster == "ai_ml"
    assert res.sponsorship_signal == "licensed_sponsor"
    assert res.assessment_warning is True
    assert "assessment centre" in res.assessment_warning_text.lower()
    assert res.recommended_resume == "Applied AI"
    assert res.grad_2027_fit == "yes"


def test_rejects_senior_and_non_uk_and_flags_no_sponsorship():
    senior = evaluate_job_deterministically(
        company_name="Acme",
        title="Senior Software Engineer",
        location="London, UK",
    )
    assert senior.matched is False

    intern = evaluate_job_deterministically(
        company_name="Squarepoint",
        title="Intern Software Developer - London - 2027",
        location="London",
    )
    assert intern.matched is False

    undergrad = evaluate_job_deterministically(
        company_name="Pfizer",
        title="AI Application Developer Undergraduate",
        location="UK",
    )
    assert undergrad.matched is False

    new_york = evaluate_job_deterministically(
        company_name="Anthropic",
        title="Applied AI Engineer",
        location="San Francisco, CA | New York City, NY",
    )
    assert new_york.matched is False

    bioscience = evaluate_job_deterministically(
        company_name="AstraZeneca",
        title="R&D Graduate programme - Bioscience - UK",
        location="Cambridge, UK",
    )
    assert bioscience.matched is False

    product_page = evaluate_job_deterministically(
        company_name="Checkmarx",
        title="LLM Scanner",
        location="London, UK",
    )
    assert product_page.matched is False

    non_uk = evaluate_job_deterministically(
        company_name="Acme",
        title="Graduate Software Engineer",
        location="Toronto, Canada",
    )
    assert non_uk.matched is False

    no_sp = evaluate_job_deterministically(
        company_name="Acme",
        title="Junior Backend Engineer",
        location="Manchester, UK",
        description="Python FastAPI backend. Applicants must hold existing right to work in the UK without sponsorship.",
        is_uk_sponsor_company=True,
    )
    assert no_sp.matched is True
    assert no_sp.sponsorship_signal == "explicit_no"


def test_matches_all_four_target_clusters():
    assert evaluate_job_deterministically(company_name="X", title="Junior Python Engineer", location="London").role_cluster == "software_backend"
    assert evaluate_job_deterministically(company_name="X", title="LLM Engineer", location="London").role_cluster == "ai_ml"
    assert evaluate_job_deterministically(company_name="X", title="Analytics Engineer", location="Edinburgh").role_cluster == "data_ds"
    assert evaluate_job_deterministically(company_name="X", title="Data and AI Graduate Programme", location="UK").role_cluster == "graduate_programmes"
    assert evaluate_job_deterministically(company_name="Anthropic", title="Applied AI Engineer", location="London, UK").company_tier == "big_tech"
    assert evaluate_job_deterministically(company_name="Quantexa", title="Junior Python Engineer", location="London, UK").company_tier == "mid_market"
