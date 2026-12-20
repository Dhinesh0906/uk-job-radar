"""Nonblocking human verification. Never interact with a CAPTCHA.

Only an unchanged, live tab is resumable. A reload, a manual edit, any application
action, a changed profile, or an earlier send invalidates the checkpoint.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import asdict
from pathlib import Path

from backend.autoapply import navigation as nav
from backend.autoapply.answerer import Answer
from backend.autoapply.form import read_form, read_value, visible_frames

LIMIT = 3600
_MARKER = "__ukRadarHumanHandoff"
_BIND = r"""([name,token])=>{
 const state={token,valid:true,until:Date.now()+3600000}
 window[name]=state
 const invalidate=()=>{state.valid=false}
 // These listeners observe the employer document only, not embedded challenges.
 document.addEventListener('submit',invalidate,true)
 document.addEventListener('click',event=>{
   const control=event.target.closest?.('button,input[type=submit],a[href],[role=button]')
   if(!control||control.closest('[class*=captcha i],[id*=captcha i],.cf-turnstile'))return
   if(control.form&&control.type==='submit'||/\b(submit|apply|send|complete|next|confirm|continue|review|withdraw)\b/i.test(
      control.innerText||control.value||control.getAttribute('aria-label')||''))invalidate()
 },true)
 for(const type of ['input','change'])document.addEventListener(type,event=>{
   if(event.isTrusted&&event.target.type!=='hidden'&&!event.target.closest?.('[class*=captcha i],[id*=captcha i],.cf-turnstile'))invalidate()
 },true)
 return true
}"""


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def profile_key(ctx):
    return _hash(
        [
            ctx.job["id"],
            ctx.job["apply_url"],
            ctx.job["title"],
            ctx.job["company_name"],
            ctx.answers,
            ctx.cv_text,
        ]
    )


def documents(ctx):
    return [
        hashlib.sha256(Path(f).read_bytes()).hexdigest()
        for f in (ctx.cv_path, ctx.cover_letter_path)
        if f and Path(f).is_file()
    ]


def cleared(page, timeout=6):
    end = time.monotonic() + timeout
    while not page.is_closed() and time.monotonic() < end:
        if not nav.has_challenge(page):
            page.wait_for_timeout(380)
            if not nav.has_challenge(page):
                return True
        page.wait_for_timeout(420)
    return False


def _held(page):
    questions = read_form(page, probe=False)
    return _hash(
        [(q.label, q.kind, q.section, read_value(page, q)) for q in questions if q.kind != "password"]
    )


def park(flow, answers):
    page = flow.page
    token = secrets.token_hex(24)
    frames = list(visible_frames(page))
    if not frames or any(q.kind == "password" for q in read_form(page, probe=False)):
        return False
    for _, frame in frames:
        frame.evaluate(_BIND, [_MARKER, token])
    state = {
        "token": token,
        "time": time.time(),
        "frames": len(frames),
        "url": _hash(page.url),
        "values": _held(page),
        "profile": profile_key(flow.ctx),
        "documents": documents(flow.ctx),
        "job_id": flow.job["id"],
        "pairs": flow.pairs,
        "entered": flow.entered,
        "previously_filled": flow.previously_filled,
        "answers": {key: asdict(a) for key, a in answers.items()},
        "history": [r for r in flow.history if r.get("event") != "Verified form" or r.get("unresolved") == 0],
        "letter_hash": _hash(flow.ctx.letter_body) if getattr(flow.ctx, "letter_body", "") else "",
    }
    path = flow.dir / "challenge.json"
    path.write_text(json.dumps(state))
    path.chmod(0o600)
    return True


def plans(saved):
    return {k: Answer(**v) for k, v in saved.get("answers", {}).items()}


def checkpoint(directory, job_id):
    path = Path(directory) / "challenge.json"
    if not directory or not path.is_file() or (path.parent / "submission.json").exists():
        return None
    try:
        state = json.loads(path.read_text())
        if state["job_id"] == job_id and 0 <= time.time() - state["time"] < LIMIT and state["token"]:
            return state
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def same_tab(page, saved):
    if page.is_closed() or _hash(page.url) != saved["url"]:
        return False
    try:
        frames = list(visible_frames(page))
        if not frames or len(frames) != saved["frames"]:
            return False
        for _, frame in frames:
            if not frame.evaluate(
                """([name,token])=>{
                const h=window[name]
                return !!h&&h.token===token&&h.valid&&h.until>Date.now()
            }""",
                [_MARKER, saved["token"]],
            ):
                return False
        return not nav.has_challenge(page) and not nav.confirmation(page) and _held(page) == saved["values"]
    except Exception:
        return False


def ready_tab(browser, saved):
    found = [p for c in browser.contexts for p in c.pages if same_tab(p, saved)]
    return found[0] if len(found) == 1 else None


def available(waiting):
    """Read existing bot tabs on the normal scheduler tick. Opening Chrome is never required here."""
    from playwright.sync_api import sync_playwright

    from backend.autoapply.browser import CDP_URL, chrome_running

    if not waiting or not chrome_running():
        return None
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(CDP_URL, timeout=5000)
            for job, saved in waiting:
                if ready_tab(browser, saved):
                    return job
    except Exception:
        return None
    return None
