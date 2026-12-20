"""Gemini's per-observation recovery tools. No browser scripts or selectors come from the model."""

from __future__ import annotations

from collections import Counter

from backend.autoapply import filling, form, observation
from backend.autoapply.intent import Rejected

# Never collect the field's contents, DOM, URL, label, or Playwright's argument-bearing call log.
_INSPECT = """e => {
  const r=e.getBoundingClientRect(), x=r.left+r.width/2, y=r.top+r.height/2
  const inside=x>=0 && x<innerWidth && y>=0 && y<innerHeight && !!(r.width && r.height)
  const top=inside && (e.getRootNode().elementFromPoint?.(x,y)||document.elementFromPoint(x,y))
  const covered=!!(top && top!==e && !e.contains(top) && !top.contains(e) && top.control!==e)
  const v=e.validity
  return {
    in_view:inside, covered, blocked_by_dialog:covered && !!top.closest('dialog,[role=dialog],[aria-modal=true]'),
    enabled:!e.matches(':disabled,[aria-disabled=true]'), read_only:!!e.readOnly,
    editable:e.matches('input:not([type=file],[type=radio],[type=checkbox]),textarea') && !e.readOnly,
    has_text:!!e.value, focused:e===e.getRootNode().activeElement, expanded:e.getAttribute('aria-expanded'),
    menu_expected:!!(e.getAttribute('aria-controls') || e.getAttribute('aria-autocomplete')
      || e.parentElement?.querySelector('.dropdown-results,[role=listbox]')),
    invalid:!!(e.getAttribute('aria-invalid')==='true' || (e.willValidate && !v?.valid)),
    constraints:v?['valueMissing','typeMismatch','patternMismatch','tooLong','tooShort','rangeUnderflow',
           'rangeOverflow','stepMismatch','badInput','customError'].filter(k=>v[k]):[],
    max_chars:e.maxLength>0 ? e.maxLength : null,
    busy:!!e.closest('[aria-busy=true]'),
    uncommitted_query:e.hasAttribute('data-radar-searching'),
  }
}"""


def diagnose_exception(exc):
    """Recognise causes without ever forwarding a browser exception containing user input."""
    message = str(exc).lower()
    for phrase, reason in (
        (
            "intercepts pointer events",
            "Another element intercepted the click. Check cookie or dialog controls",
        ),
        ("not attached", "The site replaced this control. Inspect the fresh IDs"),
        ("not visible", "The control is not visible. Reveal it and inspect the new screenshot"),
        ("not enabled", "The control is disabled. Check prerequisites or wait for the page"),
        ("not editable", "The control cannot be typed into. Inspect it for a picker"),
        ("strict mode violation", "The control is ambiguous. Inspect the new list"),
        ("not stable", "The control is moving. Wait for the page to settle"),
        ("execution context was destroyed", "The page navigated while reading the control"),
        ("timeout", "Browser timeout. Check whether the last change stuck before retrying"),
    ):
        if phrase in message:
            return reason
    return "The browser could not complete the action. Inspect the fresh observation"


def target_control(flow, obs, target):
    if target in obs.questions:
        q = obs.questions[target]
        if observation.secret(q):
            raise Rejected("Authentication controls are private")
        return form._control(flow.page, q).first
    if target in obs.buttons:
        return obs.buttons[target].locator
    raise Rejected("Unknown control")


def inspect_control(flow, obs, target):
    loc = target_control(flow, obs, target)
    result = loc.evaluate(_INSPECT, timeout=1000)
    result["id"] = target
    if target in obs.questions:
        result["visible_choices"] = len(obs.options.get(target) or obs.questions[target].options)
        result["verified"] = any(r.get("qid") == target and r["verified"] for r in obs.report.fields)
    return result


def field_key(obs, target):
    q = obs.questions.get(target)
    return filling.key(q) if q and not observation.secret(q) else None


def button_key(c):
    return c.kind, c.label, c.href, c.action, c.owner


class Recovery:
    """Bind repairs to the failing question. Rebuild the tool list on every fresh photo."""

    def __init__(self):
        self.issue = None
        self.key = None
        self.button = None
        self.diagnostics = None
        self.failures = Counter()
        self.tools = {}
        self.watch = None
        self.turns = 0
        self.replan = False
        self.skip = set()
        self.required = set()

    def fail(self, obs, action, target, reason, step, *, control_failure=False):
        k = field_key(obs, target)
        if control_failure and k and action in {"answer", "type", "search", "typeahead"}:
            self.failures[k, action] += 1
        if not self.issue:
            self.turns = 0
        if not self.issue or k or target in obs.buttons:
            self.key = k
            self.button = button_key(obs.buttons[target]) if target in obs.buttons else None
        self.issue = {"step": step, "action": action or "invalid_decision", "id": target, "error": reason}
        self.diagnostics = None
        self.watch = None

    def current(self, obs):
        if self.key:
            return next((i for i, q in obs.questions.items() if filling.key(q) == self.key), "")
        if self.button:
            return next((i for i, c in obs.buttons.items() if button_key(c) == self.button), "")
        return ""

    def tried(self, q, *actions):
        return sum(self.failures[filling.key(q), action] for action in actions)

    def can_type(self, obs, q, *, menu):
        hint = obs.hints.get(q.qid)
        if not (obs.personal and hint and hint.source and isinstance(hint.value, str)):
            return False
        if menu:
            return (
                q.kind == "combobox"
                and not obs.options.get(q.qid)
                and self.tried(q, "search")
                and not self.tried(q, "typeahead")
            )
        return (
            q.kind in {"text", "tel", "email", "url", "number", "search", "textarea"}
            and self.tried(q, "answer")
            and not self.tried(q, "type")
            and 0 < len(hint.value) <= 300
            and "\n" not in hint.value
            and "\r" not in hint.value
        )

    def can_omit(self, flow, obs, q):
        """Only a demonstrably empty, optional profile detail can be left blank after failed repairs."""
        k = filling.key(q)
        hint = obs.hints.get(q.qid)
        if (
            not obs.personal
            or q.required
            or k in self.required
            or q.invalid
            or k in flow.answers
            or q.kind not in {"text", "url", "combobox"}
            or not hint
            or hint.source
            not in {
                "answer_bank:city",
                "answer_bank:city+country",
                "answer_bank:portfolio",
                "answer_bank:github",
                "answer_bank:linkedin",
            }
            or self.tried(q, "answer", "type", "search", "typeahead") < 2
            or obs.options.get(q.qid)
            or form.read_value(flow.page, q)
        ):
            return False
        return form._control(flow.page, q).first.evaluate("""e=>e.matches('input') && !e.value
            && !e.required && e.getAttribute('aria-required')!=='true'
            && !e.parentElement?.querySelector('input[name=selectedLocation]')?.value""")

    def skipped(self, flow, obs, q):
        return filling.key(q) in self.skip and self.can_omit(flow, obs, q)

    def missing_sources(self, flow, obs):
        return [
            ident
            for ident, hint in obs.hints.items()
            if hint.source
            and hint.value not in ("", None)
            and filling.key(obs.questions[ident]) not in flow.answers
            and not self.skipped(flow, obs, obs.questions[ident])
            and not (
                obs.questions[ident].kind == "checkbox"
                and hint.value == "No"
                and not obs.questions[ident].required
            )
            and hint.source != "file:transcript"
        ]

    def after(self, obs, d, step):
        a, t = d["action"], d.get("id", "")
        self.watch = (
            a,
            t,
            field_key(obs, t),
            button_key(obs.buttons[t]) if t in obs.buttons else None,
            step,
            obs.stamp,
        )

    def observe(self, flow, obs):
        self.required.update(filling.key(q) for q in obs.questions.values() if q.required)
        if not self.watch:
            return
        a, t, key, button, step, old_stamp = self.watch
        self.watch = None
        if flow.pending:
            self.issue = None
            return
        changed = obs.stamp != old_stamp
        actual = next((i for i, q in obs.questions.items() if filling.key(q) == key), "") if key else ""
        row = next((r for r in obs.report.fields if actual and r.get("qid") == actual), None)
        reason = ""
        success = False
        if a in {"answer", "type", "choose"} and row:
            if row["verified"]:
                success = not self.key or key == self.key
            elif obs.questions[actual].kind != "file" and key in flow.answers:
                reason = row["issue"] or "Input failed read-back. Recheck the control"
        elif (
            a in {"search", "typeahead", "expand"}
            and row
            and not obs.options.get(actual)
            and not row["verified"]
        ):
            reason = "No visible choices yet. Wait once, inspect the picker or try its other input method"
        elif a == "cookie":
            success = not any(button_key(c) == button for c in obs.buttons.values())
            if not success:
                reason = "The cookie banner is still present. Inspect or wait for it to close"
        elif a in {"entry", "next", "edit"}:
            if changed:
                success = True
            else:
                reason = "The page did not advance. Check validation, required fields and obstructions"
        elif a == "omit":
            success = bool(actual and self.skipped(flow, obs, obs.questions[actual]))
        if reason:
            flow.feedback = flow.camera.redact(reason)[:245]
            self.fail(obs, a, actual or t, flow.feedback, step, control_failure=True)
            flow.event("Gemini needs another approach", action=a, target=actual or t, reason=flow.feedback)
        elif self.issue and success:
            flow.event("Recovery verified", action=a, target=actual or t, photo=step)
            self.issue = self.key = self.button = self.diagnostics = None
            self.turns = 0
            flow.feedback = "The last action was verified. Continue from this fresh observation."
        elif success:
            self.diagnostics = None

    def describe(self, flow, obs, photo):
        self.tools = {}
        summary = dict(obs.public)
        fields = [dict(r) for r in summary["fields"]]
        summary["fields"] = fields
        for row in fields:
            q = obs.questions[row["id"]]
            if self.skipped(flow, obs, q):
                row.update(omitted=True, use="Already left blank after failed optional field checks")
                row.pop("source", None)
        missing = self.missing_sources(flow, obs)
        if missing and not flow.pending and obs.personal:
            summary["saved_fields_to_verify"] = missing
        if self.diagnostics:
            summary["inspection"] = self.diagnostics
        if not self.issue or flow.pending:
            return summary
        if self.replan:
            self.replan = False
            return summary
        self.turns += 1
        target = self.current(obs)
        info = {**self.issue, "current_id": target or None, "recovery_turn": self.turns}
        if target:
            try:
                info["control"] = inspect_control(flow, obs, target)
            except Exception:
                info["control"] = {"detached_or_private": True}

        def offer(action, ident="", **args):
            data = {"action": action, **args}
            if ident:
                data["id"] = ident
            if data not in self.tools.values():
                self.tools[f"p{photo.step}t{len(self.tools)}"] = data

        for ident, c in obs.buttons.items():
            if c.kind == "cookie" and not c.disabled:
                offer(c.kind, ident)
        if target in obs.questions:
            candidates = [r for r in fields if r["id"] == target]
        else:
            candidates = sorted(
                fields,
                key=lambda r: (
                    not bool(r.get("problem")),
                    r["id"] not in missing,
                    not r.get("required", False),
                ),
            )
        for row in candidates:
            ident = row["id"]
            q = obs.questions[ident]
            if observation.secret(q) or row.get("verified") or row.get("omitted") or not obs.personal:
                continue
            source = row.get("source")
            if source and self.can_type(obs, q, menu=q.kind == "combobox"):
                offer("typeahead" if q.kind == "combobox" else "type", ident, source=source)
            for action in row.get("allowed_actions", ["answer"]):
                if action == "expand":
                    offer(action, ident)
                elif (
                    source
                    and action in {"answer", "search", "choose"}
                    and (not self.tried(q, action) or (action == "answer" and ident in obs.options))
                ):
                    offer(action, ident, source=source)
            if ident == target:
                if self.can_omit(flow, obs, q):
                    offer("omit", ident)
                info["failed_methods"] = [
                    a for a in ("answer", "type", "search", "typeahead") if self.tried(q, a)
                ]
            if len(self.tools) > 10:
                break
        if target and (target in obs.buttons or self.key):
            offer("inspect", target)
            offer("reveal", target)
        if not target or self.button:
            for ident, c in obs.buttons.items():
                if not c.disabled and c.kind in {"entry", "next", "edit", "final"}:
                    if c.kind in {"next", "final"} and (
                        obs.report.problems or missing or not obs.personal or obs.auth
                    ):
                        continue
                    offer(c.kind, ident)
        offer("wait")
        if not any(t["action"] in {"choose", "cookie"} for t in self.tools.values()):
            offer("replan")
        offer("stop", reason="No safe repair for this step")
        info["tools"] = self.tools
        summary["recovery"] = info
        return summary

    def use(self, decision):
        if isinstance(decision, dict) and "tool" in decision:
            name = decision["tool"]
            if set(decision) != {"tool"} or not isinstance(name, str) or name not in self.tools:
                raise Rejected("Copy one current recovery tool name exactly, with no arguments")
            return dict(self.tools[name])
        return decision
