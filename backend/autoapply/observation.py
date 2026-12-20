"""Observe the active vacancy without clicking, typing, probing dropdowns or switching tabs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urlsplit

from backend.autoapply import filling, form, intent, markets, outreach
from backend.autoapply import navigation as nav
from backend.scrapers.vacancy_identity import employer_keys, is_aggregator_url

_AUTH = re.compile(
    r"sign in to (?:apply|continue)|verification code|one.time (?:pass ?code|password)|enter your (?:email|code)|(?:sign|log) in|create (?:a |an |your )?(?:profile|account)|first time user|(?:new user|candidate) registration|request (?:a )?code",
    re.I,
)
_STEPS = re.compile(
    r"\b(?:review (?:your |the )?(?:application|details|answers)|application summary|personal (?:details|information)|candidate profile|my experience|education|voluntary disclosures)\b",
    re.I,
)
_BROKER = re.compile(
    r"(?:^|\.)(?:github\.com|instagram\.com|wellfound\.com|builtin\.com|cv-library\.co\.uk|totaljobs\.com|monster\.[\w.]+|remoteok\.com|jobs\.ac\.uk|welcometothejungle\.com|haystackapp\.io|adzuna\.[\w.]+|jooble\.org|brightnetwork\.co\.uk|gradcracker\.com)$",
    re.I,
)


def host(url):
    return (urlsplit(url).hostname or "").removeprefix("www.")


def auth_page(qs, text):
    if any(secret(q) for q in qs):
        return True
    return (
        len(qs) <= 7
        and not any(q.kind == "file" for q in qs)
        and bool(_AUTH.search(text[-3000:]))
        and (not nav.has_application(qs) or any("mail" in q.label.lower() for q in qs))
    )


def secret(q):
    return q.kind == "password" or q.autocomplete == "one-time-code" or bool(intent.OTP.search(q.label))


def card_matches(c, job):
    if not c.card:
        return True
    clean = lambda s: re.sub(r"[^\w]+", " ", s.casefold()).strip()
    title = clean(job["title"])
    card = clean(c.card_text)
    return bool(
        title
        and (" " + title + " ") in (" " + card + " ")
        and not re.search(r"\b(?:senior|lead|staff|principal|manager|director)\b", card.replace(title, ""))
    )


def body_text(page):
    return "\n".join(f.inner_text("body", timeout=2000)[:18000] for _, f in form.visible_frames(page))


def _related(job, url):
    domain = host(
        "https://" + (job.get("company_domain") or "").removeprefix("https://").removeprefix("http://")
    )
    return nav.compatible_target(job["apply_url"], url) or bool(
        domain
        and urlsplit(url).scheme == "https"
        and (host(url) == domain or host(url).endswith("." + domain))
    )


def broker(url):
    return bool(_BROKER.search(host(url)) or is_aggregator_url(url))


def needs_handoff(job):
    return job.get("vacancy_state") == "unresolved" or broker(job["apply_url"])


def employer_evidence(job, text, url, country):
    # Require positive employer and destination evidence on the receiving application page.
    if not trusted(job, url) or not country:
        return False
    lines = [s.strip() for s in text.splitlines()[:50] if s.strip() and len(s) < 160]
    named = any(employer_keys(job["company_name"]) & employer_keys(line) for line in lines)
    location = markets.resolve("", text)
    if not location:
        places = set()
        for line in lines[:10]:
            if len(line) < 65 and not re.search(
                "office|headquarters|registered|copyright|privacy", line, re.I
            ):
                places.update(markets.countries(line))
        location = next(iter(places)) if len(places) == 1 else ""
    return named and location == country


def trusted(job, url):
    return bool(not broker(url) and _related(job, url) and not nav.conflicting_vacancy(job["apply_url"], url))


def safe_control(c, job, current):
    if c.href and (
        not _related(job, c.href)
        or nav.conflicting_vacancy(current, c.href)
        or nav.conflicting_vacancy(job["apply_url"], c.href)
    ):
        return False
    if c.action and (not trusted(job, c.action) or nav.conflicting_vacancy(current, c.action)):
        return False
    if c.card and c.kind in {"entry", "next"} and not card_matches(c, job):
        return False
    if c.frame.url not in ("about:blank", "about:srcdoc", "") and not _related(job, c.frame.url):
        return False
    return True


@dataclass
class Observation:
    stamp: str
    questions: dict
    buttons: dict
    options: dict
    hints: dict
    report: filling.Inspection
    public: dict
    auth: bool
    personal: bool
    title: bool
    route: object
    proof: tuple
    text: str


def read(flow):
    page, ctx, job, redact = flow.page, flow.ctx, flow.job, flow.camera.redact
    text = body_text(page)
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    qs = form.read_form(page, probe=False)
    auth = auth_page(qs, text)
    title = nav.title_evidence(page, job["title"])
    actual = [q for q in qs if not secret(q)]
    engaged = flow.entered or flow.previously_filled
    has_application = nav.has_application(actual)
    role_known = bool(title or nav.vacancy_id(page.url) or engaged)
    if needs_handoff(job):
        role_known = bool(
            flow.verified_host == host(page.url)
            or (title and employer_evidence(job, text, page.url, ctx.country_code))
        )
    personal = bool(
        trusted(job, page.url)
        and role_known
        and not nav.is_contact(page.url)
        and (
            auth
            or nav.application_evidence(page, actual, job, entered=engaged)
            or (title and has_application and not nav._NON_JOB.search(" ".join(lines[:5])))
        )
    )
    in_form = bool(engaged or has_application or auth or (role_known and _STEPS.search(" ".join(lines[:8]))))
    controls = nav.controls(page, in_form=in_form, auth=auth)
    if not in_form:
        controls = [c for c in controls if c.kind != "final"]
    controls = [c for c in controls if safe_control(c, job, page.url)]
    if not auth and in_form:
        controls = [c for c in controls if c.kind != "auth" or c.label.lower() in {"sign in", "register"}]
    if auth:
        for c in controls:
            if c.kind == "next" and len(actual) <= 4 and not any(q.kind == "file" for q in actual):
                c.kind = "auth"
    if flow.pending:
        controls = [
            c
            for c in controls
            if c.kind == "auth"
            and re.fullmatch(
                r"(?:verify(?: code| email| identity)?|confirm code|submit code|continue|confirm)",
                nav.clean_label(c.label),
                re.I,
            )
        ]
    questions = {q.qid: q for q in qs}
    buttons = {f"b{i}": c for i, c in enumerate(controls)}
    labels = [
        {
            "id": k,
            "kind": c.kind,
            "label": c.label,
            "disabled": c.disabled,
            "site": host(c.href),
            "card": c.card_text[:150],
            "owner": c.owner,
        }
        for k, c in buttons.items()
    ]
    hints = {}
    report = filling.inspect(page, actual, flow.answers)
    errors = nav.errors(page)
    report.problems.extend(errors)
    fields = []
    options = {}
    row_map = {row["qid"]: row for row in report.fields if "qid" in row}
    state = []
    for q in qs:
        is_secret = secret(q)
        if is_secret:
            filled = bool(form._control(page, q).first.evaluate("e=>!!e.value"))
            state.append([q.identity, "secret", filled])
            fields.append(
                {
                    "id": q.qid,
                    "kind": "password" if q.kind == "password" else "code",
                    "label": q.label[:100],
                    "filled": filled,
                    "required": q.required,
                }
            )
            continue
        row = row_map[q.qid]
        opened = []
        if q.kind == "combobox":
            ctl = form._control(page, q)
            if ctl.count() == 1:
                _, opened = form._options(q.root or page, ctl)
                if opened:
                    options[q.qid] = opened
        hints[q.qid] = intent.observed_constraint(q, ctx, row["on_page_now"], opened)
        if q.kind == "file" and getattr(flow.answers.get(filling.key(q)), "required_file", False):
            row["required"] = True
        state.append(
            [
                q.identity,
                q.qid,
                q.kind,
                q.location_picker,
                q.options,
                opened,
                q.required,
                q.error,
                q.invalid,
                row["on_page_now"],
                q.description,
                q.maxlength,
                q.placeholder,
            ]
        )
        d = {
            "id": q.qid,
            "label": q.label[:925],
            "kind": q.kind,
            "required": row["required"],
            "verified": row["verified"],
            "filled": bool(row["on_page_now"]),
            "owner": q.owner,
        }
        # Conditional questions may refer to a previous selection masked in the screenshot.
        if row["verified"] and str(row["on_page_now"]).casefold() in ("yes", "no"):
            d["verified_choice"] = row["on_page_now"]
        if q.section:
            d["section"] = q.section[:95]
        if q.description:
            d["instructions"] = q.description[:150]
        if q.placeholder:
            d["format"] = q.placeholder[:90]
        if q.maxlength:
            d["max_chars"] = q.maxlength
        if row["issue"] and (row["on_page_now"] or q.invalid or filling.key(q) in flow.answers):
            d["problem"] = row["issue"][:130]
        if not row["verified"] or q.invalid or opened:
            d.update(hints[q.qid].public(redact))
            if q.options and (not d.get("source") or len(q.options) <= 14):
                d["options"] = q.options[:45]
            if opened:
                d["visible_options"] = opened[:55]
                if form.city_picker(q) and hints[q.qid].source == "answer_bank:city":
                    if intent.home_option(opened, ctx.answers):
                        d["allowed_actions"] = ["choose"]
                        d["use"] = (
                            "The saved city matches one full option. Use choose to commit that option now."
                        )
                    else:
                        d["allowed_actions"] = ["search"]
                        d["use"] = "No unique match for the saved location yet. Never choose another city."
                else:
                    d["allowed_actions"] = ["answer", "search"]
            elif q.kind == "combobox" and not row["on_page_now"] and not hints[q.qid].reason:
                d["allowed_actions"] = (
                    ["search"]
                    if form.city_picker(q) and hints[q.qid].source == "answer_bank:city"
                    else ["expand"]
                )
                if d["allowed_actions"] == ["expand"]:
                    d.pop("source", None)
                    d.pop("suggestion", None)
                    d["use"] = "Open this selector first. Approved choice is available after expanding."
        fields.append(d)
    route = None
    route_error = ""
    if (
        not (
            flow.pending
            or flow.previously_filled
            or flow.answers
            or flow.pairs
            or flow.resume
            or needs_handoff(job)
        )
        and flow.email_enabled
    ):
        try:
            if flow.contact_origin:
                route = outreach.contact_route(page, job, flow.contact_origin)
            elif title and not has_application:
                route = outreach.find_route(page, job, current_only=True)
        except outreach.NeedsReview as exc:
            route_error = str(exc)
    proof = tuple(p for p in nav.confirmation(page) if not p.startswith("/"))
    headings = page.locator("h1:visible,h2:visible,[aria-current=step]:visible").all_inner_texts()[:12]
    public = {
        "employer": getattr(ctx, "posting_brand", "") or job["company_name"],
        "vacancy": job["title"],
        "destination": markets.NAMES[ctx.country_code],
        "site": host(page.url),
        "headings": headings,
        "can_enter_personal_data": personal,
        "authentication": auth,
        "sending_started": flow.pending,
        "new_receipt_evidence": list(proof) if flow.pending else [],
        "buttons": labels,
        "fields": fields,
        "errors": errors,
        "unresolved": len(report.problems),
        "page_text": ("\n".join(lines)[:780] + "\n" + "\n".join(lines)[-620:])
        if not actual or auth
        else "\n".join(lines[:6])[:400],
        "verified_email": {"kind": route.kind, "employer_subject": bool(route.subject)} if route else None,
        "email_restriction": route_error,
        "draft_ready": bool(flow.draft),
    }
    if flow.draft:
        public["draft"] = flow.draft
    if flow.pending and auth:
        boxes = page.locator("input[maxlength='1']:visible").count()
        public["split_code_boxes"] = boxes if 4 <= boxes <= 10 else 0
    # Detect rerenders, swapped forms, newly revealed fields, popup changes and stale destinations.
    views = [(id(f), f.url) for _, f in form.visible_frames(page)]
    raw = [
        page.url,
        views,
        headings,
        state,
        labels,
        [(c.href, c.action, c.native_submit) for c in controls],
        text[:2000],
        text[-1600:],
        auth,
        personal,
        proof,
        errors,
        str(route),
    ]
    stamp = sha256(json.dumps(raw, ensure_ascii=False, default=str).encode()).hexdigest()
    return Observation(
        stamp,
        questions,
        buttons,
        options,
        hints,
        report,
        redact.clean(public),
        auth,
        personal,
        title,
        route,
        proof,
        text,
    )
