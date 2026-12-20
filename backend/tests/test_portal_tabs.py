"""Workday vs Other Portals split and the apply-platform label used by Auto Apply."""

from pathlib import Path

from fastapi.testclient import TestClient

import backend.config as cfg
import backend.db as db_mod
from backend.server import app, apply_platform


def test_apply_platform_from_url_and_source():
    assert apply_platform("adzuna_uk", "https://acme.wd3.myworkdayjobs.com/en-US/careers/job/1") == "workday"
    assert apply_platform("greenhouse", "https://job-boards.greenhouse.io/monzo/jobs/1") == "greenhouse"
    assert apply_platform("company_site", "https://careers.acme.com/jobs/1") == "company_site"
    assert apply_platform("adzuna_uk", "https://www.adzuna.co.uk/jobs/land/ad/123") == "via_adzuna_uk"


def test_jobs_api_splits_workday_from_other_portals(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "tabs.db"
    monkeypatch.setattr(cfg, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)
    rows = [
        ("k1", "Arm", "Graduate Software Engineer", "workday", "https://arm.wd1.myworkdayjobs.com/x"),
        ("k2", "LSEG", "Engineering Graduate Programme", "adzuna_uk", "https://lseg.wd3.myworkdayjobs.com/y"),
        ("k3", "Monzo", "Graduate Backend Engineer", "greenhouse", "https://job-boards.greenhouse.io/monzo/jobs/1"),
    ]
    with db_mod.db_session(test_db) as conn:
        for key, comp, title, source, url in rows:
            conn.execute(
                """INSERT INTO jobs (dedup_key, company_name, company_norm, title, title_norm, apply_url, source,
                       discovered_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'x', 'x')""",
                (key, comp, comp.lower(), title, title.lower(), url, source),
            )

    with TestClient(app) as client:
        wd = client.get("/api/jobs", params={"portal": "workday", "tier": "all"}).json()
        other = client.get("/api/jobs", params={"portal": "other", "tier": "all"}).json()
    assert sorted(j["company_name"] for j in wd["items"]) == ["Arm", "LSEG"]
    assert [j["company_name"] for j in other["items"]] == ["Monzo"]
    assert other["items"][0]["apply_platform"] == "greenhouse"
    assert wd["portal_counts"] == {"workday": 2, "other": 1}
