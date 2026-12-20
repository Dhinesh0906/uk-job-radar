from __future__ import annotations

import asyncio
import json

import httpx

from backend import db
from backend.filter_rules import employer_location_scope, evaluate_job_deterministically
from backend.scrapers import resolve_links, sponsor_research, structured_leads
from backend.scrapers.discover import _probe_single_company
from backend.scrapers.posting import Posting, verify_posting
from backend.scrapers.resolve_links import Resolution, apply_resolution, update_from_complete_boards
from backend.scrapers.vacancy_identity import posting_employer_matches, posting_key, titles_match


def test_authoritative_location_and_requisition_identity():
    assert employer_location_scope("London, Ontario, Canada") == "non_uk"
    assert employer_location_scope("Munich - Berlin - London - Paris") == "uk"
    assert employer_location_scope("Remote") == "unknown"
    assert employer_location_scope("Cambridge", ("US",)) == "non_uk"
    assert employer_location_scope("Remote: Argentina") == "non_uk"
    assert not titles_match("Graduate Software Engineer 2027", "Senior Software Engineer 2025")
    assert not titles_match("Graduate Software Engineer 2027", "Graduate Software Engineer 2026")
    assert posting_key("https://careers.example.com/open?id=1&gh_jid=22") == posting_key(
        "https://job-boards.greenhouse.io/acme/jobs/22?gh_src=x"
    )
    assert posting_key("https://apply.workable.com/acme/j/AA123/") != posting_key("https://apply.workable.com/acme/j/BB124/")


def test_verifier_reads_workable_country_and_rejects_closed_redirect():
    def handler(request):
        url = request.url
        if url.host == "job-boards.greenhouse.io" and url.path.endswith("/44"):
            return httpx.Response(302, headers={"Location": "/example?error=true"})
        if url.host == "job-boards.greenhouse.io":
            return httpx.Response(200, text="<h1>All jobs</h1>")
        if url.host == "boards-api.greenhouse.io":
            return httpx.Response(503)
        if "/api/" in url.path:
            return httpx.Response(200, json={"title": "Junior AI Engineer", "locations": [
                {"country": "Spain", "countryCode": "ES"}, {"country": "United States", "countryCode": "US"}
            ]})
        return httpx.Response(200, text="<title>Junior AI Engineer</title>")

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            workable = await verify_posting(client, "https://apply.workable.com/example/j/AA123/")
            closed = await verify_posting(client, "https://job-boards.greenhouse.io/example/jobs/44")
        assert workable.state == "open" and workable.scope == "non_uk"
        assert closed.state == "closed" and "missing-posting flag" in closed.evidence

    asyncio.run(check())


def test_transient_and_partial_fetch_preserve_state_and_applied_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "freshness.db")
    db.init_db()
    with db.db_session() as conn:
        cid = conn.execute(
            "INSERT INTO companies(name,name_norm,ats_type,ats_slug,created_at) VALUES ('Example','example','greenhouse','example','x')"
        ).lastrowid
        for status, job_id in [("new", 1), ("applied", 2)]:
            conn.execute("""INSERT INTO jobs (id,dedup_key,company_id,company_name,company_norm,title,title_norm,
                apply_url,source,external_id,discovered_at,last_seen_at,status,vacancy_state)
                VALUES (?,?,?,'Example','example','Graduate Software Engineer','graduate software engineer',
                ?, 'greenhouse',?,'x','x',?,'open')""",
                (job_id, str(job_id), cid, f"https://job-boards.greenhouse.io/example/jobs/{job_id}", f"gh_{job_id}", status))
        active = dict(conn.execute("SELECT * FROM jobs WHERE id=1").fetchone())
        applied = dict(conn.execute("SELECT * FROM jobs WHERE id=2").fetchone())

    assert apply_resolution(active, Resolution("transient", "HTTP 429")) == "transient"
    apply_resolution(applied, Resolution("closed", "HTTP 410", Posting("closed", applied["apply_url"], "HTTP 410")))
    with db.db_session() as conn:
        snapshot = [{"id": cid, "ats_type": "greenhouse"}]
        assert update_from_complete_boards(conn, snapshot, {}, [], "2026-12-16") == 0
        assert [tuple(row) for row in conn.execute("SELECT status,vacancy_state,vacancy_check_error FROM jobs ORDER BY id")] == [
            ("new", "open", "HTTP 429"), ("applied", "open", ""),
        ]
        assert update_from_complete_boards(conn, snapshot, {cid: 0}, [], "2026-12-16") == 1
        assert [tuple(row) for row in conn.execute("SELECT status,vacancy_state FROM jobs ORDER BY id")] == [
            ("ignored", "closed"), ("applied", "open"),
        ]


def test_discovery_continues_after_wrong_domain_and_joins_nested_links():
    def handler(request):
        url = request.url
        if url.host == "examplelabs.co.uk":
            return httpx.Response(200, text="<title>Buy this domain</title>")
        if url.host == "examplelabs.com" and url.path == "/":
            return httpx.Response(302, headers={"Location": "/company/uk/index.html"})
        if url.path == "/company/uk/index.html":
            return httpx.Response(200, text="<title>Example Labs</title><a href='jobs'>Careers</a>")
        if url.path == "/company/uk/jobs":
            return httpx.Response(200, text="<title>Example Labs Jobs</title><a href='https://job-boards.greenhouse.io/examplelabs/jobs/88'>Jobs</a>")
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
            return await _probe_single_company(client, {"id": 1, "name_norm": "example labs", "is_uk_sponsor": 1})
    result = asyncio.run(go())
    assert result["discover_status"] == "ats_found"
    assert result["careers_url"] == "https://examplelabs.com/company/uk/jobs"


def test_role_auth_evidence_stays_separate_from_sponsor_licence():
    details = dict(company_name="Example", title="Graduate Software Engineer", location="London", is_uk_sponsor_company=True)
    refused = evaluate_job_deterministically(**details, description="Visa sponsorship is not available for this role.")
    assert refused.sponsorship_signal == refused.work_authorisation_signal == "explicit_no"
    assert "not available" in refused.work_authorisation_evidence
    silence = evaluate_job_deterministically(**details)
    assert silence.sponsorship_signal == "licensed_sponsor"
    assert silence.work_authorisation_signal == "unknown"
    vetting = evaluate_job_deterministically(**details, description="Security clearance will be assessed before joining.")
    assert vetting.sponsorship_signal == "licensed_sponsor"
    assert vetting.work_authorisation_signal == "unknown"
    cleared = evaluate_job_deterministically(**details, description="You must hold active security clearance.")
    assert cleared.work_authorisation_signal == "explicit_no"


def test_oracle_requires_a_live_matching_requisition_and_deduplicates_career_site_aliases():
    origin = "https://ebet.fa.em3.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1"
    canonical = "https://jobs.comparethemarketcareers.com/en/sites/CX_1"

    def handler(request):
        if "/hcmRestApi/" not in request.url.path:
            return httpx.Response(200, text="<title>Candidate Experience site</title>")
        finder = request.url.params["finder"]
        items = [] if 'Id="9999"' in finder else [{
            "Id": "100444", "Title": "Software Engineering Graduate", "PrimaryLocation": "London",
            "PrimaryLocationCountry": "GB", "ExternalPostedStartDate": "2026-12-01",
            "ExternalDescriptionStr": "<p>Join Compare the Market to write and test software.</p>",
        }]
        return httpx.Response(200, json={"items": items})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            live = await verify_posting(client, origin + "/jobs/preview/100444")
            gone = await verify_posting(client, canonical + "/job/9999")
        assert live.state == "open" and live.scope == "uk"
        assert live.url == canonical + "/job/100444"
        assert posting_key(live.url) == posting_key(origin + "/requisitions/preview/100444?utm_source=example")
        assert gone.state == "closed"

    asyncio.run(check())


def test_bcu_source_uses_only_its_open_uk_graduate_roles_with_employer_links():
    open_role = {"id": "job1", "title": "Graduate Software Engineer", "type": "GRADUATE", "status": "OPEN",
                 "location": "Manchester", "company": {"name": "Example"},
                 "applyUrl": "https://careers.example.org/job/1"}
    rows = [
        open_role,
        {**open_role, "id": "job2", "applyUrl": "https://linkedin.com/jobs/view/1"},
        {**open_role, "id": "job3", "deadline": "$D2026-12-01T23:59:00Z"},
        {**open_role, "id": "job4", "location": "London, Ontario"},
        {**open_role, "id": "job5", "type": "INTERNSHIP"},
    ]
    frame = json.dumps([1, json.dumps(rows, separators=(",", ":"))])
    html = f"<script>self.__next_f.push({frame})</script>".encode()
    leads = structured_leads.parse_bcu(html, "2026-12-17")
    assert [(lead.company, lead.url) for lead in leads] == [("Example", "https://careers.example.org/job/1")]


def test_greenwich_gradjobs_takes_employer_links_from_open_cards():
    def card(status, url):
        return f"""<article class="scheme-card">
          <h2 class="card-title">Example Labs</h2><p class="card-subtitle">Graduate Software Engineer</p>
          <span class="badge">{status}</span><p class="mb-1 small text-muted">Bristol, UK</p>
          <a class="btn-primary" href="{url}">Apply on employer site</a>
        </article>"""

    html = (card("Open", "https://careers.example.org/job/11")
            + card("Not yet open", "https://careers.example.org/job/12")
            + card("Open", "https://www.targetjobs.co.uk/jobs/13")).encode()
    assert [lead.url for lead in structured_leads.parse_gre_gradjobs(html)] == ["https://careers.example.org/job/11"]


def test_workday_country_and_legal_employer_evidence():
    url = "https://examplelabs.wd1.myworkdayjobs.com/en-US/Careers/job/Office/Graduate_R123"

    def handler(request):
        if "/wday/cxs/" not in request.url.path:
            return httpx.Response(200, text="<title>Workday careers</title>")
        return httpx.Response(200, json={"hiringOrganization": "908000 Example Labs UK Limited", "jobPostingInfo": {
            "title": "Graduate Software Engineer", "jobReqId": "R123", "canApply": True,
            "location": "1 Churchill Place", "country": {"descriptor": "United Kingdom"},
            "startDate": "2026-12-01", "postedOn": "Posted 16 Days Ago",
        }})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            vacancy = await verify_posting(client, url)
        assert vacancy.state == "open" and vacancy.scope == "uk"
        assert vacancy.posted_at == "2026-12-01"
        assert vacancy.company == "Example Labs UK Limited"
        assert posting_employer_matches("Example Labs", vacancy.company, vacancy.url)
        assert not posting_employer_matches("Another Company", vacancy.company, vacancy.url)

    asyncio.run(check())


def test_research_retries_due_leads_and_prioritises_the_untouched_backlog(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "research.db")
    db.init_db()
    with db.db_session() as conn:
        for job_id, status in [(1, "new"), (2, "saved"), (3, "applied")]:
            conn.execute(
                """INSERT INTO jobs(id,dedup_key,company_name,company_norm,title,title_norm,
                                    apply_url,source,discovered_at,last_seen_at,status,vacancy_state)
                   VALUES(?,?,'Example','example','Graduate Software Engineer','graduate software engineer',
                          ?,'gradcracker',?, 'x',?,'unresolved')""",
                (job_id, str(job_id), f"https://www.gradcracker.com/jobs/{job_id}", f"2026-12-0{job_id}", status),
            )
    due, _, _ = resolve_links._tracked_rows(20, 0, False, research=True)
    assert [row["id"] for row in due] == [1, 2]
    resolve_links._record_research_attempt(due[0], "active_attempt")
    resolve_links._record_research_attempt(due[0], "unresolved")
    due, _, _ = resolve_links._tracked_rows(20, 0, False, research=True)
    assert [row["id"] for row in due] == [2]
    with db.db_session() as conn:
        retry = conn.execute("SELECT attempts,last_outcome FROM vacancy_research WHERE job_id=1").fetchone()
        assert tuple(retry) == (1, "unresolved")
        conn.execute("UPDATE vacancy_research SET next_check_at='2000-01-01' WHERE job_id=1")
    due, _, _ = resolve_links._tracked_rows(20, 0, False, research=True)
    assert [(row["id"], row["research_attempts"]) for row in due] == [(2, 0), (1, 1)]
    with db.db_session() as conn:
        conn.execute(
            """UPDATE jobs SET source='workday', discovered_at=?,
                   apply_url='https://example.wd3.myworkdayjobs.com/en-US/Careers/job/London/Test_R123'
               WHERE id=2""",
            (db.utcnow_iso(),),
        )
    due, _, _ = resolve_links._tracked_rows(20, 0, False, research=True)
    assert [(row["id"], row["source"]) for row in due] == [(1, "gradcracker"), (2, "workday")]


def test_sponsor_research_only_saves_verified_uk_early_career_roles(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "sponsors.db")
    db.init_db()
    monkeypatch.setattr(sponsor_research, "sponsor_register_names", lambda: frozenset({"example labs"}))
    base = "https://job-boards.greenhouse.io/examplelabs/jobs/"
    fixtures = [
        ("Example Labs Ltd", "Graduate Software Engineer", "London, UK", ""),
        ("Example Labs Ltd", "Junior Software Engineer", "London, Ontario", ""),
        ("Example Labs Ltd", "Senior Software Engineer", "London, UK", ""),
        ("Example Labs Ltd", "Graduate Software Engineer", "London, UK", "Visa sponsorship is not available."),
        ("Example Labs Software Ltd", "Graduate Data Engineer", "London, UK", ""),
        ("Example Labs Ltd", "Graduate Marketing Analyst", "London, UK", ""),
    ]

    async def search(*args):
        return [{"url": base + str(i)} for i in range(len(fixtures))]

    async def verify(client, url):
        brand, title, location, description = fixtures[int(url.rsplit("/", 1)[-1])]
        return Posting("open", url, "Public employer API", brand, title, location, description=description)

    monkeypatch.setattr(sponsor_research, "indexed_search", search)
    monkeypatch.setattr(sponsor_research, "verify_posting", verify)
    jobs, stats = asyncio.run(sponsor_research.find_sponsor_vacancies(query_budget=1))
    assert [job["apply_url"] for job in jobs] == [base + "0"]
    assert stats["candidates"] == 6 and stats["verified"] == 1
    with db.db_session() as conn:
        assert sponsor_research.save_research_boards(conn, jobs) == 1
        assert sponsor_research.save_research_boards(conn, jobs) == 0
        sponsor_research.save_research_cursor(conn, stats)
        assert db.get_meta(conn, "sponsor_research_query_cursor") == "1"
        assert jobs[0]["company_id"]


def test_structured_feeds_verify_employers_and_exclude_historical_roles(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "structured.db")
    db.init_db()
    monkeypatch.setattr(structured_leads, "sponsor_register_names", lambda: frozenset({"example labs"}))
    base = "https://job-boards.greenhouse.io/examplelabs/jobs/"
    rows = [
        ("Graduate Software Engineer", "London", ""),
        ("Junior Data Engineer", "Edinburgh", ""),
        ("Graduate Marketing Analyst", "London", ""),
        ("Graduate Software Engineer", "Boston, United States", ""),
        ("Data Engineer", "London", "Suitable for recent graduates."),
    ]
    fixture = {"jobs": [
        {"t": title, "c": "Example Labs Ltd", "l": loc, "u": base + str(i), "sp": "Example Labs Ltd", "d": description}
        for i, (title, loc, description) in enumerate(rows)
    ]}

    async def fetch(client, source):
        return structured_leads.parse_feed(source, fixture) if source == "sponsor_scout" else []

    async def verify(client, url):
        index = int(url.rsplit("/", 1)[1])
        title, location, description = rows[index]
        return Posting("open", url, "Public employer API", "Example Labs Ltd", title, location,
                       description=description, posted_at="2018-11-23" if index == 1 else "")

    monkeypatch.setattr(structured_leads, "_fetch", fetch)
    monkeypatch.setattr(structured_leads, "verify_posting", verify)
    jobs, boards, stats = asyncio.run(structured_leads.find_structured_vacancies())
    assert [job["title"] for job in jobs] == ["Graduate Software Engineer", "Data Engineer"]
    assert all(job["is_uk_sponsor_company"] for job in jobs)
    assert stats["checks"]["stale_publication"] == 1
    assert len(boards) == 1 and boards[0]["research_board"] == ("greenhouse", "examplelabs")
    with db.db_session() as conn:
        structured_leads.save_structured_cursor(conn, stats)
        assert db.get_meta(conn, "structured_board_cursor") == "greenhouse|examplelabs"
    repeated, _, counts = asyncio.run(structured_leads.find_structured_vacancies(board_budget=0))
    assert not repeated and counts["jobs_checked"] == 0 and counts["cooling_down"] == 3
