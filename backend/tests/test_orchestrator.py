"""End-to-end scan over stubbed network fetchers: SQL, filtering, and cross-source merging."""

import asyncio
from pathlib import Path

import backend.config as cfg
import backend.db as db_mod
import backend.scrapers.orchestrator as orch


def _job(source, company, title, location, url, ext=""):
    return {
        "external_id": ext, "company_id": None, "company_name": company, "title": title,
        "location": location, "apply_url": url, "description": "", "posted_at": "",
        "source": source, "is_uk_sponsor_company": True, "default_uk_location": True,
    }


def test_full_scan_filters_and_merges_duplicates(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "scan.db"
    monkeypatch.setattr(cfg, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)
    with db_mod.db_session(test_db) as conn:
        conn.execute(
            "INSERT INTO companies (name, name_norm, ats_type, ats_slug, created_at) VALUES ('Monzo', 'monzo', 'teamtailor', 'jobs.monzo.com', 'x')"
        )

    seen_types = []

    async def fake_ats(companies):
        seen_types.extend(c["ats_type"] for c in companies)
        return [_job("teamtailor", "Monzo", "Graduate Backend Engineer", "London, UK", "https://jobs.monzo.com/1", "tt_1")], {}, 0

    async def fake_feeds():
        return [
            _job("adzuna_uk", "Monzo", "Graduate Backend Engineer", "London, UK", "https://www.adzuna.co.uk/jobs/1", "adz_1"),
            _job("adzuna_uk", "Monzo", "Graduate Backend Engineer", "Manchester", "https://www.adzuna.co.uk/jobs/3", "adz_3"),
            _job("adzuna_uk", "Robert Half", "Junior Data Engineer", "London", "https://www.adzuna.co.uk/jobs/2", "adz_2"),
        ], {"adzuna_uk": 3}

    async def empty_wd(companies):
        return [], {}, 0

    async def empty_custom(companies):
        return []

    async def no_llm(**kwargs):
        return 0

    monkeypatch.setattr(orch, "fetch_all_json_ats_boards", fake_ats)
    monkeypatch.setattr(orch, "fetch_all_workday_boards", empty_wd)
    monkeypatch.setattr(orch, "fetch_all_uk_feeds", fake_feeds)
    monkeypatch.setattr(orch, "scrape_custom_career_pages", empty_custom)
    monkeypatch.setattr(orch, "run_llm_scoring_pass", no_llm)
    monkeypatch.setattr(orch, "_SPONSOR_NORM_CACHE", set())

    res = asyncio.run(orch.run_full_scan(run_type="test"))

    assert seen_types == ["teamtailor"]
    assert res["jobs_new"] == 2
    assert res["details"]["duplicates_merged"] == 1
    assert res["details"]["reject_reasons"] == {"recruiter_agency": 1}
    with db_mod.db_session(test_db) as conn:
        rows = conn.execute("SELECT source, also_seen_on FROM jobs ORDER BY id").fetchall()
    assert [(r["source"], r["also_seen_on"]) for r in rows] == [("teamtailor", "adzuna_uk"), ("adzuna_uk", "")]


def test_removed_board_is_queued_for_rediscovery(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "gone.db"
    monkeypatch.setattr(cfg, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)
    with db_mod.db_session(test_db) as conn:
        conn.execute(
            "INSERT INTO companies (name, name_norm, domain, ats_type, ats_slug, discover_status, slug_probed_at, created_at) "
            "VALUES ('OpenAI', 'openai', 'https://openai.com', 'greenhouse', 'openai', 'ats_found', 'x', 'x')"
        )
        cid = conn.execute("SELECT id FROM companies").fetchone()[0]

    async def gone_ats(companies):
        return [], {cid: -1}, 0

    async def empty_wd(companies):
        return [], {}, 0

    async def empty_feeds():
        return [], {}

    async def empty_custom(companies):
        return []

    async def no_llm(**kwargs):
        return 0

    monkeypatch.setattr(orch, "fetch_all_json_ats_boards", gone_ats)
    monkeypatch.setattr(orch, "fetch_all_workday_boards", empty_wd)
    monkeypatch.setattr(orch, "fetch_all_uk_feeds", empty_feeds)
    monkeypatch.setattr(orch, "scrape_custom_career_pages", empty_custom)
    monkeypatch.setattr(orch, "run_llm_scoring_pass", no_llm)
    monkeypatch.setattr(orch, "_SPONSOR_NORM_CACHE", set())

    res = asyncio.run(orch.run_full_scan(run_type="test"))
    assert res["details"]["boards_gone"] == 1
    with db_mod.db_session(test_db) as conn:
        row = conn.execute("SELECT ats_type, ats_slug, discover_status, slug_probed_at FROM companies").fetchone()
    assert tuple(row) == ("unknown", "", "checked", None)


def test_scan_discovers_in_parallel_and_keeps_distinct_requisitions(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "parallel.db"
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    monkeypatch.setattr(orch, "_SPONSOR_NORM_CACHE", set())
    db_mod.init_db(test_db)
    with db_mod.db_session() as conn:
        conn.execute("INSERT INTO companies(name,name_norm,ats_type,ats_slug,created_at) VALUES ('Example','example','greenhouse','example','x')")

    async def run():
        fetching_known = asyncio.Event()
        discovered = asyncio.Event()

        async def discover(**kwargs):
            await fetching_known.wait()
            with db_mod.db_session() as conn:
                conn.execute("INSERT INTO companies(name,name_norm,ats_type,ats_slug,created_at) VALUES ('Another','another','greenhouse','another','x')")
            discovered.set()
            return {"processed": 1, "ats_found": 1}

        async def fetch_ats(companies):
            if companies[0]["name"] == "Example":
                fetching_known.set()
                await discovered.wait()
                urls = ("https://job-boards.greenhouse.io/example/jobs/1", "https://job-boards.greenhouse.io/example/jobs/2")
                return [_job("greenhouse", "Example", "Graduate Software Engineer", "London, UK", url, f"gh_{i}")
                        for i, url in enumerate(urls, 1)], {}, 0
            return [_job("greenhouse", "Another", "Graduate AI Engineer", "London, UK",
                         "https://job-boards.greenhouse.io/another/jobs/3", "gh_3")], {}, 0

        async def fetch_workday(companies):
            return [], {}, 0

        async def fetch_custom(companies):
            return []

        async def fetch_feeds():
            return [_job("github_newgrad", "Example", "Graduate Software Engineer", "London, UK",
                         "https://boards.greenhouse.io/example/jobs/2?utm_source=github")], {"github_newgrad": 1}

        monkeypatch.setattr(orch, "run_discovery_step", discover)
        monkeypatch.setattr(orch, "fetch_all_json_ats_boards", fetch_ats)
        monkeypatch.setattr(orch, "fetch_all_workday_boards", fetch_workday)
        monkeypatch.setattr(orch, "scrape_custom_career_pages", fetch_custom)
        monkeypatch.setattr(orch, "fetch_all_uk_feeds", fetch_feeds)
        # network-only discovery extras (official sponsor list downloads, recruiter email search)
        import backend.intl_sponsors as intl_sponsors

        async def no_recruiter_emails(_sites):
            return {}
        monkeypatch.setattr(intl_sponsors, "import_all", lambda force=False: {})
        monkeypatch.setattr(orch, "_recruiter_emails", no_recruiter_emails)
        return await asyncio.wait_for(orch.run_full_scan(include_discovery_batch=1, max_llm_jobs=0), 2)

    result = asyncio.run(run())
    assert result["jobs_new"] == 3
    assert result["details"]["new_boards_scanned"] == 1
    assert result["details"]["duplicates_merged"] == 1
    with db_mod.db_session() as conn:
        assert [tuple(row) for row in conn.execute("SELECT external_id, also_seen_on FROM jobs ORDER BY external_id")] == [
            ("gh_1", ""), ("gh_2", "github_newgrad"), ("gh_3", ""),
        ]
