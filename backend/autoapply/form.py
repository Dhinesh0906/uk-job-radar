"""Read an application form from the page structure and fill it.

Reading tags every question's element(s) with ``data-bot-qid`` so filling later targets exactly the
control that was read, whatever the platform's markup looks like.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from playwright.sync_api import Page

_READ_FORM_JS = Path(__file__).with_name("form_reader.js").read_text(encoding="utf-8")


@dataclass
class Question:
    qid: str
    kind: str
    question: str
    description: str = ""
    options: list[str] = field(default_factory=list)
    required: bool = False
    maxlength: int | None = None
    context: str = ""
    elementId: str = ""
    section: str = ""
    root: Any = field(default=None, repr=False, compare=False)  # Frame the field lives in (None = main page)
    many_options: bool = False  # long dropdowns (countries, schools): answer is typed and searched

    name: str = ""
    placeholder: str = ""
    autocomplete: str = ""
    invalid: bool = False
    error: str = ""
    multiple: bool = False
    chooser: bool = False
    owner: str = ""
    identity: str = ""
    location_picker: bool = False
    picked_city: tuple[str, str] | None = field(default=None, repr=False, compare=False)

    @property
    def label(self) -> str:
        return re.sub(
            r"\s*(?:\((?:required|optional)\)|\*\s*required)\s*$", "", self.question, flags=re.I
        ).strip(" *✱✳✻✽:")


LONG_LIST = 40
ACTION_MS = 2400
_SKIP_FRAME = re.compile(
    r"(^|[./_-])(?:recaptcha|hcaptcha|captcha-delivery|turnstile|doubleclick|youtube|vimeo|intercom|hotjar|sharethis|chatbot|livechat)(?:[./_-]|$)|challenges\.cloudflare\.com",
    re.I,
)


def _norm(s: Any) -> str:
    return " ".join(str(s if s is not None else "").casefold().split()).strip()


def _r(page: Page, root: Any) -> Any:
    return root if root is not None else page


def _sel(q: Question) -> str:
    return f'[data-bot-qid="{q.qid}"]'


def _control(page: Page, q: Question):
    return _r(page, q.root).locator(_sel(q))


def visible_frames(page: Page):
    """Ignore hidden tracking frames, embedded puzzles and chat. Keep the actual form iframe."""
    for idx, frame in enumerate(page.frames):
        if frame == page.main_frame:
            yield idx, frame
            continue
        if frame.is_detached() or _SKIP_FRAME.search(frame.url[:240]):
            continue
        try:
            host = frame.frame_element()
            if (
                host.is_visible()
                and not host.evaluate("""e => !!e.closest('[hidden],[inert],[aria-hidden=true]') ||
                    /recaptcha|hcaptcha|challenge|job assistant|live chat/i.test([e.title,e.name,e.id].join(' '))""")
            ):
                yield idx, frame
        except Exception:
            if not frame.is_detached():
                raise


def read_form(page: Page, option_cache: dict | None = None, *, probe: bool = True) -> list[Question]:
    """Read without activating controls when probe=False. Never silently drop a broken frame."""
    out = []
    for idx, frame in visible_frames(page):
        try:
            raw = frame.evaluate(_READ_FORM_JS, "q" if idx == 0 else f"f{idx}q")
        except Exception:
            if frame.is_detached():
                continue
            raise
        occurrences = {}
        for row in raw:
            q = Question(**row)
            q.root = None if frame == page.main_frame else frame
            if q.root and q.kind == "richtext" and not q.label:
                q.question = frame.frame_element().evaluate("""e => e.getAttribute('aria-label') ||
                  e.closest('label')?.innerText || e.previousElementSibling?.innerText || e.title || ''""")
            if (
                q.kind in ("text", "number")
                and not q.elementId
                and not q.name
                and out
                and out[-1].kind == "combobox"
                and out[-1].label == q.label
                and out[-1].root == q.root
            ):
                continue
            scope = str(id(frame)) if q.root else "main"
            stable_id = q.name or q.elementId
            if q.kind == "file" or re.match(
                r"^(?:bfe-|FabricTextField-|react-select-|:r\w+:|input_files_input_)", stable_id
            ):
                stable_id = ""
            base = (scope, q.owner, _norm(q.section), q.kind, _norm(q.label), stable_id)
            n = occurrences.get(base, 0)
            occurrences[base] = n + 1
            q.identity = json.dumps((*base, n), ensure_ascii=False)
            out.append(q)
    for q in out:
        if q.kind != "combobox":
            continue
        key = (page.url, q.identity)
        cached = (option_cache or {}).get(key)
        if cached:
            q.options = cached
        elif probe and not read_value(page, q):
            q.options = probe_options(page, q)
            if option_cache is not None and q.options:
                option_cache[key] = q.options
        q.many_options = (
            len(q.options) > LONG_LIST
            or not q.options
            or _control(page, q).evaluate_all(
                """els => !!els[0]?.matches('button, [role=button], [aria-autocomplete=list]:not([id^=question_])')"""
            )
        )
    return out


_PLACEHOLDER = re.compile(
    r"^[\s\-–—]*(?:(?:please\s+)?(?:choose|select)(?:\s+(?:(?:a|an|one|your|the)\s+)?[\w /-]{0,55})?|type here|start typing|search|pick one|no file (?:chosen|selected)|\(clicked — state not exposed\))?[\s.…\-–—]*$",
    re.I,
)


def is_placeholder(value: str) -> bool:
    return not value.strip() or bool(_PLACEHOLDER.fullmatch(value.strip()))


def _best_match(texts: list[str], wanted: str) -> int | None:
    """Only unambiguous matches. A substring such as 'No' in 'Not applicable' is insufficient."""
    v = _norm(wanted)
    if not v:
        return None
    opts = list(map(_norm, texts))
    if v in opts:
        return opts.index(v) if opts.count(v) == 1 else None
    if v in ("yes", "no", "y", "n") or len(v) < 3 and not v.startswith("+"):
        return None
    if v.startswith("+") and v[1:].isdigit():
        hits = [i for i, t in enumerate(opts) if re.search(rf"(?<!\d)\+?{v[1:]}(?!\d)", t)]
    else:
        hits = [i for i, t in enumerate(opts) if re.match(rf"^{re.escape(v)}(?:\s*[,(/–-]|\s+[$£€])", t)]
    return hits[0] if len(hits) == 1 else None


_READ_VALUE_JS = r"""
(els, {kind,options,locationPicker}) => {
  const clean = t => (t || '').replace(/\s+/g,' ').trim()
  const e=els[0]
  if (!e)return ''
  if(['checkbox','radio','buttons'].includes(kind)) {
    const chosen = els.filter(x=>{
      if(x.matches('input[type=radio],input[type=checkbox]')) return x.checked
      const a=x.getAttribute('aria-checked')??x.getAttribute('aria-pressed')??x.getAttribute('aria-selected')
      if(a!==null)return a==='true'
      if(['checked','on','selected','active'].includes(x.getAttribute('data-state')))return true
      return /(?:^|[\s_-])(?:is-)?(?:selected|active|checked)(?:$|[\s_-])/i.test(x.className)
    })
    return chosen.map(x=>options[+x.getAttribute('data-bot-opt')]).join(', ')
  }
  if(kind==='file') {
    if(e.files?.length)return [...e.files].map(f=>f.name).join(', ')
    // SmartRecruiters empties the native input when the portal stores an attachment.
    // Require the exact component's server receipt and its visible filename together.
    const zone=e.getRootNode()?.host
    if(zone?.localName==='spl-dropzone' && zone.files?.length===1 && !zone.matches('[aria-invalid=true]')) {
      const f=zone.files[0], name=f.name||f.fileName
      const rows=Array.from(zone.shadowRoot?.querySelectorAll('li.c-spl-file-list-item')||[])
      if(f.fileId && name && rows.length===1 && rows[0].getClientRects().length &&
         !rows[0].querySelector('[role=alert],[aria-invalid=true],[role=progressbar]') &&
         Array.from(rows[0].querySelectorAll('span')).some(t=>clean(t.innerText)===name))return name
    }
    const p=e.closest('careers-ui-upload-document-control,[data-role=dropzone],[role=group],.file-upload,.form-element,.form-group,[class*=upload-field]')||e.parentElement
    if(!p || p.querySelectorAll('input[type=file]').length>1)return ''
    const chip=p.querySelector('[class*=filename i],[class*=file-name i],[data-role=preview],[class*=attachment-name]')
    return clean(chip?.innerText || '').match(/\b[^/\\]*\.(?:pdf|docx?|rtf)\b/i)?.[0]||''
  }
  if(kind==='select')return [...e.selectedOptions].filter(o=>o.value!==''&&!o.disabled).map(o=>clean(o.text)).join(', ')
  if(kind==='richtext')return e.innerText.trim()
  if(kind==='chips') {
    const cont=e.closest('b-chip-input,mat-chip-grid,[data-chip-input]')||e.parentElement
    return [...cont.querySelectorAll('b-chip,mat-chip-row,mat-chip,[role=row],[data-chip]')].map(x=>clean(x.innerText).replace(/(\s+remove|×)$/i,'')).filter(Boolean).join(', ')
  }
  if(kind==='combobox') {
    if(locationPicker){
      const records=e.parentElement?.querySelectorAll(':scope > input[type=hidden][name=selectedLocation]')
      if(records?.length!==1 || !records[0].value || !e.value)return ''
      try {
        const selection=JSON.parse(records[0].value)
        return selection?.id && clean(selection.name)===clean(e.value) ? clean(e.value) : ''
      } catch {return ''}
    }
    if(e.matches('button,[role=button]')){
      const picker=e.getRootNode()?.host
      if(picker?.localName==='spl-select' && picker.value){
        const item=Array.from(picker.querySelectorAll('spl-select-option')).find(x=>x.value===picker.value || x.getAttribute('value')===picker.value)
        if(item)return clean(item.textContent)||clean(item.getAttribute('label'))
      }
      return clean(e.innerText)
    }
    const tags=e.closest("spl-tags-list")
    if(tags) {
        const selected=e.getRootNode()?.host?.value
        const chips=Array.from(tags.shadowRoot?.querySelectorAll('spl-tag[label]')||[])
        if(Array.isArray(selected) && selected.length===chips.length && chips.every(c=>selected.includes(c.id)))
            return chips.map(c=>clean(c.getAttribute("label"))).join(', ')
        return ''
    }
    const wrap=e.closest('[class*="__control"],[class*="-control"],[class*="select-control"],[class*="value-container"]')||e.parentElement
    const chosen=[...(wrap?.querySelectorAll('[class*="singleValue" i], [class*="single-value" i],[class*="multiValue" i][class*="label" i], [class*="multi-value__label"],[data-selected-value]')||[])]
    if(chosen.length)return chosen.map(x=>clean(x.innerText)).filter(Boolean).join(', ')
    if(e.getAttribute('aria-valuetext'))return e.getAttribute('aria-valuetext')
    if(e.getAttribute('aria-expanded')==='true' || e.matches('[class*=react-select]') || wrap?.querySelector('[class*=placeholder i]'))return ''
    if(e.matches('input,textarea')) {
      if(e.hasAttribute('data-radar-searching'))return ''
      if((e.hasAttribute('aria-controls')||e.getAttribute('aria-autocomplete')==='list') &&
         !e.hasAttribute('data-radar-chosen') && !e.readOnly) return ''
      return (e.value||'').trim()
    }
    return clean(e.innerText)
  }
  if (kind==='tel' && e.value){
    const prefix=clean(e.closest('.iti')?.querySelector('.iti__selected-dial-code')?.innerText)
    if(/^\+\d{1,4}$/.test(prefix))return prefix+' '+e.value
  }
  return e.type==='password'?'':(e.value||'')
}"""


def read_value(page: Page, q: Question) -> str:
    """Read the displayed choice, including custom toggles, without waiting on stale selectors."""
    try:
        v = (
            _control(page, q).evaluate_all(
                _READ_VALUE_JS, {"kind": q.kind, "options": q.options, "locationPicker": q.location_picker}
            )
            or ""
        )
        if q.kind in ("select", "combobox", "file", "buttons") and is_placeholder(v):
            return ""
        return v
    except Exception:
        return ""


def document_receipt(page: Page, name: str, role: str) -> bool:
    """Recognise a replacement chip only in a matching document section, including open shadow roots."""
    for _, frame in visible_frames(page):
        if frame.evaluate(
            r"""([name,role])=>{
          const roots=[document]
          const labels={cv:/\b(?:resume|résumé|cv|curriculum vitae)\b/i,cover_letter:/cover\s*(?:letter|note)|motivation letter/i,
                        transcript:/transcript|mark\s*sheet/i}
          if(!labels[role])return false
          for(const r of roots)for(const e of r.querySelectorAll('*')){
            if(e.shadowRoot)roots.push(e.shadowRoot)
            if(!e.getBoundingClientRect().height || getComputedStyle(e).visibility==='hidden')continue
            if(![...e.childNodes].some(n=>n.nodeType===3 && n.nodeValue.trim()===name))continue
            for(let p=e.parentElement,i=0;p&&i<9;p=p.parentElement||p.getRootNode().host,i++){
              if(p.matches('form,body,html') || p.querySelectorAll('input[type=file]').length>1)break
              const t=(p.innerText||'').replace(name,'')
              if(/failed|try again|too large|could not upload|unsupported format|uploading|in progress/i.test(t))break
              if(p.getAttribute('data-radar-document')===role)return true
              if(/autofill|easy apply|photo|avatar/i.test(t))break
              if(Object.values(labels).filter(re=>re.test(t)).length>1)break
              if(labels[role].test(t))return true
            }
          }
          return false
        }""",
            [name, role],
        ):
            return True
    return False


def _file_in_slot(page: Page, q: Question, name: str) -> bool:
    if not name:
        return False
    value = read_value(page, q)
    if value:
        return name in [s.strip() for s in value.split(", ")]
    return _control(page, q).evaluate_all(
        """(els, name) => {
        const el=els[0]
        if(!el)return false
        for(let p=el.parentElement,i=0;p&&i<7;p=p.parentElement,i++){
          if(p.matches('body, form, html') || p.querySelectorAll('input[type=file], [data-bot-qid]:not(input[type=file])').length>1)break
          if((p.innerText||'').split(/\\n/).some(line=>line.trim()===name))return true
        }
        return false
    }""",
        name,
    )


def is_filled(page: Page, q: Question, attached_files: tuple[str, ...] = ()) -> bool:
    """File evidence belongs to one slot. Never use a filename from elsewhere in the body."""
    if q.kind == "file":
        return (
            _file_in_slot(page, q, attached_files[0])
            if len(attached_files) == 1
            else bool(read_value(page, q))
        )
    return bool(read_value(page, q).strip())


def _digits(v: str) -> str:
    return re.sub(r"\D", "", v or "")


def _phone_ok(shown: str, wanted: str) -> bool:
    actual, expected = _digits(shown), _digits(wanted)
    return bool(expected) and (
        actual == expected or (len(expected) > 10 and len(actual) == 10 and expected.endswith(actual))
    )


def city_picker(q: Question) -> bool:
    return q.kind == "combobox" and (
        q.location_picker
        or _norm(q.label)
        in {
            "city",
            "current city",
            "current location",
            "home city",
            "city of residence",
            "your location (city, country)",
            "location (city, country)",
            "current location (city, country)",
            "current city and country",
            "city, country",
            "city and country",
            "location (city)",
            "location",
            "city / town",
            "city/town",
            "town/city",
            "city, state",
        }
    )


def matches(page: Page, q: Question, expected: Any, *, actual: str | None = None) -> bool:
    """Compare against the intended answer. A non-empty default is not evidence of success."""
    if expected in (None, "", []):
        return False
    if q.kind == "file":
        return _file_in_slot(page, q, Path(str(expected)).name)
    shown = read_value(page, q) if actual is None else actual
    if q.kind == "checkbox" and len(q.options) == 1 and _norm(expected) == "no" and not q.required:
        return not shown and _control(page, q).count() == 1
    if not shown.strip():
        return False
    if q.kind == "checkbox" and len(q.options) == 1:
        return _norm(expected) in ("yes", "true", "checked", _norm(q.options[0])) or expected == q.options
    if isinstance(expected, list):
        if q.kind in ("checkbox", "select"):
            target = [_norm(o) for o in q.options if o in expected]
            return len(expected) == len(target) and _norm(shown) == ", ".join(target)
        return sorted(_norm(v) for v in expected) == sorted(_norm(t) for t in shown.split(", "))
    wanted = str(expected)
    if q.kind == "tel" or re.fullmatch(
        r"(?:contact |mobile |home )?(?:phone|telephone|mobile)(?: number)?", q.label, re.I
    ):
        return _phone_ok(shown, wanted)
    if q.kind in ("select", "combobox"):
        if city_picker(q):
            # The plan records the entire vetted option. A city prefix alone can match the wrong country.
            return _norm(shown) == _norm(wanted) or q.picked_city == (_norm(wanted), _norm(shown))
        if q.label.lower() == "phone country code":
            digits = _digits(wanted)
            if digits:
                return bool(re.search(rf"(?<!\d)\+?{re.escape(digits)}(?!\d)", shown))
            if wanted.casefold() == "india" and shown == "+91":
                return True
        return _best_match([shown], wanted) is not None
    if q.kind == "url" or wanted.startswith("http"):
        return shown.strip().rstrip("/") == wanted.strip().rstrip("/")
    if q.kind == "number" or re.search(r"\b(salary|desired pay|compensation)\b", q.label, re.I):
        if re.fullmatch(r"[-+]?\d[\d,.]*", wanted):
            return shown.replace(",", "").strip(" £$€") == wanted.replace(",", "")
    if q.kind == "richtext":
        return " ".join(shown.split()) == " ".join(wanted.split())
    return shown.strip() == wanted.strip()


def _menu(root, ctl):
    owner = ctl.evaluate(
        """e => e.getAttribute('aria-controls') || e.getAttribute('aria-owns') ||
                       e.getAttribute('data-menu-id') || (e.closest('b-single-select') && 'list__'+e.id) || ''""",
        timeout=800,
    )
    if owner:
        panel = root.locator(f"[id={json.dumps(owner)}]:visible")
        if panel.count() == 1:
            return panel
    panels = root.locator(
        "[role=listbox]:visible, [role=tree]:visible, .cdk-overlay-pane.b-select-panel:visible, [role=menu]:visible, .fab-Menu:visible"
    )
    # Some portal overlays render two lists simultaneously. Never mix their choices.
    if panels.count() == 1 and (not owner or owner.startswith("list__")):
        return panels
    return None


_OPTION_SEL = (
    "[role=option]:visible, [role=treeitem]:visible, [role=menuitemradio]:visible, mat-option:visible"
)


def _options(root, ctl):
    if ctl.get_attribute("aria-expanded") == "false":
        return None, []
    if ctl.evaluate(
        "e=>e.getAttribute('aria-expanded')==='true' && e.getRootNode()?.host?.localName==='spl-select'"
    ):
        options = root.locator("spl-select:has([aria-expanded=true]) spl-select-option:visible")
        if options.count():
            return options, options.evaluate_all(
                "es=>es.map(e=>e.disabled?'':e.textContent.replace(/\\s+/g,' ').trim())"
            )
    if ctl.evaluate(
        """e=>!!e.parentElement?.querySelector(':scope > input[type=hidden][name=selectedLocation]')"""
    ):
        panel = ctl.locator("..").locator(".dropdown-results:visible")
        if panel.count() != 1:
            return None, []
        options = panel.locator(":scope > .dropdown-location:visible, :scope > [role=option]:visible")
    else:
        panel = _menu(root, ctl)
        if panel is None:
            return None, []
        options = panel.locator(_OPTION_SEL)
    names = options.evaluate_all(r"""items => items.map(o => {
      const host=o.getRootNode()?.host
      const outer=host?.localName==='spl-dropdown-item' ? host.getRootNode()?.host : null
      if(o.matches('[aria-disabled=true],:disabled')||host?.disabled||outer?.disabled)return ''
      const text=n=>(n?.innerText||n?.getAttribute?.('aria-label')||n?.textContent||'').replace(/\s+/g,' ').trim()
      return text(o)||(outer?.localName==='spl-select-option' ? text(outer) : '')||text(host)
    })""")
    return options, names


def _close_menu(page, ctl):
    try:
        if ctl.count() and (
            ctl.get_attribute("aria-expanded", timeout=500) == "true"
            or ctl.evaluate("e=>e===e.getRootNode().activeElement", timeout=500)
        ):
            page.keyboard.press("Escape")
            ctl.blur(timeout=500)
    except Exception:
        pass


def probe_options(page: Page, q: Question) -> list[str]:
    """Inspect just the active popup. Never press Enter or pick anything during discovery."""
    ctl = _control(page, q)
    if not ctl.count() or ctl.evaluate("e=>!!e.form && e.type==='submit'"):
        return []
    try:
        ctl.click(timeout=1400)
        for _ in range(4):
            page.wait_for_timeout(100)
            _, names = _options(_r(page, q.root), ctl)
            if any(names):
                return list(dict.fromkeys(t for t in names if t))
    except Exception:
        return []
    finally:
        _close_menu(page, ctl)
    return []


def _pick(page: Page, q: Question, wanted: str) -> str:
    root = _r(page, q.root)
    ctl = _control(page, q)
    if matches(page, q, wanted):
        return read_value(page, q)
    if not ctl.count() or ctl.evaluate("e=>!!e.form && e.type==='submit'"):
        raise ValueError("picker was replaced or is a submit control")
    try:
        ctl.click(timeout=ACTION_MS)
        page.wait_for_timeout(140)
        options, names = _options(root, ctl)
        pick = _best_match(names, wanted)
        if pick is None:
            # Search only the owning editor or the search field inside the popup it just opened.
            if ctl.evaluate("e=>e.matches('input,textarea')&&!e.readOnly", timeout=600):
                editor = ctl
            else:
                active = root.locator("input:focus:visible")
                editor = (
                    active
                    if active.count() == 1
                    and active.evaluate(
                        """e=>!!e.closest('[role=listbox],[role=dialog],.cdk-overlay-pane,.fab-Menu,[role=menu]') ||
                     (e.type==='search' && e.hasAttribute('aria-controls'))"""
                    )
                    else None
                )
            if editor:
                term = wanted.partition(",")[0] if re.search(r"\bcity|location\b", q.label, re.I) else wanted
                if re.fullmatch(r"\+\d+", term):
                    term = term[1:]
                ctl.evaluate("e=>e.setAttribute('data-radar-searching','1')", timeout=600)
                editor.fill(term, timeout=ACTION_MS)
                page.wait_for_timeout(170)
            end = time.monotonic() + (2.4 if editor else 0.75)
            while time.monotonic() < end:
                options, names = _options(root, ctl)
                pick = _best_match(names, wanted)
                if pick is not None:
                    break
                page.wait_for_timeout(120)
        if pick is None or options is None:
            raise ValueError("no unambiguous matching option in this dropdown")
        chosen = names[pick]
        # Resolve by label again just before the click so a late search response cannot swap rows.
        hits = options.filter(
            has_text=re.compile(r"^\s*" + r"\s+".join(map(re.escape, chosen.split())) + r"\s*$", re.I)
        )
        if hits.count() == 1:
            hits.click(timeout=ACTION_MS)
        elif options.nth(pick).get_attribute("aria-label", timeout=450) == chosen:
            options.nth(pick).click(timeout=ACTION_MS)
        else:
            raise ValueError("dropdown choices changed or are ambiguous")
        page.wait_for_timeout(100)
        if ctl.count():
            ctl.evaluate(
                """e=>{e.removeAttribute('data-radar-searching')
                            e.setAttribute('data-radar-chosen','1')}""",
                timeout=600,
            )
        if city_picker(q):
            # Legacy callers use the search term. Retain only the exact selected label from this read.
            q.picked_city = (_norm(wanted), _norm(chosen))
        return chosen
    finally:
        _close_menu(page, ctl)


def _tick(box, wanted: bool = True) -> None:
    """Click once per change, using the associated label for off-screen styled inputs."""
    state = """e=>e.matches('input') ? e.checked : e.getAttribute('aria-checked')==='true'"""
    if box.evaluate(state, timeout=800) == wanted:
        return
    if box.evaluate(
        "e=>e.matches('input') && (!!e.labels?.length && (e.offsetWidth<3||getComputedStyle(e).opacity==='0'))"
    ):
        box.evaluate("e => e.labels[0].click()")
    else:
        try:
            box.click(timeout=1300)
        except Exception:
            if not box.count() or box.evaluate(state, timeout=500) == wanted:
                return
            if not box.evaluate("e=>!!e.labels?.length && !e.disabled"):
                raise
            box.evaluate("e=>e.labels[0].click()")


def _native_select(ctl, answer) -> None:
    answers = answer if isinstance(answer, list) else [answer]
    entries = ctl.evaluate("""e=>[...e.options].map(o=>[o.disabled?'':o.text.trim(),o.value])""", timeout=800)
    indices = []
    for val in answers:
        i = _best_match([t for t, _ in entries], str(val))
        if i is None or not entries[i][1]:
            raise ValueError("no matching selection")
        indices.append(i)
    ctl.select_option(index=indices, timeout=ACTION_MS)


def _chips(page: Page, q: Question, answer) -> None:
    ctl = _control(page, q)
    values = answer if isinstance(answer, list) else re.split(r"[,;]\s*", str(answer))
    for v in values[:12]:
        if not str(v).strip() or _norm(v) in [_norm(t) for t in read_value(page, q).split(", ")]:
            continue
        ctl.fill(str(v), timeout=ACTION_MS)
        page.wait_for_timeout(240)
        options, names = _options(_r(page, q.root), ctl)
        index = _best_match(names, str(v))
        if index is not None:
            options.nth(index).click(timeout=ACTION_MS)
        elif not any(names) and ctl.evaluate(
            "e=>!!e.closest('b-chip-input,mat-chip-grid,[data-chip-input]')"
        ):
            # Prevent the browser's implicit form submit during tag entry.
            ctl.evaluate("""e=>{const f=e.form||e.closest('form'); if(!f)return;
                const stop=ev=>{ev.preventDefault();ev.stopImmediatePropagation()};
                f.addEventListener('submit',stop,true);setTimeout(()=>f.removeEventListener('submit',stop,true),500)}""")
            ctl.press("Enter", timeout=900)
        else:
            ctl.fill("", timeout=900)
            raise ValueError("skill is not in this list")
        page.wait_for_timeout(100)
        if _norm(v) not in [_norm(t) for t in read_value(page, q).split(", ")]:
            raise ValueError("chip was not committed")


def fill_question(page: Page, q: Question, answer: Any, *, method: str = "auto") -> None:
    """Use the ID of the exact control from this read. The caller verifies again after rerenders."""
    ctl = _control(page, q)
    if not ctl.count():
        raise ValueError("control was replaced, re-read the form")
    if matches(page, q, answer):
        return
    if q.kind == "file":
        from backend.autoapply.facts import document_key

        ctl.evaluate(
            """(e,key)=>{
            const box=e.closest('[data-role=dropzone],.file-upload,.form-group,[role=group],.ashby-application-form-field-entry,fieldset,careers-ui-upload-document-control')||e.parentElement
            if(box&&!box.matches('body,html,form')&&box.querySelectorAll('input[type=file]').length<=1)box.setAttribute('data-radar-document',key)
        }""",
            document_key(q),
            timeout=1000,
        )
        if q.chooser and ctl.evaluate("e=>!!e.form && e.type==='submit'"):
            raise ValueError("submit button cannot be used for file upload")
        if not Path(str(answer)).is_file():
            raise ValueError("this document is unavailable")
        if q.chooser:
            upload_chooser(page, q, answer)
        else:
            ctl.set_input_files(str(answer), timeout=3500)
        page.wait_for_timeout(250)
        return
    if q.kind in ("text", "email", "tel", "url", "number", "textarea", "search", "date", "month", "richtext"):
        value = str(answer)
        if q.kind == "tel" and value.strip().startswith("+"):
            dial = ctl.evaluate(
                """e=>(e.closest('.iti')?.querySelector('.iti__selected-dial-code')?.innerText||'').trim()"""
            )
            if dial:
                if not re.fullmatch(r"\+\d{1,4}", dial) or not value.strip().startswith(dial + " "):
                    raise ValueError("Phone picker and applicant country code disagree")
                value = _digits(value[len(dial) :])
        if q.maxlength and len(value) > q.maxlength:
            if q.kind == "tel" and q.maxlength == 10 and len(_digits(value)) >= 10:
                value = _digits(value)[-10:]
            else:
                raise ValueError("answer exceeds character limit")
        if q.kind == "number" and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", value):
            raise ValueError("no exact numeric answer")
        if method != "keys":
            ctl.fill(value, timeout=ACTION_MS)
            ctl.blur(timeout=800)
            page.wait_for_timeout(130)
            if matches(page, q, answer):
                return
            if not ctl.count() or q.kind in ("date", "month", "richtext"):
                raise ValueError("input changed or rejected the value")
            if method == "fill":
                raise ValueError(
                    "The site cleared or changed this value on blur. Inspect it or use the typing tool"
                )
        if method == "keys" and (len(value) > 300 or any(ord(c) < 32 for c in value)):
            raise ValueError("This value cannot be safely typed with keys")
        ctl.fill("", timeout=ACTION_MS)
        typed = (
            _digits(value)[-10:] if method == "auto" and q.kind == "tel" and read_value(page, q) else value
        )
        delay = (55 if len(typed) < 90 else 12) if method == "keys" else (16 if len(typed) < 100 else 1)
        ctl.press_sequentially(typed, delay=delay, timeout=max(ACTION_MS, len(typed) * (delay + 25)))
        ctl.blur(timeout=800)
        page.wait_for_timeout(100)
        if not matches(page, q, answer):
            raise ValueError("answer did not survive blur")
    elif q.kind == "select":
        _native_select(ctl, answer)
    elif q.kind == "chips":
        _chips(page, q, answer)
    elif q.kind == "combobox":
        for v in answer if isinstance(answer, list) else [answer]:
            _pick(page, q, str(v))
    elif q.kind in ("radio", "buttons", "checkbox"):
        values = answer if isinstance(answer, list) else [answer]
        if q.kind == "checkbox" and len(q.options) == 1:
            if _norm(answer) in ("yes", "true", "checked"):
                values = q.options
            elif _norm(answer) == "no" and not q.required:
                values = []
        idx = [_best_match(q.options, str(v)) for v in values]
        if None in idx or (len(idx) != 1 and q.kind != "checkbox"):
            raise ValueError("invalid set of choices")
        for i in range(len(q.options)):
            if i not in idx and q.kind != "checkbox":
                continue
            target = _r(page, q.root).locator(f'{_sel(q)}[data-bot-opt="{i}"]')
            if q.kind == "buttons":
                if target.evaluate("e=>!!e.form && e.type==='submit'"):
                    raise ValueError("submit button cannot be used as a choice")
                target.click(timeout=ACTION_MS)
            else:
                _tick(target, i in idx)
    else:
        raise ValueError(f"unsupported control: {q.kind}")


def upload_chooser(page: Page, q: Question, path) -> None:
    """A dedicated upload button can open a system picker or a nested Add Document dialog."""
    root = _r(page, q.root)
    ctl = _control(page, q)
    choosers = []
    page.on("filechooser", choosers.append)
    try:
        ctl.click(timeout=ACTION_MS)
        modal = root.locator(
            "dialog[open]:visible,[role=dialog]:visible,[aria-modal=true]:visible,.cdk-overlay-pane:visible,[class*=upload-modal]:visible"
        )
        end = time.monotonic() + 3
        while time.monotonic() < end and not choosers and not modal.count():
            page.wait_for_timeout(120)
        if choosers:
            choosers[0].set_files(str(path), timeout=3200)
            return
        if modal.count() != 1 or not re.search(
            r"add (?:a )?(?:file|document)|upload|choose file|drop (?:your )?file", modal.inner_text(), re.I
        ):
            raise ValueError("no matching document dialog opened")
        slot = modal.locator("input[type=file]")
        if slot.count() != 1:
            raise ValueError("document dialog has no unique upload control")
        slot.set_input_files(str(path), timeout=4000)
        done = modal.get_by_role(
            "button", name=re.compile(r"^(done|add document|add file|save document)$", re.I)
        )
        end = time.monotonic() + 14
        while time.monotonic() < end and modal.count():
            if Path(path).name in modal.inner_text() and done.count() == 1 and done.is_enabled():
                done.click(timeout=ACTION_MS)
                modal.wait_for(state="hidden", timeout=3000)
                break
            page.wait_for_timeout(200)
        if modal.count():
            raise ValueError("document upload never completed")
    finally:
        page.remove_listener("filechooser", choosers.append)
