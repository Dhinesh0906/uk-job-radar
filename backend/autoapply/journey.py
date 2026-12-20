"""A single supervised path through public postings, multi-page forms and final review."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from backend.autoapply import agent, challenges, filling, gate, guard, outreach
from backend.autoapply import navigation as nav
from backend.autoapply.context import find_blockers
from backend.autoapply.form import read_form


def _shot(page, path):
    try:
        page.screenshot(
            path=str(path),
            full_page=True,
            timeout=4000,
            mask=[page.locator("input[type=password],input[autocomplete=one-time-code]")],
        )
    except Exception:
        pass


def _job_ok(page, job):
    return (
        nav.compatible_target(job["apply_url"], page.url)
        and not nav.conflicting_vacancy(job["apply_url"], page.url)
        and agent._same_job_page(page, job.get("title", ""))
    )


def _auth_page(page, qs):
    if any(
        q.kind == "password"
        or re.search(
            r"\b(?:verification code|one.time (?:pass ?code|password)|passcode|otp)\b", q.label, re.I
        )
        for q in qs
    ):
        return True
    if len(qs) > 4 or any(q.kind == "file" for q in qs):
        return False
    return bool(
        re.search(
            r"verify your (?:identity|email)|one.time (?:pass ?code|password)|sign in to (?:apply|continue)|enter your email (?:address )?to (?:start|continue)|"
            r"(?:enter|type) (?:the |your )?(?:verification|security|confirmation) code",
            page.inner_text("body", timeout=1500)[-2500:],
            re.I,
        )
    )


def _has_final(page):
    return any(
        c.kind == "final" and not nav._ENTRY.fullmatch(nav.clean_label(c.label))
        for c in nav.controls(page, in_form=True)
    )


def _target(page, items, kind, qs):
    owners = {(q.root or page.main_frame, q.owner) for q in qs if q.required or q.kind in ("file", "email")}
    if len(owners) == 1:
        frame, owner = next(iter(owners))
        for group in (
            [c for c in items if c.frame == frame and c.owner == owner],
            [c for c in items if c.frame == frame and not c.owner],
        ):
            if any(c.kind == kind for c in group):
                return nav.choose(group, kind)
        return None
    if len(owners) > 1 and len({c.owner for c in items if c.kind == kind}) > 1:
        return None
    return nav.choose(items, kind)


def _has_sensitive_form(page, qs):
    return any(
        q.kind in ("file", "password")
        or re.search(r"\b(?:e-?mail|phone|address|name|salary|visa|right to work)\b", q.label, re.I)
        for q in qs
    )


class Journey:
    """An agent can assist with an unusual widget or sign-in, never own the final click."""

    def __init__(
        self,
        ctx,
        run_dir: Path,
        log,
        *,
        pause=False,
        review=None,
        deadline=None,
        allow_submit=True,
        plan=None,
        reviewer=None,
        assist=None,
        transport=None,
        eligible=None,
        resume=None,
    ):
        self.ctx = ctx
        self.job = ctx.job
        self.dir = run_dir
        self.log = log
        self.pause = pause
        self.review = review
        self.allow_submit = allow_submit
        self.deadline = deadline or time.monotonic() + 35 * 60
        self.plan = plan
        self.reviewer = reviewer
        self.assist = assist
        self.transport = transport
        self.eligible = eligible or (lambda: True)
        self.resume = resume
        self.history = []
        self.pairs = []
        self.page = None
        self.visits = {}
        self.support_calls = 0
        self.previously_filled = False
        self.entered = False
        if resume:
            self.previously_filled = resume.get("previously_filled", False)
            self.entered = resume.get("entered", False)
            self.pairs = [tuple(pair) for pair in resume.get("pairs", [])]
            self.history = list(resume.get("history", []))
        self.files = {
            "cv": ctx.cv_path,
            "cover_letter": ctx.cover_letter_path,
            "transcript": ctx.answers.get("transcript", ""),
        }

    def event(self, name, **info):
        self.history.append({"event": name, "host": urlsplit(self.page.url).hostname, **info})
        tmp = self.dir / "steps.tmp"
        tmp.write_text(json.dumps(self.history, indent=2, ensure_ascii=False))
        tmp.replace(self.dir / "steps.json")
        self.log(name + " " + " ".join(f"{k}={v}" for k, v in info.items())[:230])

    def stop(self, reason):
        self.event("STOP", reason=reason[:400])
        if not self.page.is_closed():
            _shot(self.page, self.dir / "needs-review.png")
        return "needs_you"

    def challenge(self, answers=None):
        # Give passive checks time to finish. Never interact with challenge controls.
        self.event("Waiting for browser verification")
        if challenges.cleared(self.page):
            return None
        if (
            not self.pause
            and self.allow_submit
            and not self.resume
            and not (self.dir / "submission.json").exists()
            and _job_ok(self.page, self.job)
        ):
            if challenges.park(self, answers or {}):
                return self.stop(
                    "Complete the human verification in the open tab. Leave Submit to the bot. Other jobs continue"
                )
        return self.stop("Human verification required. This attempt will not submit automatically")

    def email(self, route):
        if self.previously_filled or self.pairs or self.resume or (self.dir / "submission.json").exists():
            return self.stop("An application is already in progress. No email fallback")
        if os.getenv("AUTO_APPLY_EMAIL_APPLICATIONS", "1") == "0":
            return self.stop("Application emails are disabled in settings")
        self.event("Checking application email", route=route.kind, channel="email")
        msg, body = outreach.compose(route, self.ctx, self.dir)
        if self.pause and (not self.review or not self.review(self.page, self.dir, [], {})):
            return "aborted"
        if not self.allow_submit:
            self.event("Email preview ready", route=route.kind, channel="email")
            return "ready_for_review"
        issues = gate.audit(
            self.dir,
            [("Application introduction", body), ("Cover letter text", self.ctx.letter_body)],
            self.ctx.answers,
            self.ctx.prompt_block(),
            reviewer=self.reviewer,
        )
        if issues:
            return self.stop("Email review failed. " + " | ".join(issues[:3]))

        def still_valid():
            return (
                time.monotonic() < self.deadline
                and not self.page.is_closed()
                and self.eligible()
                and not nav.has_challenge(self.page)
                and _job_ok(self.page, self.job)
                and self.page.url == route.vacancy_url
                and outreach.find_route(self.page, self.job) == route
            )

        outreach.deliver(self.page, route, msg, self.dir, transport=self.transport, final_check=still_valid)
        self.event("Email accepted by Gmail", channel="email", route=route.kind)
        return "applied"

    def help(self, goal, mode):
        """Hand back the active tab as soon as a structured step is reachable."""
        if self.support_calls >= 3 or not self.allow_submit or self.assist is False:
            return False
        self.support_calls += 1
        self.event("Assisting", mode=mode)
        old = nav.fingerprint(self.page, read_form(self.page, probe=False))

        def handback(pg):
            self.page = pg
            if pg.is_closed() or not _job_ok(pg, self.job):
                return True
            qs = read_form(pg, probe=False)
            if mode == "auth":
                return not _auth_page(pg, qs) and (nav.has_application(qs) or _has_final(pg))
            return nav.fingerprint(pg, qs) != old and (
                nav.has_application(qs) or _has_final(pg) or _auth_page(pg, qs)
            )

        fn = self.assist or agent.run_agent
        return fn(
            self.page,
            goal=goal,
            facts=self.ctx.prompt_block(),
            files=self.files,
            company=self.job["company_name"],
            job_title=self.job["title"],
            run_dir=self.dir,
            log=lambda d, m: self.log(m),
            success=nav._CONFIRM,
            fix_only=True,
            prior_fill=self.previously_filled,
            handback=handback,
            mode=mode,
            deadline=self.deadline,
            answers_map=self.ctx.answers,
        )

    def advance(self, btn, qs):
        old = nav.fingerprint(self.page, qs)
        if any(
            t
            and (
                not nav.compatible_target(self.job["apply_url"], t)
                or nav.conflicting_vacancy(self.job["apply_url"], t)
            )
            for t in (btn.href, btn.action)
        ):
            return False
        self.event("Navigate", action=btn.kind, control=btn.label)
        before = self.page
        self.page = nav.press(self.page, btn)
        new_qs = nav.settle(self.page, old, timeout=8)
        return self.page != before or nav.fingerprint(self.page, new_qs) != old

    def drive(self, page):
        self.page = page
        self.dir.mkdir(parents=True, exist_ok=True)
        if (self.dir / "submission.json").exists():
            return self.stop("A submission is already recorded for this attempt")
        nav.settle(self.page)
        if self.resume:
            self.event("Resumed after human verification")
        for step in range(1, 29):
            if time.monotonic() > self.deadline:
                return self.stop("Application time limit reached")
            pg = self.page
            if pg.is_closed():
                return self.stop("The application tab was closed")
            if not self.eligible():
                return self.stop("The job is no longer available for automatic application")
            if nav.has_challenge(pg) and not _job_ok(pg, self.job):
                return self.stop("Browser verification required before the job page opens")
            if not _job_ok(pg, self.job):
                return self.stop("The page points to a different vacancy or an unverified site")
            if not self.previously_filled and outreach.closed(pg.inner_text("body", timeout=1800)[:18000]):
                raise guard.SkipJob("Vacancy closed or no longer recruiting")
            qs = read_form(pg, probe=False)
            active = (
                nav.has_application(qs) or self.previously_filled or ((qs or self.entered) and _has_final(pg))
            )
            auth = _auth_page(pg, qs)
            if not active and nav.has_challenge(pg):
                if held := self.challenge():
                    return held
                continue
            items = nav.controls(pg, in_form=bool(active), auth=auth)
            cookie = nav.choose(items, "cookie")
            if cookie and not cookie.disabled and not any(h.get("action") == "cookie" for h in self.history):
                self.event("Navigate", action="cookie", control=cookie.label)
                self.page = nav.press(pg, cookie)
                self.page.wait_for_timeout(250)
                continue
            stamp = nav.fingerprint(pg, qs)
            self.visits[stamp] = self.visits.get(stamp, 0) + 1
            if self.visits[stamp] > 2:
                return self.stop("The same step repeated without progress")
            if auth:
                if not self.help(
                    "Complete the portal's sign-in/verification step only. Stop when the application fields appear.",
                    "auth",
                ):
                    return self.stop("Sign-in or verification needs review")
                continue
            if not active:
                entry = nav.choose(items, "entry")
                if not self.entered and not self.resume and (not entry or nav.is_contact(entry.href)):
                    try:
                        route = outreach.find_route(pg, self.job)
                        if route:
                            return self.email(route)
                    except outreach.NeedsReview as exc:
                        return self.stop(str(exc))
                    if entry and nav.is_contact(entry.href):
                        return self.stop("No verified employer mailbox for the contact page")
                if not entry and len([c for c in items if c.kind == "entry"]) > 1:
                    return self.stop("Multiple Apply links lead to different vacancies")
                if entry and not self.entered and not entry.disabled:
                    if not self.advance(entry, qs):
                        return self.stop("Apply did not open a form. No repeat click")
                    self.entered = True
                    continue
                if self.entered and qs and nav.choose(items, "next"):
                    active = True
                elif self.help(
                    "Locate this vacancy's application form only. Do not submit anything.", "entry"
                ):
                    self.entered = True
                    continue
                else:
                    return self.stop("Could not identify the application form for this vacancy")
            if not nav.application_evidence(pg, qs, self.job, entered=self.previously_filled or self.entered):
                return self.stop("This is not a verified application form for the selected vacancy")
            if not self.previously_filled and not qs:
                return self.stop("No candidate fields are visible")
            if any(q.kind == "password" for q in qs):
                return self.stop("Login step unresolved")
            blockers = find_blockers(*[q.label + " " + q.description for q in qs])
            if blockers:
                raise guard.SkipJob(str(blockers[0])[:190])
            self.event("Read form", step=step, fields=len(qs), required=sum(q.required for q in qs))
            answers, cache = {}, {}
            if self.resume and step == 1:
                answers = challenges.plans(self.resume)
            if qs:
                extra, issues = filling.fill_language_row(pg, self.ctx, self.log)
                if issues:
                    return self.stop("; ".join(issues))
                self.pairs.extend(extra)
                expected_url = pg.url
                qs, check = filling.complete(
                    pg,
                    self.ctx,
                    answers,
                    cache,
                    self.log,
                    deadline=self.deadline,
                    still_here=lambda: pg.url == expected_url and _job_ok(pg, self.job),
                    **({"plan": self.plan} if self.plan else {}),
                )
            else:
                check = filling.Inspection([], [], [])
            check.save(self.dir, f"step{step}")
            _shot(pg, self.dir / f"form-step{step}.png")
            self.event(
                "Verified form",
                fields=len(check.fields),
                verified=sum(r["verified"] for r in check.fields),
                required=sum(r["required"] for r in check.fields),
                required_verified=sum(r["required"] and r["verified"] for r in check.fields),
                unresolved=len(check.problems),
            )
            if nav.has_challenge(pg):
                if held := self.challenge(answers):
                    return held
                qs, check = gate.page_review(pg, answers)
            if check.problems:
                # Do not turn a missing fact into a random choice or re-upload a document.
                return self.stop(" | ".join(check.problems[:4]))
            if (
                qs
                and not check.pairs
                and not self.pairs
                and not any(r["verified"] and r["kind"] == "file" for r in check.fields)
            ):
                return self.stop("No verified applicant details on the first step")
            items = nav.controls(pg, in_form=True)
            nxt = _target(pg, items, "next", qs)
            final = _target(pg, items, "final", qs)
            if nxt and final and not final.disabled:
                return self.stop("Next and Submit are both present. Cannot verify which step is current")
            if nxt and (not final or final.disabled):
                if nxt.disabled:
                    nxt = nav.wait_enabled(pg, "next", lambda controls, kind: _target(pg, controls, kind, qs))
                    if not nxt:
                        return self.stop("Next changed during validation")
                local = guard.audit(check.pairs, self.ctx.answers, self.ctx.prompt_block()) + nav.errors(pg)
                if local:
                    return self.stop(" | ".join(local[:3]))
                if nxt.disabled:
                    return self.stop("Next is disabled. Review any required sections")
                if self.pause and not self.review_step(qs, answers, step, check):
                    return "aborted"
                if not self.advance(nxt, qs):
                    return self.stop(" | ".join(nav.errors(self.page) or ["Next did not change the step"]))
                self.previously_filled = True
                self.pairs.extend(check.pairs)
                continue
            if final:
                return self.finish(step, qs, answers, check, final)
            if not self.help(
                "Find the next step or expand the relevant application section. Do not submit.", "step"
            ):
                return self.stop("No unambiguous Next or Submit control")
            self.pairs.extend(check.pairs)
            self.previously_filled = True
        return self.stop("Maximum number of distinct steps reached")

    def review_step(self, qs, answers, step, check):
        if not self.review:
            return False
        if not self.review(self.page, self.dir, qs, answers):
            return False
        fresh, new_check = gate.page_review(self.page, answers)
        if new_check.problems:
            new_check.save(self.dir, f"step{step}-review")
            return False
        check.fields, check.pairs = new_check.fields, new_check.pairs
        return True

    def finish(self, step, qs, answers, check, btn):
        page = self.page
        if btn.disabled:
            btn = nav.wait_enabled(page, "final", lambda controls, kind: _target(page, controls, kind, qs))
            if not btn or btn.disabled:
                return self.stop("Submit is disabled. Review any required sections")
        if any(
            t
            and (
                not nav.compatible_target(self.job["apply_url"], t)
                or nav.conflicting_vacancy(self.job["apply_url"], t)
            )
            for t in (btn.href, btn.action)
        ):
            return self.stop("The submit destination belongs to another vacancy or website")
        if self.pause and not self.review_step(qs, answers, step, check):
            return "aborted"
        qs, live = gate.page_review(page, answers)
        live.save(self.dir, f"step{step}-final")
        if check.signature != live.signature:
            return self.stop("Form changed between filling and final review")
        all_pairs = self.pairs + live.pairs
        if not self.allow_submit:
            problems = live.problems + guard.audit(all_pairs, self.ctx.answers, self.ctx.prompt_block())
            if problems:
                return self.stop(" | ".join(problems[:4]))
            self.event("Dry run reached final review", fields=len(all_pairs))
            return "ready_for_review"
        problems = gate.audit(
            self.dir,
            all_pairs,
            self.ctx.answers,
            self.ctx.prompt_block(),
            live.problems,
            reviewer=self.reviewer,
        )
        if problems:
            return self.stop("Pre-submit review: " + " | ".join(problems[:4]))
        # A remote audit can take seconds. Re-read the actual page before the one permitted click.
        fresh, verified = gate.page_review(page, answers)
        current = _target(page, nav.controls(page, in_form=True), "final", fresh)
        if (
            time.monotonic() > self.deadline
            or not self.eligible()
            or not _job_ok(page, self.job)
            or verified.problems
            or live.signature != verified.signature
            or not current
            or current.disabled
            or current.label != btn.label
            or current.href != btn.href
            or current.action != btn.action
            or current.frame != btn.frame
            or current.owner != btn.owner
        ):
            return self.stop("The form or submit control changed during the audit")
        self.event("Final review passed", checked=len(all_pairs))
        self.page, ok, reason = gate.send_once(page, current, self.dir, self.job["company_name"], self.log)
        if not ok:
            return self.stop(reason)
        self.event("Confirmed by employer")
        return "applied"
