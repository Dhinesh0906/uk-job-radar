"""Run recovery and queue isolation using only an empty temporary database."""

import json
import threading

import pytest

import backend.config as cfg
import backend.db as database
from backend.autoapply import guard, report, runner, service, verification
from backend.autoapply import navigation as nav


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    db = tmp_path / "jobs.db"
    monkeypatch.setattr(database, "DB_PATH", db)
    monkeypatch.setattr(cfg, "DB_PATH", db)
    monkeypatch.setattr(runner, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(report, "REPORTS_DIR", tmp_path / "reports")
    database.init_db(db)
    with database.db_session() as conn:
        service.ensure_tables(conn)
        conn.execute(
            "INSERT INTO apply_runs(id,requested_count,started_at) VALUES(1,2,?)", (database.utcnow_iso(),)
        )
        for i in range(1, 5):
            name = f"Employer {i}"
            conn.execute(
                """INSERT INTO jobs(id,dedup_key,company_name,company_norm,title,title_norm,location,apply_url,source,discovered_at,last_seen_at,fit_score,status)
              VALUES(?,?,?,?,'Junior Software Developer','junior software developer',?,?,'site','2026','2026',?,'new')""",
                (
                    i,
                    f"job{i}",
                    name,
                    name.lower(),
                    "Sydney, Australia" if i == 4 else "London, UK",
                    f"https://jobs.ashbyhq.com/test{i}/1234{i}",
                    99 - i,
                ),
            )
    return tmp_path


def test_crash_after_click_is_never_requeued(jobs):
    with database.db_session() as conn:
        for i in range(1, 4):
            folder = jobs / f"{i}-attempt"
            folder.mkdir()
            conn.execute(
                """INSERT INTO apply_attempts(run_id,job_id,company_name,title,started_at,run_dir)
              VALUES(1,?,'Example','Junior Software Developer','now',?)""",
                (i, str(folder)),
            )
            if i == 2:
                (folder / "submission.json").write_text('{"state":"pending","channel":"email"}')
            if i == 3:
                database.upsert_application(
                    conn,
                    {
                        "job_id": 3,
                        "company_name": "Employer 3",
                        "role_title": "Junior Software Developer",
                        "status": "applied",
                    },
                )
        conn.execute("UPDATE jobs SET status='applied' WHERE id=3")
    service.recover_interrupted()
    service.recover_interrupted()
    with database.db_session() as conn:
        assert [r[0] for r in conn.execute("SELECT outcome FROM apply_attempts ORDER BY job_id")] == [
            "error",
            "needs_you",
            "applied",
        ]
        assert conn.execute("SELECT status FROM jobs WHERE id=3").fetchone()[0] == "applied"
        assert tuple(conn.execute("SELECT status,applied,needs_you FROM apply_runs").fetchone()) == (
            "failed",
            1,
            1,
        )
    assert [j["id"] for j in service.select_queue(5)] == [1]
    assert not runner.still_eligible(runner.load_job(2), jobs / "2-other")


def test_worker_continues_to_other_jobs_after_intervention(jobs, monkeypatch):
    tried = []

    def fake_run(job_id, pause_before_submit, run_dir_holder, on_start, resume_dir=None):
        tried.append(job_id)
        folder = jobs / f"{job_id}-simulated"
        folder.mkdir()
        run_dir_holder.append(folder)
        on_start(folder)
        return {1: "needs_you", 2: "error", 3: "applied"}[job_id]

    monkeypatch.setattr(runner, "run", fake_run)
    monkeypatch.setattr(service, "_keep_awake", lambda: None)
    monkeypatch.setattr(service, "_STATE", {"run_id": 1, "stop": False})
    monkeypatch.setattr(service, "_LOCK", threading.Lock())
    service._LOCK.acquire()
    service._worker(1, 1, False)
    assert tried == [1, 2, 3]
    with database.db_session() as conn:
        assert tuple(conn.execute("SELECT status,applied,needs_you FROM apply_runs").fetchone()) == (
            "completed",
            1,
            1,
        )
    assert not service._LOCK.locked()


def test_progress_redacts_private_details_and_does_not_expose_answers(jobs):
    (jobs / "steps.json").write_text(
        json.dumps(
            [
                {"event": "Verified form", "required": 3, "required_verified": 2, "fields": 4, "verified": 2},
                {"event": "STOP", "reason": "Email unknown@test.example.org or +44 1234567890 rejected"},
            ]
        )
    )
    (jobs / "answers.json").write_text('{"name":"Private Name"}')
    result = service.attempt_progress(str(jobs))
    assert result["required_verified"] == 2 and result["fields"] == 4
    assert "test.example" not in result["reason"] and "123456" not in result["reason"]
    assert "Private Name" not in str(result)


def test_vacancy_and_dedup_keys_respect_job_ids():
    a = "https://job-boards.greenhouse.io/embed/job_app?for=company&token=123"
    b = "https://job-boards.greenhouse.io/embed/job_app?for=company&token=456"
    assert nav.conflicting_vacancy(a, b)
    assert service._url_key(a) != service._url_key(b)
    assert service._url_key("https://job-boards.greenhouse.io/company/jobs/123") == service._url_key(a)
    assert (
        nav.direct_url("https://jobs.eu.lever.co/brand/123?ref=s#x")
        == "https://jobs.eu.lever.co/brand/123/apply?ref=s#x"
    )
    assert nav.conflicting_vacancy("https://one.bamboohr.com/careers/1", "https://two.bamboohr.com/careers/1")
    assert nav.conflicting_vacancy("https://jobs.ashbyhq.com/one/123", "https://jobs.ashbyhq.com/two/123")
    assert not nav.compatible_target("https://employer.co.uk/jobs/1", "https://unrelated.test/form")


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Will you require us to sponsor you now or in the future?", "Yes"),
        ("Are you legally authorised to work in the UK without requiring sponsorship?", "No"),
        ("Can you work in the UK without needing visa sponsorship?", "No"),
        ("Do you require a visa sponsor for this position?", "Yes"),
        ("Can you confirm that you have the right to work in the UK?", "No"),
    ],
)
def test_role_authorisation_and_sponsorship_are_not_interchangeable(label, expected):
    bank = {"needs_sponsorship": "Yes", "uk_right_to_work": "No"}
    verdict = guard.check(label, "", bank, kind="radio", options=["Yes", "No"])
    assert verdict.action == "fix" and verdict.value == expected


def test_only_matching_verification_is_eligible():
    assert verification.matches_verification(
        "jobs@greenhouse.io", "Verification code", "job-boards.greenhouse.io", "Brand"
    )
    assert not verification.matches_verification(
        "x@another.org", "Verify your account", "job-boards.greenhouse.io", "Brand"
    )
    assert not verification.matches_verification(
        "x@greenhouse.io", "Monthly digest", "job-boards.greenhouse.io", "Brand"
    )


def test_bounded_trial_never_expands_to_extra_employers(jobs, monkeypatch):
    tried = []

    def fake(job_id, **kw):
        tried.append(job_id)
        return "needs_you"

    monkeypatch.setattr(runner, "run", fake)
    monkeypatch.setattr(service, "_keep_awake", lambda: None)
    monkeypatch.setattr(service, "_STATE", {"run_id": 1, "stop": False})
    monkeypatch.setattr(service, "_LOCK", threading.Lock())
    service._LOCK.acquire()
    service._worker(1, 2, False, max_attempts=2)
    assert len(tried) == len(set(tried)) == 2
    with database.db_session() as conn:
        assert tuple(conn.execute("SELECT status,applied,needs_you FROM apply_runs").fetchone()) == (
            "completed",
            0,
            2,
        )


def test_uk_location_is_not_assumed_from_a_misleading_region():
    from backend.autoapply.eligibility import role_location

    assert role_location("Sydney, New South Wales, Australia") == "non_uk"
    assert role_location("Cardiff, Wales") == "uk"
    assert role_location("United Kingdom (unverified)") == "unknown"


def test_web_run_is_limited_to_confirmed_ids_even_when_none_succeed(jobs, monkeypatch):
    with database.db_session() as conn:
        conn.execute("update jobs set vacancy_state='open'")
    batch = service.web_targets([3, 1])
    assert [j["id"] for j in batch] == [3, 1]
    for invalid in ([], [1, 1], [4], [99999], [True]):
        with pytest.raises(ValueError):
            service.web_targets(invalid)
    tried = []

    def run(job_id, **kw):
        assert kw["web_target"]["id"] == job_id
        assert not kw["pause_before_submit"] and kw["resume_dir"] is None
        tried.append(job_id)
        return "needs_you"

    monkeypatch.setattr(runner, "run", run)
    monkeypatch.setattr(service, "_keep_awake", lambda: None)
    monkeypatch.setattr(service, "_STATE", dict(stop=False, run_id=1))
    monkeypatch.setattr(service, "_LOCK", threading.Lock())
    monkeypatch.setattr(
        service, "verified_waiting_job", lambda: pytest.fail("Must not reuse a different tab")
    )
    service._LOCK.acquire()
    service._worker(1, 3, False, web_jobs=batch)
    assert tried == [3, 1]
    with database.db_session() as conn:
        assert tuple(
            conn.execute("select applied,needs_you,status from apply_runs where id=1").fetchone()
        ) == (0, 2, "completed")


def test_exact_web_run_stops_on_target_change(jobs, monkeypatch):
    from backend.autoapply import gemini

    with database.db_session() as conn:
        conn.execute("update jobs set vacancy_state='open'")
    target = service.web_targets([2])[0]
    monkeypatch.setattr(gemini, "enabled", lambda: True)
    monkeypatch.setattr(gemini, "keys_available", lambda: True)
    with database.db_session() as conn:
        conn.execute("update jobs set apply_url='https://jobs.ashbyhq.com/other/123' where id=2")
    assert runner.run(2, False, web_target=target) == "aborted"


def test_office_attendance_does_not_claim_work_permission():
    from types import SimpleNamespace

    from backend.autoapply import intent, markets
    from backend.autoapply.form import Question

    answers = markets.scoped_answers(dict(willing_to_relocate="Yes", work_mode="Any"), "GB")
    ctx = SimpleNamespace(answers=answers, country_code="GB")
    lab = "Are you able to work in our office three days a week?"
    q = Question("q1", "radio", lab, options=["Yes", "No"], required=True)
    hint = intent.constraint(q, ctx)
    assert hint.evidence == ("office_attendance",)
    assert intent.answer(q, ctx, {"value": "Yes"}, hint).value == "Yes"
    assert guard.check(lab, "Yes", answers).action == "ok"
    q.question = "Are you legally entitled to work in the UK?"
    assert intent.constraint(q, ctx).value == "No"
    for text in (
        "Are you currently able to commute to the office 3 days a week?",
        "Are you legally eligible to work on site full time without sponsorship?",
    ):
        assert not guard.office_schedule(text)


def test_short_address_uses_region_without_street():
    from types import SimpleNamespace

    from backend.autoapply import intent
    from backend.autoapply.form import Question

    ctx = SimpleNamespace(
        answers={"city": "Sample", "address": "9 Street, Sample, Demo State 123456", "country": "India"}
    )
    q = Question("q1", "text", "Address", description="Include your city, region, and country")
    hint = intent.constraint(q, ctx)
    assert hint.value == "Sample, Demo State, India"
    ctx.answers["address"] = "9 Street, Sample"
    assert intent.constraint(q, ctx).reason


def test_phone_widget_reads_separate_country_code():
    from playwright.sync_api import sync_playwright

    from backend.autoapply import form

    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="chrome", headless=True)
        p = b.new_page()
        p.set_content(
            '<div class="iti"><span class="iti__selected-dial-code">+91</span><label>Phone<input type="tel"></label></div>'
        )
        q = form.read_form(p, probe=False)[0]
        form.fill_question(p, q, "+91 9000000001")
        assert p.locator("input").input_value() == "9000000001"
        assert form.matches(p, q, "+91 9000000001")
        p.locator("span").evaluate("e=>e.textContent='+1'")
        assert not form.matches(p, q, "+91 9000000001")
        with pytest.raises(ValueError):
            form.fill_question(p, q, "+91 9000000001")
        b.close()
