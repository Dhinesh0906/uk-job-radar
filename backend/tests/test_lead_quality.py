"""Tests for lead-quality rules: agencies, training schemes, overseas titles, dedup, dates, discovery."""

from pathlib import Path

from backend.db import db_session, init_db, normalize_date_text, upsert_application
from backend.filter_rules import evaluate_job_deterministically, make_canonical_key
from backend.scrapers.discover import _detect_ats_in_html


def test_rejects_recruiters_but_keeps_real_employers():
    for agency in ("Robert Half", "CPS Group  Limited", "Harnham - Data & Analytics Recruitment", "Spectrum IT Recruitment Limited"):
        res = evaluate_job_deterministically(company_name=agency, title="Junior Data Engineer", location="London, UK")
        assert res.matched is False and res.reject_reason == "recruiter_agency", agency
    for employer in ("Reed Smith", "Salt Pay", "Monzo", "Talentful Systems"):
        res = evaluate_job_deterministically(company_name=employer, title="Junior Data Engineer", location="London, UK")
        assert res.matched is True, employer


def test_rejects_paid_training_schemes():
    res = evaluate_job_deterministically(
        company_name="NEWTO TRAINING LIMITED", title="Junior / Trainee AI Data Engineer", location="Leeds"
    )
    assert res.reject_reason == "training_scheme"
    res = evaluate_job_deterministically(
        company_name="Acme Careers", title="Trainee Software Developer", location="UK",
        description="No experience required - full training provided and a job guarantee.",
    )
    assert res.reject_reason == "training_scheme"


def test_overseas_title_beats_uk_company_address():
    res = evaluate_job_deterministically(
        company_name="Snowplow Analytics", title="Applied AI Engineer, CTO Office Massachusetts",
        location="", default_uk_location=True,
    )
    assert res.matched is False and res.reject_reason == "non_uk_location"
    ok = evaluate_job_deterministically(
        company_name="Snowplow Analytics", title="Applied AI Engineer, CTO Office United Kingdom",
        location="", default_uk_location=True,
    )
    assert ok.matched is True


def test_canonical_key_collapses_city_and_year_variants():
    a = make_canonical_key("LSEG", "Engineering Graduate Programme (Edinburgh)")
    b = make_canonical_key("LSEG Ltd", "Engineering Graduate Programme - Edinburgh 2027")
    assert a == b
    assert a != make_canonical_key("LSEG", "Data Graduate Programme")


def test_normalizes_tracker_dates():
    assert normalize_date_text("11 November 2026, 2:17 pm IST") == "2026-11-11"
    assert normalize_date_text("By 29 October 2026") == "2026-10-29"
    assert normalize_date_text("2026-10-20T09:00:00") == "2026-10-20"
    assert normalize_date_text("20/10/2026") == "2026-10-20"
    assert normalize_date_text("Dec 3") == "2026-12-03"
    assert normalize_date_text("someday") == ""


def test_generic_email_does_not_downgrade_rejection(tmp_path: Path):
    db_file = tmp_path / "t.db"
    init_db(db_file)
    with db_session(db_file) as conn:
        base = {"company_name": "Monzo", "role_title": "Graduate Backend Engineer", "source": "gmail"}
        upsert_application(conn, {**base, "status": "rejected"})
        upsert_application(conn, {**base, "status": "acknowledged"})
        assert conn.execute("SELECT status FROM applications").fetchone()[0] == "rejected"
        upsert_application(conn, {**base, "status": "offer"})
        assert conn.execute("SELECT status FROM applications").fetchone()[0] == "offer"


def test_detects_embedded_and_new_job_platforms():
    cases = {
        '<script src="https://boards.greenhouse.io/embed/job_board/js?for=gocardless"></script>': ("greenhouse", "gocardless"),
        '<a href="https://acme.workable.com/">Jobs</a>': ("workable", "acme"),
        '<a href="https://www.teamtailor.com/?utm_campaign=poweredby&amp;utm_content=careers.acme.co.uk">': ("teamtailor", "careers.acme.co.uk"),
        '<a href="https://coreuk.bamboohr.com/careers">': ("bamboohr", "coreuk"),
        '<a href="https://ctidigital.pinpointhq.com/opportunities">': ("pinpoint", "ctidigital"),
        '<link href="https://careers-analytics.recruitee.com"><a href="https://acme.recruitee.com/">': ("recruitee", "acme"),
        '<a href="https://torchbox.jobs.personio.com/">': ("personio", "torchbox.jobs.personio.com"),
        '<link href="https://assets-cdn.breezy.hr/x.css"><a href="https://streamhub.breezy.hr/">': ("breezy", "streamhub"),
        '<a href="https://ats.rippling.com/en-GB/netwrix-corporation/jobs?page=0">': ("rippling", "netwrix-corporation"),
    }
    for html, (ats, slug) in cases.items():
        got = _detect_ats_in_html(html)
        assert got is not None and (got["ats_type"], got["ats_slug"]) == (ats, slug), html
    assert _detect_ats_in_html('<a href="https://app.teamtailor.com/login">') is None


def test_slug_lookup_identity_rules():
    from backend.scrapers.slug_probe import _names_match, slug_candidates

    assert _names_match("SNOWFLAKE COMPUTING U.K. LIMITED", "Snowflake", exact=True)
    assert _names_match("MONZO BANK LIMITED", "Monzo", exact=True)
    assert not _names_match("GENESIS COMMUNICATIONS LIMITED", "Genesis", exact=True)
    assert not _names_match("MERCURY DIGITAL ASSETS LIMITED", "Mercury", exact=True)
    assert not _names_match("ICON CLINICAL (UK) LIMITED", "Icon", exact=True)
    # first word alone is weak unless it's an invented brand word; own domain label is strong
    assert ("icon", False) not in slug_candidates("ICON CLINICAL (UK) LIMITED")
    assert ("monzo", True) in slug_candidates("MONZO BANK LIMITED", "https://monzo.com")
    assert dict(slug_candidates("RAY TECHNOLOGIES LTD")).get("ray") is False


def test_accepts_grad_scheme_and_developer_titles():
    from backend.filter_rules import classify_role_cluster

    accept = (
        "2027 Software Engineering Graduate",
        "Software/Infrastructure Graduate - 2027 - London",
        "Technology Graduate 2027",
        "AI Engineering Graduate",
        "Technical Graduate - Data Analysis & Data Science 2027",
        "Cloud Operations & Infrastructure Graduate",
        "Graduate Quantitative Developer",
        ".NET Developer, Graduate / Junior",
        "Graduate Software Design Engineer",
        "Junior Test Automation Engineer",
        "Graduate / Junior Developer, Python, Linux, C#, Java - London",
    )
    for t in accept:
        assert classify_role_cluster(t)[0], t
    reject = (
        "Graduate Transport Planner - Data & Modelling",
        "Graduate Finance Programme - Data, Digital & AI",
        "Graduate Civil Engineer",
        "Graduate Electronics Engineer – (2027 start)",
        "Junior Ai Stylist (6 month FTC)",
        "Graduate Recruitment Consultant – Technology Recruitment",
        "Associate Curriculum Developer",
        "Intern Software Developer - London - 2027",
        "2027 Technology Developer Graduate Apprenticeship Programme Glasgow",
        "Senior Software Engineer I",
    )
    for t in reject:
        assert not classify_role_cluster(t)[0], t


def test_security_cleared_roles_flagged_no_sponsorship():
    res = evaluate_job_deterministically(
        company_name="Deloitte", title="Graduate - Security Cleared Government & Public Sector - AI & Data",
        location="London", default_uk_location=True,
    )
    assert res.matched and res.sponsorship_signal == "explicit_no"


def test_grad_title_rule_vetoes_non_tech_programmes():
    from backend.filter_rules import classify_role_cluster

    for t in (
        "Non-Technical Graduate",
        "2027 Industrial Process Engineering Graduate",
        "Graduate Analyst - Strategic Supplier Management, IT & Digital",
        "Graduate Risk & Assurance Analyst (AI & Digital Controls), IT",
        "Graduate Technical Business Analyst, Birmingham, 2026",
        "Technology Sales Graduate Programme",
        "Digital Marketing Graduate Scheme",
        "Junior Marketing Specialist - AI Automation",
        "Engineering Graduate Scheme (Manufacturing)",
    ):
        assert not classify_role_cluster(t)[0], t
    assert classify_role_cluster("2027 Development Operations Engineering Graduate")[0]
    assert classify_role_cluster("Graduate Software Engineer, Marketing Platform")[0]
    software_track = evaluate_job_deterministically(
        company_name="Example", title="Engineering Graduate Programme", location="Edinburgh",
        description="Join our teams delivering software to customers.",
    )
    assert software_track.matched


def test_citizenship_requirements_mean_no_sponsorship():
    for text in (
        "Please note: We can only hire U.K. citizens for this position.",
        "This role is open to UK citizens only.",
        "Applicants must be a British citizen.",
        "British citizenship required due to client contracts.",
        "Candidates must hold U.K citizenship.",
    ):
        res = evaluate_job_deterministically(
            company_name="Synack", title="Graduate Software Engineer", location="London, UK", description=text,
        )
        assert res.sponsorship_signal == "explicit_no", text
    ok = evaluate_job_deterministically(
        company_name="Monzo", title="Graduate Software Engineer", location="London, UK",
        description="You'll need a UK national insurance number once you start.",
    )
    assert ok.sponsorship_signal != "explicit_no"


def test_greenhouse_fetcher_reads_application_questions():
    import asyncio
    import httpx
    from backend.scrapers.ats import _fetch_greenhouse

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jobs") or "content=true" in str(request.url):
            return httpx.Response(200, json={"jobs": [
                {"id": 1, "title": "Graduate Software Engineer", "location": {"name": "London"}, "content": "Build things."},
                {"id": 2, "title": "Account Executive", "location": {"name": "London"}, "content": "Sell things."},
            ]})
        assert "/jobs/1" in request.url.path  # only role-matching postings get the extra call
        return httpx.Response(200, json={"questions": [{"label": "We can only hire U.K. citizens for this position."}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await _fetch_greenhouse(client, {"id": 7, "name": "Synack", "ats_slug": "synack", "is_uk_sponsor": 0})

    jobs = asyncio.run(run())
    assert "only hire U.K. citizens" in jobs[0]["description"]
    assert "citizens" not in jobs[1]["description"]


def test_rejects_graduate_train_and_place_firms():
    for firm in ("mthree", "FDM Group", "Sparta Global"):
        res = evaluate_job_deterministically(company_name=firm, title="Junior Software Developer", location="London, UK")
        assert res.matched is False and res.reject_reason == "training_scheme", firm
