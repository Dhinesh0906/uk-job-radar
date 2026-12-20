"""Live Chrome, isolated routes, no external messages, submissions or API calls."""

import json
import sqlite3
from contextlib import contextmanager
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from backend.autoapply import gemini, intent, markets, observation, runner, service
from backend.autoapply.context import ApplyContext
from backend.autoapply.form import Question
from backend.autoapply.gemini_flow import GeminiJourney, parse

BASE = "https://jobs.example.invalid/careers/12345"
HEAD = "<h1>Graduate Software Developer</h1><h2>Example Software</h2><p>Location: Canada</p>"
FORM = (
    HEAD
    + """<form action="/review" method="post">
<label>First name<input required name=first></label>
<label>Email<input type=email required name=mail></label>
<label>Will you require sponsorship?<select required name=visa onchange="document.querySelector('#more').hidden=false"><option value="">Select</option><option>Yes</option><option>No</option></select></label>
<div hidden id="more"><label>Is your latest citizenship or permanent residence in Germany or France?
<select name=follow required><option value="">Choose</option><option>Yes</option><option>No</option></select></label></div>
<button>Review application</button></form>"""
)
REVIEW = (
    HEAD
    + '<h2>Review your application</h2><form action="/thank-you" method=post><button>Submit application</button></form>'
)


@pytest.fixture(scope="module")
def chrome():
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=True)
        yield b
        b.close()


@pytest.fixture
def candidate(monkeypatch):
    monkeypatch.setenv("TARGET_COUNTRIES", "CA,GB,IE,DE,FR,SG")
    return ApplyContext(
        job=dict(
            id=123,
            title="Graduate Software Developer",
            company_name="Example Software",
            apply_url=BASE,
            location="Canada",
        ),
        answers=markets.scoped_answers(
            dict(first_name="Jane", email="jane@example.invalid", consent_data_processing="Yes"), "CA"
        ),
        country_code="CA",
        cv_kind="Backend",
        cv_path="",
        cv_text="Computer Science",
        answer_bank_text="Candidate information",
        job_description="Graduate role in Toronto",
    )


@pytest.fixture
def portal(chrome, tmp_path, candidate):
    b = chrome.new_context(service_workers="block")
    requests = []
    html = {"/careers/12345": FORM, "/review": REVIEW, "/thank-you": "Your application has been received."}

    def serve(route):
        u = urlsplit(route.request.url)
        if u.hostname != "jobs.example.invalid" or u.path not in html:
            return route.abort()
        requests.append((u.path, route.request.post_data))
        route.fulfill(status=200, content_type="text/html", body=html[u.path])

    b.route("**/*", serve)
    pg = b.new_page()
    pg.set_default_timeout(2400)
    flow = GeminiJourney(candidate, tmp_path, lambda _: None)
    yield flow, pg, html, requests
    b.close()


@pytest.mark.parametrize(
    "mode", ["confirm", "preview", "no_receipt", "disagree", "timeout", "changed", "audit_fails"]
)
def test_conditional_questions_and_one_shot_delivery(mode, portal, tmp_path, monkeypatch):
    flow, page, html, requests = portal
    flow.allow_submit = mode != "preview"
    if mode == "no_receipt":
        html["/thank-you"] = "<h1>Thank you</h1>"
    photos = []

    def model(prompt, image, **kwargs):
        assert image.startswith(b"\xff\xd8")
        photos.append(image)
        assert "jane@example.invalid" not in prompt.lower()
        if "blank tab" in prompt:
            return {"action": "open", "destination": "vacancy"}
        if mode == "timeout":
            raise RuntimeError("unavailable")
        if "Independently solve" in prompt:
            assert "latest_country" in prompt and "us_status" not in prompt
            return {"value": "Yes" if mode == "disagree" else "No"}
        if "strict auditor" in prompt:
            assert "Germany or France" in prompt and "sponsorship" in prompt
            return {} if mode == "audit_fails" else {"problems": []}
        info = json.loads(prompt.split("Observation:\n")[-1])
        if "Feedback: " in prompt and (
            "did not independently" in prompt
            or "Independent Gemini review:" in prompt
            or "form changed while" in prompt
        ):
            return {"action": "stop", "reason": "Review needed"}
        if info["sending_started"]:
            if mode == "no_receipt":
                assert not info["new_receipt_evidence"]
            return {"action": "confirmed"}
        for f in info["fields"]:
            if f["verified"]:
                continue
            if mode == "changed":
                page.locator("input[name=first]").evaluate(
                    "e=>e.parentElement.firstChild.textContent='Reference name'"
                )
            if f.get("evidence"):
                assert f["evidence"] == ["latest_country"]
                return {"action": "answer", "id": f["id"], "value": "No"}
            assert f.get("source"), f
            return {"action": "answer", "id": f["id"], "source": f["source"]}
        button = next(c for c in info["buttons"] if c["kind"] in ("next", "final"))
        return {"action": button["kind"], "id": button["id"]}

    monkeypatch.setattr(gemini, "vision_json", model)
    if mode == "timeout":
        with pytest.raises(gemini.Unavailable):
            flow.start(page, BASE)
        assert len(requests) == 1
        return
    result = flow.start(page, BASE)
    assert len(list(tmp_path.glob("vision-*.jpg"))) == len(photos)
    if mode in {"changed", "disagree"}:
        assert result == "needs_you" and len(requests) == 1
        assert not page.locator(
            "select[name=follow]" if mode == "disagree" else "input[name=first]"
        ).input_value()
        assert any(r.get("event") == "Decision declined" for r in flow.history)
        return
    assert len(requests) >= 2, flow.history[-5:]
    assert "visa=Yes" in requests[1][1] and "follow=No" in requests[1][1]
    if mode in ("preview", "audit_fails"):
        assert result == ("ready_for_review" if mode == "preview" else "needs_you"), flow.history[-4:]
        assert len(requests) == 2 and not (tmp_path / "submission.json").exists()
        return
    assert result == ("applied" if mode == "confirm" else "needs_you"), flow.history[-4:]
    assert len(requests) == 3
    assert json.loads((tmp_path / "submission.json").read_text())["state"] == (
        "confirmed" if mode == "confirm" else "pending"
    )
    assert flow.drive(page) == "needs_you" and len(requests) == 3
    stats = service.attempt_progress(str(tmp_path))
    assert stats["required_verified"] == stats["required"] == 4


@pytest.mark.parametrize(
    "label",
    [
        "Have you ever had citizenship or permanent residence in another country?",
        "Does your spouse hold US citizenship?",
        "Are you related to any government official?",
        "I have read and agree to this privacy notice",
        "I certify that all answers are accurate",
        "If you have dual citizenship please list both countries",
    ],
)
def test_unsupported_claims_are_not_reused(candidate, label):
    q = Question("q0", "checkbox", label, required=True, options=[label])
    assert intent.constraint(q, candidate).reason
    candidate.verified_questions[label] = "Yes"
    assert intent.constraint(q, candidate).value == "Yes"


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Are you a US citizen or lawful permanent resident?", "us_status"),
        (
            "Is the most recent country of your citizenship or permanent residency one of the following?",
            "latest_country",
        ),
        ("Which nation was your last country of citizenship or permanent residence?", "latest_country"),
    ],
)
def test_applicant_evidence_by_meaning(candidate, label, expected):
    assert intent.constraint(Question("q2", "radio", label, required=True), candidate).evidence == (expected,)


@pytest.mark.parametrize(
    "url",
    ["https://github.com/jobs/a", "https://www.gradcracker.com/x", "https://www.jobbank.gc.ca/jobsearch/one"],
)
def test_board_must_identify_a_direct_vacancy(candidate, url):
    job = dict(candidate.job, apply_url=url, vacancy_state="unresolved")
    assert observation.needs_handoff(job) and not observation.trusted(job, url)
    destination = "https://jobs.lever.co/example/123"
    for company, loc, ok in [
        ("Example Software", "Canada", True),
        ("Different employer", "Canada", False),
        ("Example Software", "Boston, USA", False),
    ]:
        assert observation.employer_evidence(job, f"{company}\nLocation: {loc}", destination, "CA") == ok


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "click", "id": "q1"},
        {"action": "answer", "id": "q1", "url": "x"},
        [{"action": "final", "id": "b1"}],
        {"action": "final", "id": "#submit"},
    ],
)
def test_no_arbitrary_actions(payload):
    with pytest.raises(intent.Rejected):
        parse(payload)


def test_local_photo_archive(portal, tmp_path, monkeypatch):
    flow, page, _, _ = portal
    folder = tmp_path / "123-20261010-120101"
    folder.mkdir()
    flow.camera.directory = folder
    page.goto(BASE)
    pic = flow.camera.capture(page)
    flow.camera.record(pic, page, "executed", action="answer")
    monkeypatch.setattr(runner, "RUNS_DIR", tmp_path)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    service.ensure_tables(db)
    db.execute(
        "insert into apply_attempts(run_id,job_id,company_name,title,started_at,run_dir) values (1,123,'Demo','Testing','',?)",
        (str(folder),),
    )

    @contextmanager
    def database():
        yield db

    monkeypatch.setattr(service, "db_session", database)
    app = FastAPI()
    app.include_router(service.router)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 4242)) as c:
        url = "/api/auto-apply/attempts/1/vision"
        assert c.get(url).json() == {"steps": [{"step": 1, "state": "executed", "action": "answer"}]}
        assert c.get(url, headers={"Origin": "https://example.invalid"}).status_code == 403
        response = c.get(url + "/1")
        assert response.content == pic.image and "no-store" in response.headers["cache-control"]
        path = folder / "vision-0001.jpg"
        path.write_bytes(pic.image + b"x")
        assert c.get(url + "/1").status_code == 404
        path.unlink()
        path.symlink_to(tmp_path / "vision.jsonl")
        assert c.get(url + "/1").status_code == 404
    db.close()


@pytest.mark.parametrize(
    "label",
    [
        "Se SÌ, che tipo di visto o permesso di lavoro ti consente di lavorare in Italia?",
        "If yes, which visa or work permit do you use?",
        "Si oui, quel type de permis de travail avez-vous ?",
        "Do you currently have the legal right to reside in Portugal?",
        "Ricopri attualmente incarichi presso la Pubblica Amministrazione?",
    ],
)
def test_foreign_permit_detail_and_unrelated_rights(candidate, label):
    q = Question("q2", "textarea", label, required=True)
    assert intent.constraint(q, candidate).reason
    assert markets.work_answer(label, candidate.answers) is None


def test_current_location_is_separate_from_permission(candidate):
    candidate.answers["country"] = "India"
    q = Question("q0", "radio", "Where are you located?", options=["Sofia", "Bulgaria", "Other"])
    assert intent.constraint(q, candidate).evidence == ("home_country",)
    q = Question(
        "q1",
        "radio",
        "Are you eligible to work in this location?",
        options=["Yes, I have a Citizenship", "Yes, I have a Visa", "No, I would require Visa support"],
    )
    assert intent.constraint(q, candidate).value == q.options[2]
    q = Question(
        "q2",
        "radio",
        "Hai il diritto di lavorare nel paese menzionato nella descrizione del ruolo?",
        options=["Si", "Ho bisogno di supporto da parte dell'azienda", "No"],
    )
    assert intent.constraint(q, candidate).value == "No"


def test_bad_id_is_rejected_and_live_ids_returned(portal, monkeypatch):
    flow, page, _, requests = portal
    page.goto(BASE)
    flow.page = page
    obs = observation.read(flow)
    monkeypatch.setattr(gemini, "vision_json", lambda *a, **kw: dict(action="answer", id="first"))
    with pytest.raises(intent.Rejected, match="Field IDs: q0"):
        flow.decide(obs, flow.camera.capture(page))
    assert not page.locator("input[name=first]").input_value() and len(requests) == 1


def test_consent_in_description_is_vacancy_specific(candidate):
    q = Question(
        "q1",
        "radio",
        "Data Consent",
        description="By submitting your application, you confirm you have read and understood the privacy notice.",
        options=["I agree", "No, I do not agree"],
    )
    assert intent.constraint(q, candidate).reason


def test_prune_keeps_web_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "RUNS_DIR", tmp_path)
    d = tmp_path / "123-20261010-120101"
    d.mkdir()
    (d / "submission.json").write_text('{"state":"confirmed"}')
    (d / "vision.jsonl").write_text(
        json.dumps(dict(step=2, sha256="0" * 64, state="executed", action="confirmed"))
    )
    for i in (1, 2):
        (d / f"vision-{i:04d}.jpg").touch()
    assert service.prune_old_runs(days=-1) == 1
    assert (d / "vision-0002.jpg").is_file()


def test_status_question_with_employer_preamble(candidate):
    label = (
        "We may need to obtain an export license if you are hired. "
        "For export controls, are you a U.S. citizen, Green Card holder or protected individual?"
    )
    assert intent.constraint(Question("q5", "combobox", label), candidate).evidence == ("us_status",)
    assert not markets.status_sources("Do you hold a US export license or US citizenship?", candidate.answers)
    follow = "If you answered no to the preceding question, is your most recent citizenship or permanent residency in one of the listed countries?"
    assert intent.constraint(Question("q6", "combobox", follow), candidate).evidence == ("latest_country",)


@pytest.mark.parametrize("state", ["pending", "confirmed"])
def test_receipt_wait_does_not_duplicate_the_last_step(tmp_path, state):
    steps = []
    for count, verified, required in [(13, 11, 6), (8, 7, 6)]:
        stats = dict(fields=count, verified=verified, required=required, required_verified=required)
        steps.append(dict(event="Verified form", **stats))
    steps.extend([dict(event="Gemini inspecting the page", **stats)] * 3)
    if state == "confirmed":
        steps.extend(
            [
                dict(event="Gemini inspecting the page", fields=0),
                dict(event="Employer confirmed web application"),
            ]
        )
    (tmp_path / "steps.json").write_text(json.dumps(steps))
    (tmp_path / "submission.json").write_text(json.dumps(dict(state=state)))
    p = service.attempt_progress(str(tmp_path))
    assert (p["required_verified"], p["required"], p["verified"], p["fields"], p["steps"]) == (
        12,
        12,
        18,
        21,
        2,
    )
