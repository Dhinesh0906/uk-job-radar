"""Multi-country search (TARGET_COUNTRIES): Europe, Singapore, Malaysia, Canada accepted; US excluded by default."""

from backend import geo
from backend.filter_rules import evaluate_job_deterministically, is_uk_location


def test_target_countries_are_accepted(monkeypatch):
    monkeypatch.setenv("TARGET_COUNTRIES", geo.DEFAULT_TARGETS)
    for loc in ("London, UK", "Berlin, Germany", "Munich, DE", "Amsterdam", "Dublin, Ireland", "Singapore",
                "Kuala Lumpur, Malaysia", "Toronto, ON", "Zürich, Switzerland"):
        assert is_uk_location(loc), loc
    for loc in ("San Francisco, CA", "New York, NY", "Cambridge, MA", "Bangalore, India"):
        assert not is_uk_location(loc), loc


def test_us_can_be_added_explicitly(monkeypatch):
    monkeypatch.setenv("TARGET_COUNTRIES", "GB,US")
    assert is_uk_location("San Francisco, CA")


def test_european_junior_role_passes_the_filter(monkeypatch):
    monkeypatch.setenv("TARGET_COUNTRIES", geo.DEFAULT_TARGETS)
    r = evaluate_job_deterministically(company_name="Acme", title="Junior Software Engineer", location="Berlin, Germany",
                                       description="Build backend services in Python.")
    assert r.matched
    assert geo.primary_country("Berlin, Germany") == "DE"


def test_every_european_country(monkeypatch):
    monkeypatch.setenv("TARGET_COUNTRIES", geo.DEFAULT_TARGETS)
    for loc in ("Helsinki, Finland", "Oslo, Norway", "Reykjavik", "Athens, Greece", "Budapest", "Bucharest, Romania",
                "Sofia, Bulgaria", "Zagreb", "Ljubljana", "Bratislava", "Vilnius", "Riga, Latvia", "Tallinn", "Valletta, Malta",
                "Limassol, Cyprus", "Belgrade", "Kyiv, Ukraine", "Istanbul", "Lisbon", "Warsaw, Poland", "Prague"):
        assert is_uk_location(loc), loc


def test_australia_nz_in_gulf_and_us_out(monkeypatch):
    monkeypatch.setenv("TARGET_COUNTRIES", geo.DEFAULT_TARGETS)
    for loc in ("Sydney, Australia", "Melbourne", "Auckland, New Zealand", "Wellington"):
        assert is_uk_location(loc), loc
    for loc in ("Abu Dhabi, UAE", "Doha, Qatar", "San Francisco, CA", "Johannesburg, South Africa", "Bangalore, India"):
        assert not is_uk_location(loc), loc


def test_japan_korea_and_only_dubai(monkeypatch):
    monkeypatch.setenv("TARGET_COUNTRIES", geo.DEFAULT_TARGETS)
    for loc in ("Tokyo, Japan", "Osaka", "Seoul, South Korea", "Dubai, United Arab Emirates", "Dubai"):
        assert is_uk_location(loc), loc
    for loc in ("Abu Dhabi, UAE", "Sharjah", "Doha, Qatar", "Riyadh, Saudi Arabia"):
        assert not is_uk_location(loc), loc
