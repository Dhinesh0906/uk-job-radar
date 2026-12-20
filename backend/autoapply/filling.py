"""Bounded, convergent form filling. Every pass observes the live controls again."""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from backend.autoapply import guard
from backend.autoapply.answerer import Answer, _rule_answer, answer_all
from backend.autoapply.facts import document_key, language_choice, languages
from backend.autoapply.form import (
    Question,
    document_receipt,
    fill_question,
    matches,
    probe_options,
    read_form,
    read_value,
    visible_frames,
)

CHECK_ROUNDS = 6
_EMPTY = (None, "", [])


def key(q: Question):
    return q.identity or (q.section, q.label.lower(), q.kind, q.elementId or q.name or q.qid)


def _precheck(q, ctx):
    # Required references and AI-use declarations must be honoured even if we never generate an answer.
    if q.kind in ("file", "password"):
        return
    verdict = guard.check(q.label, "", ctx.answers, kind=q.kind, required=q.required, context=q.section)
    if verdict.action == "skip_job":
        raise guard.SkipJob(verdict.reason)


def validate(q: Question, a: Answer, ctx) -> bool:
    """Both generated and corrected values must go through this path before any write."""
    if a.needs_human or a.source == "skip" or a.value in _EMPTY:
        return False
    if q.kind == "file":
        approved = {
            "cv": ctx.cv_path,
            "cover_letter": ctx.cover_letter_path,
            "transcript": ctx.answers.get("transcript"),
        }
        expected = approved.get(document_key(q))
        if not expected or str(a.value) != str(expected) or not Path(str(expected)).is_file():
            a.value, a.source, a.note, a.needs_human = (
                "",
                "guard",
                "document does not match this slot",
                q.required,
            )
            return False
        return True
    v = guard.check(
        q.label,
        a.value,
        ctx.answers,
        kind=q.kind,
        required=q.required,
        options=None if q.many_options else (q.options or None),
        context=q.section,
    )
    if v.action == "skip_job":
        raise guard.SkipJob(v.reason)
    if v.action == "refuse":
        a.value, a.source, a.note, a.needs_human = "", "guard", v.reason, q.required
        return False
    if v.action == "fix":
        if q.kind == "checkbox" and len(q.options) == 1 and guard._polarity(str(v.value)) == "no":
            a.value, a.source, a.note, a.needs_human = (
                "",
                "guard",
                "cannot agree to this statement",
                q.required,
            )
            return False
        a.value, a.source, a.note = v.value, "guard", v.reason
    return True


@dataclass
class Inspection:
    pairs: list[tuple[str, str]]
    problems: list[str]
    fields: list[dict[str, Any]]

    @property
    def signature(self):
        return [
            (f.get("section", ""), f["label"], f["kind"], f["required"], f["on_page_now"], f["invalid"])
            for f in self.fields
        ]

    def save(self, run_dir: Path, tag: str):
        payload = {
            "still_missing": self.problems,
            "fields": self.fields,
            "verified": sum(f["verified"] for f in self.fields),
            "required": sum(f["required"] for f in self.fields),
            "required_verified": sum(f["required"] and f["verified"] for f in self.fields),
        }
        for path in [run_dir / "answers.json", run_dir / f"answers-{tag}.json"]:
            path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))


def inspect(page, questions, answers, *, require_plan=True) -> Inspection:
    """Measure what actually stuck, including failed optional writes and validation errors."""
    pairs, problems, rows = [], [], []
    for q in questions:
        if q.kind == "password":
            continue
        a = answers.get(key(q))
        value = read_value(page, q)
        intended = bool(a and a.value not in _EMPTY and a.source != "skip" and not a.needs_human)
        ok = (matches(page, q, a.value, actual=value) if intended else bool(value)) and not q.invalid
        title = q.label or q.name or f"unnamed {q.kind} control"
        why = ""
        if q.invalid:
            why = q.error or "site marked this value invalid"
        elif a and a.needs_human and q.required:
            why = a.note or "no verified answer"
        elif q.required and require_plan and not intended:
            why = (a.note if a else "") or "no verified answer for required field"
        elif q.required and not ok:
            why = "required field still empty" if not value else "required field kept a different value"
        elif intended and not ok:
            why = (
                "could not verify this document"
                if q.kind == "file"
                else "form kept a different value"
                if value
                else "planned answer did not stay in the field"
            )
        elif q.kind == "file" and value and require_plan and not intended:
            why = "unexpected attachment"
        elif a and a.source in ("guard", "skip") and value and require_plan:
            why = "unverified pre-filled value"
        elif require_plan and value and not intended:
            why = "unverified pre-filled value"
        if why:
            problems.append(f"{title[:110]}: {why[:150]}")
        if value and q.kind != "file":
            # A group has one answer. A single checkbox represents assent to its own statement.
            pairs.append((title, "Yes" if q.kind == "checkbox" and len(q.options) == 1 else value))
        rows.append(
            {
                **(asdict(a) if a else {}),
                "qid": q.qid,
                "label": title,
                "section": q.section,
                "kind": q.kind,
                "required": q.required,
                "options": q.options[:60],
                "instructions": q.description,
                "on_page_now": value,
                "verified": bool(ok and not why),
                "invalid": q.invalid,
                "issue": why,
            }
        )
    live = {key(q) for q in questions}
    for k, a in answers.items():
        if k in live or not a.source.startswith("file:") or not a.value:
            continue
        role = a.source.partition(":")[2]
        name = Path(str(a.value)).name
        ok = document_receipt(page, name, role)
        title = a.question or role
        issue = "" if ok else "upload disappeared without a matching document receipt"
        if not ok:
            problems.append(f"{title[:80]}: {issue}")
        rows.append(
            {
                **asdict(a),
                "label": title,
                "section": "",
                "kind": "file",
                "required": getattr(a, "required_file", False),
                "on_page_now": name if ok else "",
                "verified": ok,
                "invalid": not ok,
                "issue": issue,
            }
        )
    return Inspection(pairs, problems, rows)


def _priority(q):
    # Country selection replaces the province widget. CV parsing can overwrite personal details.
    if q.kind == "file":
        return 0
    if re.search(r"\bcountry\b|\bdial[li]ing code\b", q.label, re.I):
        return 1
    if q.kind in ("radio", "buttons", "checkbox", "select", "combobox"):
        return 2
    return 3


def _log_missing(ctx, check):
    for row in check.fields:
        if row["issue"] and row.get("needs_human"):
            guard.note_missing(row["label"], row["issue"], ctx.job.get("company_name", ""), ctx.job.get("id"))


def _write(page, q, a, ctx, log):
    if not validate(q, a, ctx) or matches(page, q, a.value):
        return False
    try:
        fill_question(page, q, a.value)
        return True
    except Exception as exc:
        # Never use a rejected choice as permission to invent a different one.
        log(f"  {q.label[:66]} could not be set ({type(exc).__name__})")
        a.note = "control changed or rejected the planned value"
        return False


def complete(
    page,
    ctx,
    answers,
    cache,
    log,
    *,
    max_rounds=CHECK_ROUNDS,
    plan=answer_all,
    deadline=None,
    still_here=None,
):
    """Fill known fields, then open questions, settle, re-read, and repair only mismatches."""
    previous = None
    failures = {}
    last_options = {}

    def check_step():
        if deadline and time.monotonic() > deadline:
            raise TimeoutError("job time limit reached while filling")
        if still_here and not still_here():
            raise ValueError("the page changed while the form was being filled")

    for rnd in range(max_rounds):
        check_step()
        qs = read_form(page, cache, probe=False)
        for q in qs:
            _precheck(q, ctx)
        unknown = []
        for q in qs:
            k = key(q)
            if q.kind == "combobox":
                # Only inspect unfilled pickers, never disturb a completed control on re-read.
                retry_picker = (
                    failures.get(k) == 1 and k in answers and not matches(page, q, answers[k].value)
                )
                if not q.options and ((k not in answers and not read_value(page, q)) or retry_picker):
                    q.options = probe_options(page, q)
                    if q.options:
                        cache[page.url, q.identity] = q.options
                    q.many_options = q.many_options or len(q.options) > 40
            if q.options:
                current = tuple(q.options)
                if (k in last_options and last_options[k] != current) or (
                    k in answers and k not in last_options and failures.get(k) == 1
                ):
                    # The country or another controlling answer changed this list.
                    answers.pop(k, None)
                    failures.pop(k, None)
                last_options[k] = current
            if k not in answers:
                rule = _rule_answer(q, ctx)
                if rule is not None:
                    if q.kind == "file":
                        rule.required_file = q.required
                    answers[k] = rule
                else:
                    unknown.append(q)
        attempts = 0
        for q in sorted(qs, key=_priority):
            k = key(q)
            a = answers.get(k)
            if not a or failures.get(k, 0) >= 2 or a.needs_human or a.source == "skip" or a.value in _EMPTY:
                continue
            if matches(page, q, a.value):
                continue
            if q.kind == "file" and failures.get(k):
                continue
            check_step()
            attempts += 1
            changed = _write(page, q, a, ctx, log)
            failures[k] = failures.get(k, 0) + 1
            if q.kind == "file" and changed:
                page.wait_for_timeout(300)
            if q.kind == "combobox" and not changed:
                cache.pop((page.url, q.identity), None)
        if unknown:
            # Earlier answers can hide dependent controls. Plan only fields still on the live step.
            live = read_form(page, cache, probe=False)
            live_by_key = {key(q): q for q in live}
            pending = [live_by_key[key(q)] for q in unknown if key(q) in live_by_key]
            if pending:
                log(f"  Planning {len(pending)} open questions from the CV and Answer Bank")
                proposed = plan(pending, ctx)
                check_step()
                # Model calls can take minutes. Rebind to the same question, never the old index.
                by_qid = {q.qid: q for q in pending}
                now = {key(q): q for q in read_form(page, cache, probe=False)}
                for a in proposed:
                    asked = by_qid.get(a.qid)
                    q = now.get(key(asked)) if asked else None
                    if not q or (asked.options and asked.options != q.options):
                        continue
                    _precheck(q, ctx)
                    a.qid = q.qid
                    answers[key(q)] = a
                    if a.source != "skip" and not a.needs_human and a.value not in _EMPTY:
                        check_step()
                        _write(page, q, a, ctx, log)
                        attempts += 1
                        failures[key(q)] = 1
        page.wait_for_timeout(420 if attempts else 320)
        check_step()
        qs = read_form(page, cache, probe=False)
        check = inspect(page, qs, answers)
        unseen = any(key(q) not in answers for q in qs)
        log(f"  Pass {rnd + 1} checked {len(qs)} controls, {len(check.problems)} unresolved")
        if not unseen and not check.problems and not attempts:
            break
        if not unseen and check.signature == previous and not attempts:
            break
        previous = check.signature
    # Always inspect AFTER the final repair, including fields revealed on the last pass.
    qs = read_form(page, cache, probe=False)
    result = inspect(page, qs, answers)
    _log_missing(ctx, result)
    return qs, result


def fill_language_row(page, ctx, log):
    """HiBob renders a second inline form after Add. Commit a complete, supported language row."""
    for _, frame in visible_frames(page):
        section = frame.locator('[data-testid="efc-languages"]:visible')
        if section.count() != 1:
            continue
        current = section.inner_text()
        if any(re.search(rf"\b{re.escape(name)}\b", current, re.I) for name, _ in languages(ctx.answers)):
            return [], []
        if not languages(ctx.answers):
            return [], ["Languages: missing languages in Answer Bank"]
        add = section.locator('button[data-testid="addButton"]:visible, button#addButton:visible')
        if not section.locator("careers-ui-experience-edit-item:visible").count() and add.count() == 1:
            add.click(timeout=2200)
            page.wait_for_timeout(420)
        qs = read_form(page, probe=False)

        def part(label, qs):
            return next(
                (
                    q
                    for q in qs
                    if q.label.lower() == label
                    and q.kind == "combobox"
                    and "candidatelanguage" in q.elementId.lower()
                ),
                None,
            )

        level = part("proficiency", qs)
        language = part("language", qs)
        if not level or not language:
            return [], ["Languages: language editor did not appear"]
        pick = language_choice(ctx.answers, probe_options(page, level))
        if not pick:
            return [], ["Languages: no exact saved proficiency matches the list"]
        name, v = pick
        try:
            fill_question(page, language, name)
            level = part("proficiency", read_form(page, probe=False))
            if not level:
                return [], ["Languages: missing proficiency selector"]
            fill_question(page, level, v)
            qs = read_form(page, probe=False)
            if not all(
                part(k, qs) and matches(page, part(k, qs), x)
                for k, x in zip(("language", "proficiency"), pick)
            ):
                return [], ["Languages: a choice was not retained"]
            section.get_by_role("button", name=re.compile("^save$", re.I)).click(timeout=2200)
            page.wait_for_timeout(350)
            if (
                section.locator("careers-ui-experience-edit-item:visible").count()
                or name.lower() not in section.inner_text().lower()
            ):
                return [], ["Languages: row was not saved"]
        except Exception as exc:
            log(f"Language editor needs attention ({type(exc).__name__})")
            return [], ["Languages: unable to save a verified row"]
        log("Saved language and proficiency from the Answer Bank")
        return [("Language", name), ("Proficiency", v)], []
    return [], []
