"""International boards: items have the common feed shape and count as job-board (aggregator) links."""

from backend.scrapers import intl_boards as ib
from backend.scrapers.vacancy_identity import AGGREGATOR_SOURCES, is_aggregator_url


def test_item_shape_and_aggregator_handling():
    it = ib._item("tokyodev", "x", "Wovn", "Fullstack  Engineer", "Tokyo, Japan", "https://www.tokyodev.com/companies/wovn/jobs/x")
    assert it["title"] == "Fullstack Engineer" and it["source"] == "tokyodev" and it["default_uk_location"] is False
    for source in ib.SOURCES:
        assert source in AGGREGATOR_SOURCES
    for domain in ib.DOMAINS:
        assert is_aggregator_url(f"https://{domain}/job/1")
