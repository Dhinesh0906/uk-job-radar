"""Unattended operation: scheduler decisions, easy-portal-first ordering, tech-only titles, click
resolution that prefers a checkbox over a link inside its statement, and the job-page check."""

from pathlib import Path

import backend.config as cfg
import backend.db as db_mod
from backend.autoapply import service


def _db(tmp_path, monkeypatch):
    test_db = tmp_path / "t.db"
    monkeypatch.setattr(cfg, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)
    with db_mod.db_session() as conn:
        service.ensure_tables(conn)


def test_scheduler_starts_runs_only_when_appropriate(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    started = []
    monkeypatch.setattr(service, "start_run", lambda count, review: started.append(count) or {"ok": True})
    monkeypatch.setattr(service.gemini, "enabled", lambda: True)
    monkeypatch.setattr(service.gemini, "keys_available", lambda: True)
    monkeypatch.setattr(service, "select_queue", lambda n: [{"id": 1}])
    monkeypatch.setattr(service, "SCHEDULE_ENABLED", True)
    assert service.scheduled_tick() == "started" and started == [min(service.RUN_BATCH, service.DAILY_CAP)]

    monkeypatch.setattr(service.gemini, "keys_available", lambda: False)
    assert service.scheduled_tick() == "gemini quota resting"
    monkeypatch.setattr(service.gemini, "keys_available", lambda: True)

    monkeypatch.setattr(service, "select_queue", lambda n: [])
    assert service.scheduled_tick() == "queue empty"
    monkeypatch.setattr(service, "select_queue", lambda n: [{"id": 1}])

    monkeypatch.setattr(service, "DAILY_CAP", 0)
    assert service.scheduled_tick() == "daily cap reached"
    monkeypatch.setattr(service, "DAILY_CAP", 30)

    with db_mod.db_session() as conn:   # a run that just finished -> cool down first
        conn.execute("INSERT INTO apply_runs (requested_count, started_at, finished_at, status) VALUES (1, ?, ?, 'completed')",
                     (db_mod.utcnow_iso(), db_mod.utcnow_iso()))
    assert service.scheduled_tick() == "cooldown"

    monkeypatch.setattr(service, "SCHEDULE_ENABLED", False)
    assert service.scheduled_tick() == "disabled"


def test_easy_portals_come_first_and_failing_sites_sink():
    assert service._portal_tier("https://job-boards.greenhouse.io/x/jobs/1") == 0
    assert service._portal_tier("https://careers.example.com/job/1") == 1
    assert service._portal_tier("https://x.fa.em1.oraclecloud.com/hcmUI/job/1") == 2
    hist = {"careers.example.com": (0, 3)}
    assert service._portal_tier("https://careers.example.com/job/2", hist) == 3


def test_only_technology_roles():
    assert not service._is_tech_role("Trainee Product Developer, Womenswear")
    assert not service._is_tech_role("Marketing Graduate")
    assert service._is_tech_role("Graduate SWE")
    assert service._is_tech_role("2027 Graduate Development Programme - Technology")


def test_checkbox_beats_the_link_inside_its_statement(tmp_path):
    from playwright.sync_api import sync_playwright
    from backend.autoapply.agent import _SNAPSHOT_JS, _resolve_click, _same_job_page
    html = tmp_path / "c.html"
    html.write_text("""<h1>Graduate Software Engineer</h1>
      <label><input type="checkbox" id="pp"> I have read and agree to the <a href="#pol">Privacy Policy</a></label>
      <button>Apply</button>""")
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=True)
        pg = b.new_page()
        pg.goto(html.as_uri())
        els = pg.evaluate(_SNAPSHOT_JS)
        link = next(e["i"] for e in els if e["tag"] == "a")
        sel, _ = _resolve_click(pg, link, "I have read and agree to the Privacy Policy", els)
        assert pg.eval_on_selector(sel, "e => e.type") == "checkbox"
        assert _same_job_page(pg, "Graduate Software Engineer")
        assert not _same_job_page(pg, "Fraud Control Senior Executive")
        b.close()


def test_daily_report_writes(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)
    from backend.autoapply import report
    monkeypatch.setattr(report, "REPORTS_DIR", tmp_path / "reports")
    path = report.write_daily_report()
    assert path.exists() and "Auto Apply" in path.read_text()
