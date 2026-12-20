"""Common final checks and one-shot submission evidence for every form route."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from backend.autoapply import filling, gemini, guard
from backend.autoapply import navigation as nav
from backend.autoapply.form import read_form
from backend.autoapply.verification import wait_for_code


def page_review(page, answers, *, require_plan=True):
    qs = read_form(page, probe=False)
    report = filling.inspect(page, qs, answers, require_plan=require_plan)
    report.problems.extend(nav.errors(page))
    if nav.has_challenge(page):
        report.problems.append("Human verification is required")
    return qs, report


def audit(run_dir: Path, pairs, answers_map, facts, issues=(), *, reviewer=None):
    problems = list(issues)
    pairs = [(k, v) for k, v in pairs if str(v).strip()]
    if not pairs:
        problems.append("No completed application answers to audit")
    if not problems:
        # Never treat a missing model or a malformed response as an independent pass.
        try:
            problems.extend(guard.audit(pairs, answers_map, facts, model_check=reviewer or gemini.text_json))
        except gemini.QuotaExhausted:
            (run_dir / "audit.json").write_text(
                json.dumps({"answers": pairs, "problems": ["Audit quota unavailable"]})
            )
            raise
    (run_dir / "audit.json").write_text(
        json.dumps({"answers": pairs, "problems": problems}, indent=2, ensure_ascii=False)
    )
    return problems


def journal(run_dir: Path, state: str, page, *, evidence=(), channel="web", message_id=""):
    # Write before the irreversible click. A restart or lost confirmation cannot cause a blind retry.
    record = {
        "state": state,
        "time": datetime.now(timezone.utc).isoformat(),
        "site": urlsplit(page.url).hostname,
        "channel": channel,
        "evidence": list(evidence),
        "message_id": message_id,
    }
    path = run_dir / "submission.json"
    # Exclusive creation also protects concurrent attempts in the same directory.
    tmp = path if state == "pending" else path.with_suffix(".tmp")
    with tmp.open("x" if state == "pending" else "w") as handle:
        json.dump(record, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    if tmp != path:
        tmp.replace(path)


def proof(page, run_dir, baseline):
    evidence = nav.confirmation(page, baseline=baseline)
    if not evidence:
        return False
    journal(run_dir, "confirmed", page, evidence=evidence)
    try:
        page.screenshot(path=str(run_dir / "submitted.png"), full_page=True, timeout=4500)
    except Exception:
        pass  # Keep textual confirmation even when the new page cannot be captured.
    return True


_CODE_PROMPT = re.compile(
    r"verification code was sent|enter the \d+-character code|security code|verification code (?:we |has been )?sent",
    re.I,
)


def _verify_email(page, started, company, log):
    """Handle only the dedicated security-code screen, never submit the main form again."""
    boxes = page.locator("input[maxlength='1']:visible")
    if boxes.count() < 4 or boxes.count() > 10:
        return False
    host = urlsplit(page.url).hostname or ""
    if not host.endswith(".greenhouse.io"):
        return False
    log("Employer requests an emailed verification code")
    code = wait_for_code(started - timedelta(seconds=10), company=company, host=host)
    if not code or len(code) != boxes.count():
        return False
    for i, ch in enumerate(code):
        boxes.nth(i).fill(ch, timeout=1200)
    if nav.confirmation(page):
        return True
    btn = page.get_by_role(
        "button", name=re.compile(r"^(?:verify(?: code)?|confirm(?: code)?|submit code|continue)$", re.I)
    )
    if btn.count() == 1 and btn.is_enabled():
        btn.click(timeout=2500)
        return True
    # Some code inputs verify immediately. Only observe from this point on.
    return True


def send_once(page, control, run_dir, company, log, *, timeout=32):
    """Returns (active_page, confirmed, reason). Only the reviewed control may be used once."""
    if control.kind != "final" or control.disabled or (run_dir / "submission.json").exists():
        return page, False, "No unique enabled submit control or an earlier submission is pending"
    baseline = nav.confirmation(page)
    if baseline:
        return page, False, "Page already shows a confirmation, check for a prior application"
    started = datetime.now(timezone.utc)
    journal(run_dir, "pending", page)
    try:
        page = nav.press(page, control)
        end = time.monotonic() + timeout
        verified = False
        while not page.is_closed():
            if proof(page, run_dir, baseline):
                return page, True, ""
            if nav.has_challenge(page):
                return page, False, "Human verification appeared after submission"
            if issues := nav.errors(page):
                return page, False, "Employer validation: " + " | ".join(issues[:3])
            if not verified and _CODE_PROMPT.search(page.inner_text("body", timeout=1500)):
                verified = True
                if not _verify_email(page, started, company, log):
                    return page, False, "Waiting for a verified employer security code"
                end = time.monotonic() + timeout
            if time.monotonic() >= end:
                break
            page.wait_for_timeout(400)
    except Exception as exc:
        return page, False, f"Unable to verify the submission ({type(exc).__name__})"
    return page, False, "Submission unconfirmed. No second click was attempted"
