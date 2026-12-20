"""Tests for offline SQLite schema, application dedup, and normalization."""

from pathlib import Path

from backend.db import (
    db_session,
    has_existing_application,
    init_db,
    normalize_company_name,
    upsert_application,
)


def test_company_normalization_matches_sponsors():
    assert normalize_company_name("Synthesia Limited") == normalize_company_name("SYNTHESIA LTD")
    assert normalize_company_name("J.P. Morgan UK Services Ltd") == "j p morgan"


def test_application_dedup_prevents_reapply(tmp_path: Path):
    db_file = tmp_path / "test.db"
    init_db(db_file)
    with db_session(db_file) as conn:
        upsert_application(conn, {
            "company_name": "Wise",
            "role_title": "Graduate Software Engineer",
            "status": "applied",
            "source": "log_import",
        })
        matched, st = has_existing_application(conn, "Wise Ltd", "Graduate Software Engineer (London)")
        assert matched is True
        assert st == "applied"

        unmatched, _ = has_existing_application(conn, "Anthropic", "Junior AI Engineer")
        assert unmatched is False
