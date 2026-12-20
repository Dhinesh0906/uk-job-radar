"""Scanner role filter: more early-career tech titles, and level-unspecified tech roles when the
description doesn't demand 3+ years."""

from backend.filter_rules import classify_role_cluster, evaluate_job_deterministically

DESC_OPEN = "You will build Python services and APIs with our team. " * 10
DESC_SENIOR = "We need 5+ years of commercial experience building distributed systems. " * 6


def test_previously_missed_junior_titles():
    for title in ("Junior SRE", "Junior Quant Researcher - ML Alpha Research", "Engineer I, IT Engineering",
                  "Graduate Product Test Engineer", "Early Careers Program 2027", "Junior Information Security Officer"):
        assert classify_role_cluster(title)[0], title


def test_level_unspecified_tech_roles_need_an_open_description():
    assert classify_role_cluster("Software Engineer", level_open=True)[0]
    assert classify_role_cluster("Machine Learning Engineer", level_open=True)[0]
    assert not classify_role_cluster("Software Engineer", level_open=False)[0]
    assert not classify_role_cluster("Senior Software Engineer", level_open=True)[0]
    assert not classify_role_cluster("Staff ML Engineer", level_open=True)[0]
    assert not classify_role_cluster("Marketing Manager", level_open=True)[0]


def test_description_with_3_plus_years_is_not_level_open():
    ok = evaluate_job_deterministically(company_name="Acme", title="Software Engineer", location="London, UK",
                                        description=DESC_OPEN, is_uk_sponsor_company=True)
    no = evaluate_job_deterministically(company_name="Acme", title="Software Engineer", location="London, UK",
                                        description=DESC_SENIOR, is_uk_sponsor_company=True)
    assert ok.matched and not no.matched
