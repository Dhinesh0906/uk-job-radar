"""Auto Apply queue: supported platforms only, no Workday, never re-picks attempted/ineligible jobs."""

from pathlib import Path

import backend.config as cfg
import backend.db as db_mod
from backend.autoapply import service


def test_queue_filters_platforms_and_past_attempts(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "q.db"
    monkeypatch.setattr(cfg, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)
    rows = [
        ("a", "Monzo", "https://job-boards.greenhouse.io/monzo/jobs/1", 90, "new"),
        ("b", "Nevis", "https://jobs.ashbyhq.com/nevis/x", 80, "new"),
        ("c", "Arm", "https://arm.wd1.myworkdayjobs.com/x", 99, "new"),
        ("d", "Acme", "https://www.adzuna.co.uk/jobs/land/1", 95, "new"),
        ("e", "Done", "https://jobs.lever.co/done/1", 85, "applied"),
        ("f", "Tried", "https://apply.workable.com/tried/j/1", 70, "new"),
    ]
    with db_mod.db_session(test_db) as conn:
        for key, comp, url, score, status in rows:
            conn.execute(
                """INSERT INTO jobs (dedup_key, company_name, company_norm, title, title_norm, apply_url, source,
                       discovered_at, last_seen_at, fit_score, status) VALUES (?, ?, ?, 'Graduate SWE', 'graduate swe', ?, 'x', 'x', 'x', ?, ?)""",
                (key, comp, comp.lower(), url, score, status),
            )
        service.ensure_tables(conn)
        tried_id = conn.execute("SELECT id FROM jobs WHERE company_name = 'Tried'").fetchone()[0]
        conn.execute(
            "INSERT INTO apply_attempts (run_id, job_id, company_name, title, outcome, started_at) VALUES (1, ?, 'Tried', 't', 'blocked', 'x')",
            (tried_id,),
        )

    # job-board copies (Acme on Adzuna) are included, after every direct employer link
    assert [j["company_name"] for j in service.select_queue(10)] == ["Monzo", "Nevis", "Acme"]


def test_company_and_url_dedup_variants():
    assert service._company_key("ELEVEN LABS LTD") == service._company_key("ElevenLabs")
    assert service._same_company(service._company_key("Nevis"), {service._company_key("NEVIS WEALTH TECHNOLOGY LTD")})
    assert not service._same_company(service._company_key("Arm"), {service._company_key("Armadillo Ltd")})
    assert service._url_key("https://jobs.ashbyhq.com/x/123/application") == service._url_key("https://jobs.ashbyhq.com/x/123")
