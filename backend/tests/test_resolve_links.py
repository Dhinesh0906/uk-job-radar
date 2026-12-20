"""Aggregator -> employer link resolution: title matching and what counts as resolved."""

from backend.scrapers.resolve_links import is_resolved, titles_match


def test_titles_match_ignores_year_city_and_intake_words():
    assert titles_match("Graduate Software Engineer 2027 - London", "Software Engineer, Graduate (2027 intake)")
    assert titles_match("Technology Graduate Programme - Data Engineering", "Data Engineering Graduate Programme")
    assert not titles_match("Graduate Software Engineer", "Graduate Mechanical Engineer")
    assert not titles_match("Data Analyst", "Senior Data Platform Engineer")


def test_is_resolved_rejects_aggregator_hosts():
    assert is_resolved("https://job-boards.greenhouse.io/acme/jobs/1")
    assert not is_resolved("https://www.gradcracker.com/out/1/2/abc")
    assert not is_resolved("https://www.adzuna.co.uk/jobs/land/ad/123")
    assert not is_resolved("https://www.simplyhired.co.uk/job/abc")
    assert not is_resolved("https://www.arbeitnow.co.uk/jobs/companies/example/job")
    assert not is_resolved("")


def test_search_rejects_postings_from_another_company(monkeypatch):
    from backend.scrapers import resolve_links

    monkeypatch.setattr(resolve_links, "search_public", lambda q, max_results=6: [
        {"title": "Mobileye - Graduate Machine Learning Engineer", "url": "https://jobs.eu.lever.co/mobileye/abc"},
        {"title": "Graduate Machine Learning Engineer - G-Research", "url": "https://job-boards.greenhouse.io/gresearch/jobs/1"},
    ])
    job = {"title": "Graduate Machine Learning Engineer", "company_name": "G Research"}
    assert resolve_links.via_search(job) == "https://job-boards.greenhouse.io/gresearch/jobs/1"
