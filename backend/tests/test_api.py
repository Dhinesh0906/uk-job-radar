"""Integration tests for FastAPI endpoints against an isolated SQLite DB."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from fastapi.testclient import TestClient

import backend.config as cfg
import backend.db as db_mod
from backend.server import app
from backend import server


def test_scan_expands_company_coverage_only_below_daily_target(monkeypatch):
    calls = []

    async def scan(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(server, "run_full_scan", scan)
    monkeypatch.setattr(server, "_below_daily_target", lambda: True)
    asyncio.run(server._scan_with_extra_discovery("manual_scan", 1000, 0))
    assert [call["run_type"] for call in calls] == ["manual_scan", "coverage_scan"]
    assert calls[1]["new_boards_only"] and not calls[1]["include_feeds"]

    calls.clear()
    monkeypatch.setattr(server, "_below_daily_target", lambda: False)
    asyncio.run(server._scan_with_extra_discovery("manual_scan", 1000, 0))
    assert [call["run_type"] for call in calls] == ["manual_scan"]


def test_scanner_catches_up_after_login_on_a_new_uk_day(tmp_path, monkeypatch):
    test_db = tmp_path / "automatic.db"
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)
    login = datetime(2026, 12, 17, 7, tzinfo=timezone.utc)
    with db_mod.db_session() as conn:
        conn.execute(
            "INSERT INTO scrape_runs (run_type,status,started_at,finished_at) VALUES (?,?,?,?)",
            ("full_daily", "completed", "2026-12-16T21:00:00+00:00", "2026-12-16T23:59:00+00:00"),
        )
    assert server._daily_scan_is_overdue(login)

    with db_mod.db_session() as conn:
        conn.execute(
            "INSERT INTO scrape_runs (run_type,status,started_at,finished_at) VALUES (?,?,?,?)",
            ("full_daily", "failed", "2026-12-17T06:54:00+00:00", "2026-12-17T06:55:00+00:00"),
        )
    assert not server._daily_scan_is_overdue(login)
    assert server._daily_scan_is_overdue(login.replace(minute=15))

    with db_mod.db_session() as conn:
        conn.execute(
            "INSERT INTO scrape_runs (run_type,status,started_at,finished_at) VALUES (?,?,?,?)",
            ("manual_scan", "completed", "2026-12-17T07:15:00+00:00", "2026-12-17T07:30:00+00:00"),
        )
    assert not server._daily_scan_is_overdue(login.replace(hour=18))
    assert server._coverage_slot_is_due(login.replace(hour=18))


def test_discovery_claims_one_run_and_persists_coverage(tmp_path, monkeypatch):
    test_db = tmp_path / "discovery-run.db"
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db()

    async def run():
        allow_finish = asyncio.Event()

        async def discover(**kwargs):
            await allow_finish.wait()
            return {"processed": 1, "ats_found": 1}

        monkeypatch.setattr(server, "_DISCOVERY_LOCK", asyncio.Lock())
        monkeypatch.setattr(server, "run_discovery_batch", discover)
        first, second = await asyncio.gather(server.trigger_discovery(1), server.trigger_discovery(1))
        assert first["ok"] != second["ok"]
        accepted = first if first["ok"] else second
        with db_mod.db_session() as conn:
            assert conn.execute("SELECT status FROM scrape_runs WHERE id=?", (accepted["run_id"],)).fetchone()[0] == "running"
        allow_finish.set()
        await asyncio.sleep(0)
        with db_mod.db_session() as conn:
            row = conn.execute("SELECT status,companies_checked FROM scrape_runs WHERE id=?", (accepted["run_id"],)).fetchone()
        assert tuple(row) == ("completed", 1)

    asyncio.run(run())


def test_research_scheduler_preserves_its_cadence_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "research-schedule.db")
    db_mod.init_db()
    now = datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc)
    assert server._research_is_due(now, below_target=True)
    with db_mod.db_session() as conn:
        conn.execute(
            "INSERT INTO scrape_runs(run_type,status,started_at,finished_at) VALUES(?,?,?,?)",
            ("research_scan", "completed", "2026-12-17T13:10:00+00:00", "2026-12-17T13:24:00+00:00"),
        )
    assert server._research_is_due(now, below_target=True)
    assert not server._research_is_due(now, below_target=False)


def test_health_and_application_crud(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "api_test.db"
    monkeypatch.setattr(cfg, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)

    with TestClient(app) as client:
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json()["ok"] is True

        cr = client.post(
            "/api/applications",
            json={
                "company_name": "Monzo",
                "role_title": "Graduate Backend Engineer",
                "location": "London, UK",
                "country": "UK",
                "apply_url": "https://monzo.com/careers",
                "status": "applied",
                "resume_used": "Backend",
                "notes": "Test entry",
            },
        )
        assert cr.status_code == 200
        app_id = cr.json()["id"]

        lst = client.get("/api/applications").json()
        assert len(lst["items"]) == 1
        assert lst["items"][0]["company_name"] == "Monzo"

        up = client.patch(f"/api/applications/{app_id}", json={"status": "interview"})
        assert up.status_code == 200
        assert client.get("/api/applications").json()["items"][0]["status"] == "interview"


def test_mark_job_applied_updates_jobs_and_applications(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "mark_applied.db"
    monkeypatch.setattr(cfg, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)

    with db_mod.db_session(test_db) as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                dedup_key, company_name, company_norm, title, title_norm,
                role_cluster, location, apply_url, source, discovered_at, last_seen_at,
                recommended_resume
            ) VALUES ('k1', 'Quantexa', 'quantexa', 'Junior Python Engineer', 'junior python engineer',
                      'software_backend', 'London, UK', 'https://quantexa.com/apply', 'ashby', '2026-12-14', '2026-12-14', 'Backend')
            """
        )

    with TestClient(app) as client:
        active_before = client.get("/api/jobs").json()["items"]
        assert len(active_before) == 1
        jid = active_before[0]["id"]

        res = client.patch(f"/api/jobs/{jid}", json={"status": "applied", "resume_used": "Backend"})
        assert res.status_code == 200
        assert res.json()["status"] == "applied"
        assert res.json()["application_id"] is not None

        active_after = client.get("/api/jobs").json()["items"]
        assert len(active_after) == 0

        apps = client.get("/api/applications").json()["items"]
        assert len(apps) == 1
        assert apps[0]["company_name"] == "Quantexa"
        assert apps[0]["status"] == "applied"
