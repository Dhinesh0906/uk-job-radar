"""The real runner drives local Chrome. No external employers, model calls, accounts or database writes."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from backend.autoapply import filling, gate, guard
from backend.autoapply import navigation as nav
from backend.autoapply.answerer import Answer, _rule_answer
from backend.autoapply.form import (
    Question,
    fill_question,
    matches,
    read_form,
    read_value,
)
from backend.autoapply.journey import Journey


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="chrome", headless=True)
        yield b
        b.close()


@pytest.fixture
def page(browser):
    context = browser.new_context(service_workers="block")
    context.route(
        "**/*", lambda r: r.continue_() if r.request.url.startswith("http://127.0.0.1:") else r.abort()
    )
    p = context.new_page()
    p.set_default_timeout(1850)
    yield p
    context.close()


@pytest.fixture
def candidate(tmp_path):
    cv = tmp_path / "test-cv.pdf"
    cover = tmp_path / "test-cover.pdf"
    cv.write_bytes(b"%PDF-1.4\n%CV\n%%EOF")
    cover.write_bytes(b"%PDF-1.4\n%Letter\n%%EOF")
    a = dict(
        first_name="Robin",
        last_name="Test",
        preferred_name="Rob",
        email="robin@example.org",
        city="Chennai",
        country="India",
        address="Sample Street, Chennai, Tamil Nadu",
        postcode="600001",
        phone="+91 9000000000",
        needs_sponsorship="Yes",
        uk_right_to_work="No",
        willing_to_relocate="Yes",
        consent_data_processing="Yes",
        consent_talent_pool="Yes",
        salary_expectation="£35,000–£40,000",
        languages="English — fluent; Tamil — native",
        graduation_date="May 2027",
        education_start="September 2023",
        earliest_start="After graduation — June 2027",
        anything_else="YES skills — from CVs: Python, SQL, Git.",
    )
    job = dict(id=1, company_name="Example", title="Junior Software Engineer", apply_url="about:blank")
    return SimpleNamespace(
        job=job,
        answers=a,
        cv_text="Fictional CV",
        letter_body="",
        cv_path=str(cv),
        cover_letter_path=str(cover),
        cv_kind="Backend",
        prompt_block=lambda: "These are fictional test answers.",
        answer_bank_text="",
    )


def no_model(qs, ctx):
    return [Answer(q.qid, q.label, "", "skip", "No supported answer", q.required) for q in qs]


def driver(tmp_path, candidate, **kwargs):
    kwargs.setdefault("reviewer", lambda p: {"problems": []})
    kwargs.setdefault("plan", no_model)
    kwargs.setdefault("assist", False)
    return Journey(candidate, tmp_path, print, **kwargs)


@pytest.fixture
def employer():
    state = {"sent": 0, "body": b""}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def serve(self, html):
            self.send_response(200)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode())

        def do_GET(self):
            if self.path == "/":
                return self.serve("""<h1>Junior Software Engineer</h1>
                    <div class="oda-chat-widget"><input type=file aria-label="Ask Me Something"></div>
                    <a href="/form" target="_blank">Apply To Position</a><button>Apply Using LinkedIn</button>""")
            if self.path == "/form":
                return self.serve("""<form onsubmit="event.preventDefault(); personal.hidden=true; edu.hidden=false; edu.disabled=false">
                    <section id=personal><h2>Personal Information</h2>
                    <h3>Full name *</h3><input name=cName required>
                    <h3>Email Address *</h3><input name=cEmail type=email required>
                    <label>Please leave this field blank<input name=trap></label>
                    <button type=submit>Save and continue</button></section>
                    <fieldset id=edu disabled hidden><h2>Education</h2>
                    <label>Graduation year<input type=number required name=grad></label>
                    <button type=button onclick="location.assign('/last')">Review application</button>
                    </fieldset></form>""")
            if self.path == "/last":
                return self.serve("""<h2>Documents</h2><form method=post enctype="multipart/form-data" action="/submit">
                  <fieldset><legend>Resume *</legend><label>Attach<input name=resume type=file required></label></fieldset>
                  <fieldset><legend>Cover letter *</legend><label>Attach<input name=cover_letter type=file required></label></fieldset>
                  <fieldset><legend>Will you require visa sponsorship?</legend>
                  <label><input name=sponsor type=radio value=yes required>Yes</label>
                  <label><input name=sponsor type=radio value=no>No</label></fieldset>
                  <button type=button>Save and continue later</button><input type=submit value="Submit Application"></form>""")
            self.serve("")

        def do_POST(self):
            state["sent"] += 1
            state["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            self.serve("<h1>Thank you, your application has been received</h1>")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", state
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_popup_same_url_step_and_real_http_uploads(page, tmp_path, candidate, employer):
    url, state = employer
    page.goto(url)
    candidate.job["apply_url"] = url
    flow = driver(tmp_path, candidate)
    assert flow.drive(page) == "applied", flow.history
    assert flow.page != page and flow.page.url.endswith("/submit")
    assert state["sent"] == 1
    assert b'filename="test-cv.pdf"' in state["body"] and b'filename="test-cover.pdf"' in state["body"]
    assert b'name="sponsor"\r\n\r\nyes' in state["body"]
    pairs = dict(json.loads((tmp_path / "audit.json").read_text())["answers"])
    assert pairs["Full name"] == "Robin Test" and pairs["Email Address"] == "robin@example.org"
    assert pairs["Graduation year"] == "2027" and len(pairs) == 4
    assert json.loads((tmp_path / "submission.json").read_text())["state"] == "confirmed"
    assert (tmp_path / "submitted.png").exists()


def test_replaced_region_late_fields_and_rich_text(page, tmp_path, candidate):
    page.set_content("""<form><label>First name<input id=first required></label>
        <label>Country<select id=co onchange="setTimeout(()=>{document.getElementById('region').innerHTML=
          '<label>Province <input id=state required></label><label>Preferred first name<input required id=pref></label>'},180)">
        <option selected>United Kingdom</option><option>India</option></select></label>
        <div id=region><label>County<input required></label></div>
        <div aria-label="Address" role=textbox contenteditable=true aria-required=true></div>
        <button type=submit>Submit application</button></form>""")
    flow = driver(tmp_path, candidate, allow_submit=False)
    assert flow.drive(page) == "ready_for_review", flow.history
    assert page.locator("#state").input_value() == "Tamil Nadu"
    assert page.locator("#pref").input_value() == "Rob"
    assert page.locator("[role=textbox]").inner_text() == candidate.answers["address"]
    assert not (tmp_path / "submission.json").exists()


def test_never_retry_without_specific_receipt(page, tmp_path, candidate):
    page.set_content("""<footer>Thank you for your interest</footer>
      <form onsubmit="event.preventDefault();window.sent=(window.sent||0)+1;document.querySelector('footer').innerText='Thank you'">
      <label>Full name<input value="Robin Test"></label>
      <button type=submit>Send application</button></form>""")
    btn = nav.choose(nav.controls(page, in_form=True), "final")
    for _ in range(2):
        _, ok, reason = gate.send_once(page, btn, tmp_path, "Example", print, timeout=0.35)
        assert not ok and reason
    assert page.evaluate("window.sent") == 1
    assert json.loads((tmp_path / "submission.json").read_text())["state"] == "pending"


@pytest.mark.parametrize(
    "kind", ["empty", "malformed", "mutate", "declined", "empty_fact", "invalid", "stale"]
)
def test_final_checks_cannot_be_bypassed(page, tmp_path, candidate, kind):
    page.set_content("""<form onsubmit="event.preventDefault();window.sent=true">
       <label>Full name<input id=n required></label>
       <button>Submit Application</button></form>""")

    def review(_):
        if kind == "mutate":
            page.locator("#n").fill("Another Person")
        if kind == "empty":
            return {}
        if kind == "malformed":
            return {"problems": "no"}
        return {"problems": []}

    if kind == "invalid":
        page.locator("#n").evaluate("n=>n.setCustomValidity('Incorrect answer')")
    if kind == "empty_fact":
        page.evaluate("""()=>document.querySelector('form').insertAdjacentHTML(
        'afterbegin','<label>Passport number<input required></label>')""")
    if kind == "stale":
        page.evaluate("document.body.insertAdjacentHTML('afterbegin','<h1>Senior Marketing Manager</h1>')")
    flow = driver(tmp_path, candidate, reviewer=review, pause=kind == "declined", review=lambda *args: False)
    assert flow.drive(page) == ("aborted" if kind == "declined" else "needs_you")
    assert not page.evaluate("!!window.sent")
    assert not (tmp_path / "submission.json").exists()


def test_cross_frame_and_shadow_root_questions_keep_identity(page, tmp_path, candidate):
    page.set_content("""<div id=host></div>
       <script>document.querySelector('#host').attachShadow({mode:'open'}).innerHTML=
         '<span id=a>First name</span><input aria-labelledby=a required>'</script>
       <iframe srcdoc="<label>Email<input required type=email></label>"></iframe>
       <iframe style="display:none" srcdoc="<label>Full name<input required></label>"></iframe>
       <div hidden><input type=file required></div>
       <label>Leave this field blank<input required id=trap></label>
       <input type=text disabled required><input name=hp_012 required>""")
    qs, check = filling.complete(page, candidate, {}, {}, print, plan=no_model)
    assert not check.problems
    assert len(qs) == 2 and dict(check.pairs) == {"First name": "Robin", "Email": "robin@example.org"}
    assert page.locator("#trap").input_value() == ""


def test_scoped_file_evidence_and_placeholder(page, tmp_path, candidate):
    page.set_content("""<aside>test-cv.pdf</aside>
        <label>CV<input type=file required></label>
        <label>Cover Letter<input type=file required></label>
        <label>Town<select><option value="">Please choose one</option></select></label>""")
    cv, cl, city = read_form(page, probe=False)
    assert not matches(page, cv, candidate.cv_path)
    fill_question(page, cv, candidate.cv_path)
    assert matches(page, cv, candidate.cv_path) and not matches(page, cl, candidate.cover_letter_path)
    assert not read_value(page, city)


def test_role_buttons_native_validation_and_distinct_sections(page, tmp_path, candidate):
    page.set_content("""<section><h3>Education</h3><label>Start year<input type=number required></label></section>
       <section><h3>Second degree</h3><label>Start year<input type=number required></label></section>
       <fieldset role=radiogroup aria-required=true aria-label="Will you require visa sponsorship?">
       <div role=radio aria-checked=false onclick="this.setAttribute('aria-checked','true')">Yes</div>
       <div role=radio aria-checked=false>No</div></fieldset>
       <div><label>Do you currently have the right to work in the UK? *</label>
       <button type=button aria-pressed=false>Yes</button>
       <button type=button aria-pressed=false onclick="this.setAttribute('aria-pressed','true')">No</button></div>""")
    qs = read_form(page, probe=False)
    assert len(set(filling.key(q) for q in qs)) == 4
    qs, check = filling.complete(page, candidate, {}, {}, print, plan=no_model)
    assert not check.problems, check.problems
    assert page.locator("[role=radio]").first.get_attribute("aria-checked") == "true"
    assert page.get_by_role("button", name="No").get_attribute("aria-pressed") == "true"


def test_dropdown_requires_an_actual_selection(page):
    page.set_content("""<label>City<input role=combobox aria-controls=c aria-autocomplete=list></label>
        <ul id=c role=listbox><li role=option>Norwich</li></ul>
        <ul role=listbox><li role=option>Chennai</li></ul>""")
    q = read_form(page, probe=False)[0]
    with pytest.raises(ValueError):
        fill_question(page, q, "Chennai")
    assert not read_value(page, q)


@pytest.fixture
def mail_sink():
    """SMTP on loopback. Even the sender, authentication and PDF contents are fictional."""
    import smtplib
    import socketserver
    from email.parser import BytesParser
    from email.policy import default

    messages = []

    class Mailbox(socketserver.StreamRequestHandler):
        def respond(self, text):
            self.wfile.write(text.encode() + b"\r\n")

        def handle(self):
            self.respond("220 local.test")
            while line := self.rfile.readline():
                command = line.split()[0].upper()
                if command == b"EHLO":
                    self.respond("250-local.test")
                    self.respond("250 AUTH PLAIN")
                elif command == b"AUTH":
                    self.respond("235 OK")
                elif command in (b"MAIL", b"RCPT"):
                    self.respond("250 OK")
                elif command == b"DATA":
                    self.respond("354 Continue")
                    body = []
                    while (entry := self.rfile.readline()) not in (b".\r\n", b""):
                        body.append(entry[1:] if entry.startswith(b"..") else entry)
                    messages.append(BytesParser(policy=default).parsebytes(b"".join(body)))
                    self.respond("250 Received")
                elif command == b"QUIT":
                    self.respond("221 Bye")
                    break
                else:
                    self.respond("500 Unknown")

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Mailbox)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()

    def local(*args, **kwargs):
        return smtplib.SMTP("127.0.0.1", server.server_address[1], timeout=3)

    try:
        yield local, messages
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def mail_posting(page, candidate, monkeypatch, posting, contact=""):
    url = "https://www.fictional-employer.co.uk/jobs/123"
    company = "Fictional Employer"
    candidate.job.update(
        apply_url=url,
        company_name=company,
        location="London, UK",
        company_domain="https://fictional-employer.co.uk",
    )
    candidate.answers["resume_backend"] = candidate.cv_path
    candidate.letter_body = "I am applying for the Junior Software Engineer vacancy. I wrote a test suite for my academic project and would like to bring that experience to your team."
    monkeypatch.setenv("GMAIL_ADDRESS", candidate.answers["email"])
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "only-used-on-loopback")
    monkeypatch.setenv("AUTO_APPLY_EMAIL_APPLICATIONS", "1")
    html = "<h1>Junior Software Engineer</h1><p>London, UK</p>" + posting
    page.context.route(
        "https://www.fictional-employer.co.uk/**",
        lambda r: r.fulfill(
            content_type="text/html; charset=utf-8", body=html if r.request.url == url else contact
        ),
    )
    page.goto(url)


@pytest.mark.parametrize("mode", ["direct", "contact", "plain"])
def test_email_application_delivers_exactly_two_pdfs_to_one_recipient(
    page, candidate, monkeypatch, tmp_path, mail_sink, mode
):
    transport, messages = mail_sink
    posting = {
        "direct": '<a href="mailto:jobs@fictional-employer.co.uk?subject=Application%20J123">Apply for this role</a>',
        "contact": '<a href="/contact-us">[ apply_now → ]</a>',
        "plain": "<p>Please apply via email to jobs@fictional-employer.co.uk.</p>",
    }[mode]
    mail_posting(
        page,
        candidate,
        monkeypatch,
        posting + "<footer>sales@fictional-employer.co.uk</footer>",
        "<h1>Contact us</h1><p>info@fictional-employer.com</p><p>support@fictional-employer.co.uk</p>",
    )
    flow = driver(tmp_path, candidate, transport=transport)
    assert flow.drive(page) == "applied", flow.history
    assert len(messages) == 1
    m = messages[0]
    assert m["To"] == (
        "info@fictional-employer.com" if mode == "contact" else "jobs@fictional-employer.co.uk"
    )
    assert not m.get("Bcc") and not m.get("Cc")
    assert str(m["From"]) == "robin@example.org"
    assert str(m["Subject"]) == (
        "Application J123" if mode == "direct" else "Application for Junior Software Engineer – Robin Test"
    )
    assert "Junior Software Engineer" in m.get_body().get_content()
    assert [p.get_payload(decode=True) for p in m.iter_attachments()] == [
        Path(candidate.cv_path).read_bytes(),
        Path(candidate.cover_letter_path).read_bytes(),
    ]
    record = json.loads((tmp_path / "submission.json").read_text())
    assert record["state"] == "accepted" and record["channel"] == "email"
    assert driver(tmp_path, candidate, transport=transport).drive(page) == "needs_you"
    assert len(messages) == 1


@pytest.mark.parametrize(
    "reason",
    [
        "unrelated",
        "extra",
        "conflict",
        "other",
        "forbidden",
        "rejected",
        "preview",
        "changed",
        "unknown",
        "support",
        "closed",
    ],
)
def test_email_holds_and_never_falls_back_to_sales(page, candidate, monkeypatch, tmp_path, reason):
    attempted = []
    posting = '<a href="mailto:jobs@fictional-employer.co.uk">Apply now</a>'
    if reason == "unrelated":
        posting = posting.replace("fictional-employer.co.uk", "unrelated.test")
    if reason == "extra":
        posting = posting.replace('.uk"', '.uk?bcc=outsider%40host.com"')
    if reason == "conflict":
        posting += '<a href="mailto:hr@fictional-employer.co.uk">Apply for this job</a>'
    if reason == "other":
        posting = '<a href="https://othercompany.co.uk/contact">Apply now</a>'
    if reason == "forbidden":
        posting += "<p>Do not send applications by email</p>"
    if reason == "support":
        posting = '<a href="/contact-us">Apply now</a>'
    if reason == "closed":
        posting += "<p>This vacancy is now closed!</p>"
    mail_posting(page, candidate, monkeypatch, posting, "<p>support@fictional-employer.co.uk</p>")

    class Sink:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, *args):
            pass

        def send_message(self, *args, **kwargs):
            attempted.append("data")
            raise ConnectionError("connection lost after DATA")

    flow = driver(
        tmp_path,
        candidate,
        transport=lambda *args, **kwargs: Sink(),
        allow_submit=reason != "preview",
        reviewer=lambda p: {"problems": ["Wrong qualification"] if reason == "rejected" else []},
        eligible=lambda: reason != "changed",
    )
    if reason == "closed":
        with pytest.raises(guard.SkipJob):
            flow.drive(page)
    else:
        assert flow.drive(page) == ("ready_for_review" if reason == "preview" else "needs_you"), flow.history
    if reason == "unknown":
        assert (
            attempted == ["data"]
            and json.loads((tmp_path / "submission.json").read_text())["state"] == "pending"
        )
        assert flow.drive(page) == "needs_you"
        assert attempted == ["data"]
    else:
        assert not attempted and not (tmp_path / "submission.json").exists()


@pytest.mark.parametrize("event", ["solved", "edit", "manual", "reloaded", "still_visible", "expired"])
def test_only_unchanged_tab_can_resume_after_a_human_check(page, candidate, monkeypatch, tmp_path, event):
    from backend.autoapply import challenges

    page.set_content("""<form onsubmit="event.preventDefault();window.sent=(window.sent||0)+1;
        document.body.innerHTML='<p>Your application has been submitted</p>'">
        <label>Full name<input id=namebox required></label><p id=check>Verify you are human</p>
        <button>Submit application</button></form>""")
    monkeypatch.setattr(challenges, "cleared", lambda pg: False)
    flow = driver(tmp_path, candidate)
    assert flow.drive(page) == "needs_you", flow.history
    assert not page.evaluate("!!window.sent") and not (tmp_path / "submission.json").exists()
    state = challenges.checkpoint(tmp_path, candidate.job["id"])
    assert state
    assert not challenges.same_tab(page, state)
    if event != "still_visible":
        page.locator("#check").evaluate("e=>e.remove()")
    if event == "edit":
        page.fill("#namebox", "Another Person")
    if event == "manual":
        page.get_by_role("button").click()
    if event == "reloaded":
        page.reload()
    if event == "expired":
        import time

        state["time"] = time.time() - challenges.LIMIT - 1
        (tmp_path / "challenge.json").write_text(json.dumps(state))
        assert not challenges.checkpoint(tmp_path, 1)
        return
    assert challenges.same_tab(page, state) == (event == "solved")
    if event == "solved":
        flow = driver(tmp_path, candidate, resume=state)
        assert flow.drive(page) == "applied", flow.history
        assert page.evaluate("window.sent") == 1
        assert challenges.checkpoint(tmp_path, 1) is None


def test_referrer_is_not_the_candidate_and_autofill_is_not_a_cv(page, candidate, tmp_path):
    page.set_content("""<section><h2>Autofill from resume</h2>
          <label>Autofill from resume<input type=file id=parse></label></section>
        <section><label>Resume *<input type=file required id=resume></label></section>
        <label>Email<input type=email required name=email></label>
        <label>Referral Person (e-mail)<input type=email id=referral></label>
        <label>Referral Person (name)<input type=text></label>
        <label>Referred by<input type=text></label>
        <button type=button>Submit application</button>""")
    flow = driver(tmp_path, candidate, allow_submit=False)
    assert flow.drive(page) == "ready_for_review", flow.history
    assert page.locator("#parse").evaluate("e=>e.files.length") == 0
    assert page.locator("#resume").evaluate("e=>e.files[0].name") == "test-cv.pdf"
    assert page.locator("input[name=email]").input_value() == "robin@example.org"
    assert not page.locator("#referral").input_value()
    assert not any(page.locator("input[type=text]").evaluate_all("els=>els.map(e=>e.value)"))
    page.locator("#referral").fill("robin@example.org")
    _, check = filling.complete(page, candidate, {}, {}, print, plan=no_model)
    assert any("unverified pre-filled" in problem for problem in check.problems)


def test_dropdown_rebinds_after_delayed_search(page, candidate):
    page.set_content("""<label>City<input id=city role=combobox aria-autocomplete=list aria-controls=places
         oninput="setTimeout(()=>document.querySelector('#places').innerHTML=
            '<li role=option onclick=choose()>Chennai, Tamil Nadu, India</li>',320)"></label>
        <ul id=places role=listbox></ul>
        <script>function choose(){city.value='Chennai, Tamil Nadu, India';places.innerHTML=''}</script>""")
    q = read_form(page, probe=False)[0]
    fill_question(page, q, "Chennai")
    assert matches(page, q, "Chennai")
    assert read_value(page, q) == "Chennai, Tamil Nadu, India"


def test_grouping_distinct_checkbox_names_and_office_preference(page, candidate):
    candidate.answers["preferred_locations"] = "Anywhere in the UK"
    page.set_content("""<fieldset class="ashby-application-form-input-checkbox-group">
       <label class="ashby-application-form-question-title _required_9">Which office locations would you prefer?</label>
       <label><input type=checkbox name=Dubai>Dubai, UAE</label>
       <label><input type=checkbox name=London>London, UK</label>
       <label><input type=checkbox name=NY>New York, USA</label></fieldset>
       <label><input type=checkbox name=sms>Send me SMS alerts</label>""")
    qs, check = filling.complete(page, candidate, {}, {}, print, plan=no_model)
    assert len(qs) == 2 and qs[0].required and len(qs[0].options) == 3
    assert not check.problems
    assert read_value(page, qs[0]) == "London, UK" and not read_value(page, qs[1])
    page.locator(".ashby-application-form-question-title").evaluate(
        "e=>e.textContent='Select the office location closest to you'"
    )
    q = read_form(page, probe=False)[0]
    assert _rule_answer(q, candidate).needs_human


@pytest.mark.parametrize("mode", ["replace", "disappear", "dialog", "chooser"])
def test_uploads_require_slot_specific_confirmation(page, candidate, mode):
    html = '<aside>test-cv.pdf</aside><div class="file-upload"><h3>Resume *</h3>'
    if mode == "dialog":
        html += """<button id="choose" type=button onclick="dlg.showModal()">Add file</button></div>
         <dialog id=dlg><h3>Add document</h3>
          <input type=file onchange="receipt.innerText=this.files[0].name"><span id=receipt></span>
          <button type=button onclick="document.querySelector('#choose').outerHTML='<span>test-cv.pdf</span>';dlg.close()">Done</button>
         </dialog>"""
    elif mode == "chooser":
        html += """<button type=button onclick="const f=document.createElement('input');f.type='file';
             f.onchange=()=>this.outerHTML='<span>'+f.files[0].name+'</span>';f.click()">Add file</button></div>"""
    elif mode == "replace":
        html += """<input id=resume type=file required onchange="this.outerHTML='<span>'+this.files[0].name+'</span>'"></div>"""
    else:
        html += """<input id=resume type=file required onchange="this.remove()"></div>"""
    page.set_content(html)
    _, check = filling.complete(page, candidate, {}, {}, print, plan=no_model)
    if mode == "disappear":
        assert any("receipt" in x for x in check.problems), check.fields
    else:
        assert not check.problems and check.fields[0]["verified"], check.fields
        assert check.fields[0]["on_page_now"] == "test-cv.pdf"


def test_unretained_optional_field_is_reported_and_default_submit_is_never_a_choice(page, candidate):
    page.set_content("""<form onsubmit="event.preventDefault();window.didSubmit=true">
       <label>Email<input type=email required></label>
       <label>Preferred name<input id=p onblur="this.value=''"></label>
       <div><label>Will you require sponsorship?</label><button>Yes</button><button>No</button></div>
       <button type=submit>Submit Application</button></form>
       <footer><form><label>Email<input type=email required></label><button>Submit</button></form></footer>""")
    qs, check = filling.complete(page, candidate, {}, {}, print, plan=no_model)
    assert len(qs) == 2
    assert any("Preferred name" in s for s in check.problems)
    assert not page.evaluate("!!window.didSubmit")
    assert page.locator("footer input").input_value() == ""
    assert nav.choose(nav.controls(page, in_form=True), "final").label == "Submit Application"


def test_disabled_next_does_not_take_an_unreviewed_final_shortcut(page, candidate, tmp_path):
    page.set_content("""<form onsubmit="event.preventDefault();window.sent=true">
       <label>Full name<input required></label>
       <button disabled>Next</button><button>Submit Application</button></form>""")
    assert driver(tmp_path, candidate).drive(page) == "needs_you"
    assert not page.evaluate("!!window.sent")


def test_two_cards_with_identical_apply_buttons_are_ambiguous(page):
    page.set_content(
        "<article><button>Apply now</button></article><article><button>Apply now</button></article>"
    )
    assert nav.choose(nav.controls(page, in_form=False), "entry") is None


def test_hidden_or_disabled_fields_cannot_approve_a_submit_during_navigation(
    page, candidate, tmp_path, monkeypatch
):
    from backend.autoapply import agent

    page.set_content("""<button onclick="window.sent=true">Submit application</button>
      <label hidden><input type=checkbox></label>""")
    monkeypatch.setattr(
        agent,
        "_vision_chat",
        lambda *args, **kwargs: {"actions": [{"do": "click", "i": 0, "name": "Submit application"}]},
    )
    result = agent.run_agent(
        page,
        goal="Locate the next step",
        facts="",
        files={},
        company="Example",
        run_dir=tmp_path,
        log=lambda *args: None,
        success=nav._CONFIRM,
        fix_only=True,
        prior_fill=True,
        mode="step",
        answers_map=candidate.answers,
    )
    assert not result and not page.evaluate("!!window.sent")
    assert not (tmp_path / "submission.json").exists()


def test_review_cannot_change_the_destination(page, candidate, tmp_path):
    page.set_content("""<form onsubmit="event.preventDefault();window.sent=true"><label>First name<input required></label>
                <button>Submit application</button></form>""")

    def mutate(prompt):
        page.locator("form").evaluate("f=>f.action='https://unrelated.example/send'")
        return {"problems": []}

    assert driver(tmp_path, candidate, reviewer=mutate).drive(page) == "needs_you"
    assert not page.evaluate("!!window.sent")


def test_picker_uses_candidates_exact_numbered_links_and_subject(page, candidate):
    candidate.answers.update(
        github="https://github.com/sample",
        portfolio="https://candidate.example.org",
        extra_projects="GitHub: https://github.com/sample/test",
    )
    page.set_content(
        """<label>Subject<input required></label>"""
        + "".join(f"<label>GitHub or Portfolio link{i}<input type=url required></label>" for i in (1, 2, 3))
    )
    _, check = filling.complete(page, candidate, {}, {}, print, plan=no_model)
    assert not check.problems and not guard.audit(check.pairs, candidate.answers, "")
    assert [v for _, v in check.pairs] == [
        "Junior Software Engineer",
        "https://github.com/sample",
        "https://candidate.example.org",
        "https://github.com/sample/test",
    ]


def test_model_omission_or_length_retry_only_for_unanswered_fields(monkeypatch, candidate):
    from backend.autoapply import answerer

    calls = []

    def generate(prompt, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            return {
                "answers": [
                    {"qid": "a", "answer": "One answer"},
                    {"qid": "b", "answer": "Long answer"},
                    {"qid": "c", "answer": "Ignored value", "needs_human": True},
                ]
            }
        return {"answers": [{"qid": "b", "answer": "Short"}, {"qid": "d", "answer": "Last"}]}

    monkeypatch.setattr(answerer, "chat_json", generate)
    qs = [
        Question(
            i, "textarea", "Why this project " + i + "?", required=True, maxlength=5 if i == "b" else None
        )
        for i in "abcd"
    ]
    answers = answerer.answer_all(qs, candidate)
    assert len(calls) == 2 and [a.value for a in answers] == ["One answer", "Short", "", "Last"]
    assert answers[2].needs_human and '"qid": "c"' not in calls[-1]
