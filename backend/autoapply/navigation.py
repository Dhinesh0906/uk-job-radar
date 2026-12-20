"""Navigation primitives. Separate entering a form, advancing a step and sending it."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit, urlunsplit

from backend.autoapply.form import Question, read_form, visible_frames


def direct_url(url: str) -> str:
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    path = p.path.rstrip("/")
    if host in ("jobs.lever.co", "jobs.eu.lever.co") and re.fullmatch(r"/[^/]+/[^/]+", path):
        path += "/apply"
    elif host == "jobs.ashbyhq.com" and re.fullmatch(r"/[^/]+/[^/]+", path):
        path += "/application"
    elif host == "apply.workable.com" and re.fullmatch(r"(?:/[^/]+)?/j/[^/]+", path):
        path += "/apply/"
    elif host.endswith(".breezy.hr") and re.fullmatch("/p/[^/]+", path):
        path += "/apply"
    else:
        return url
    return urlunsplit(p._replace(path=path))


def vacancy_id(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    params = parse_qs(parsed.query)
    for key, values in params.items():
        if (
            key.lower()
            in {
                "jobid",
                "job_id",
                "jobnumber",
                "requisitionid",
                "jobcode",
                "jobno",
                "vacancyid",
                "postingid",
                "jobref",
                "job_ref",
                "jnum",
                "reqid",
            }
            and values
        ):
            return ("query:" + host, values[0].strip().casefold())
    if "gh_jid" in params:
        return ("greenhouse", params["gh_jid"][0])
    if host.endswith(".greenhouse.io"):
        if "/embed/job_app" in path and params.get("token"):
            return "greenhouse", params["token"][0]
        match = re.search(r"/jobs/(\d+)", path)
        return ("greenhouse", match[1]) if match else None
    if host.endswith(".smartrecruiters.com"):
        found = re.search(r"/(?:publication|posting|job)/([0-9]{10,})(?:[-/]|$)", path, re.I)
        if found:
            return "smartrecruiters.com", found[1]
    for suffix, pat in (
        ("lever.co", r"^/[^/]+/([^/]+)"),
        ("ashbyhq.com", r"^/[^/]+/([^/]+)"),
        ("workable.com", r"/j/([^/]+)"),
        ("breezy.hr", r"/p/([^/]+)"),
        ("bamboohr.com", r"/careers/(\d+)"),
        ("teamtailor.com", r"/jobs/(\d+)"),
        ("oraclecloud.com", r"/job/(\d+)"),
        ("pinpointhq.com", r"/postings/([^/]+)"),
        ("recruitee.com", r"/o/([^/]+)"),
        ("personio.de", r"/job/(\d+)"),
        ("personio.com", r"/job/(\d+)"),
        ("hibob.com", r"/jobs/([^/]+)"),
        ("smartrecruiters.com", r"^/[^/]+/(\d+)"),
    ):
        if host.endswith("." + suffix) and (m := re.search(pat, path, re.I)):
            return suffix, m[1].casefold()
    return None


def conflicting_vacancy(before: str, after: str) -> bool:
    a, b = vacancy_id(before), vacancy_id(after)
    if not (a and b and a[0] == b[0]):
        return False
    if a != b:
        return True
    if a[0] == "smartrecruiters.com":

        def tenant(url):
            path = urlsplit(url).path.strip("/")
            company = re.search(r"(?:^|/)company/([^/]+)", path, re.I)
            return (company[1] if company else path.split("/")[0]).casefold()

        return tenant(before) != tenant(after)
    if a[0] in {"lever.co", "ashbyhq.com"}:
        return (
            urlsplit(before).path.strip("/").split("/")[0].casefold()
            != urlsplit(after).path.strip("/").split("/")[0].casefold()
        )
    return (
        a[0]
        in {
            "bamboohr.com",
            "breezy.hr",
            "teamtailor.com",
            "oraclecloud.com",
            "hibob.com",
            "pinpointhq.com",
            "recruitee.com",
            "personio.de",
            "personio.com",
        }
        and urlsplit(before).hostname != urlsplit(after).hostname
    )


_DANGER = re.compile(
    r"\b(withdraw|delete|cancel|reject application|remove application|log ?out|sign ?out|"
    r"save (?:and |& )?(?:continue |finish |complete )?(?:for )?later|exit|unsubscribe|"
    r"share|talent (?:pool|community)|alert|newsletter|register interest|quick apply with|linkedin|"
    r"auto.?fill|apply using|apply with|similar (?:jobs|roles)|recommend a friend)\b",
    re.I,
)
_ENTRY = re.compile(
    r"^(?:apply(?: now| today| here| online| (?:for|to) (?:(?:this|the) )?(?:job|role|position|vacancy))?"
    r"|(?:i['’]?m|i am) interested|(?:start|begin|open)(?: your| my| a| an)? application"
    r"|application(?: form)?|easy apply|proceed to apply|go to application|start applying|apply manually|"
    r"continue to (?:the )?(?:application|employer(?: website)?|company (?:site|website)|external (?:site|application)|apply)|"
    r"apply on (?:the )?(?:company|employer)(?:[’\']s)? (?:site|website)|go to (?:job|employer site)|"
    r"jetzt bewerben|zur bewerbung|postuler(?: maintenant)?|je postule|solliciteren|solliciteer nu|"
    r"candidati(?: ora)?|aplicar(?: ahora)?|inscribirme|candidatar-me|aplikuj|ansök(?: nu)?|"
    r"apply as (?:a )?guest|continue as (?:a )?guest|fill (?:in|out) (?:the )?application(?: form)?|apply for job)$",
    re.I,
)
_NEXT = re.compile(
    r"^(?:weiter|suivant|continuer|siguiente|continuar|volgende|avanti|próximo|dalej|nästa|"
    r"next(?: step| page| section)?|continue(?: application| to (?:next step|review|application|questions|"
    r"personal details|education|experience|documents))?|save (?:and|&) continue|save (?:and|&) next|"
    r"review(?: (?:your |my )?application| answers)?|go to next step|proceed(?: to review)?|"
    r"save and proceed|continue to the next step|next(?:\s*[:-]\s*|\s+)(?:personal details|experience|education|questions|documents|review|application)|"
    r"continue to (?:the )?next (?:section|page)|save and review|review and continue)(?:\s*\(\d+\s*(?:of|/)\s*\d+\))?$",
    re.I,
)
_FINAL = re.compile(
    r"^(?:(?:i agree (?:and|&) |confirm (?:and|&) |sign (?:and|&) |accept (?:and|&) )?"
    r"(?:submit|send|complete|finish|finali[sz]e|confirm)(?: (?:my|your|the|this|job|this job|an))?"
    r"(?: (?:application(?: form)?|form|candidacy|submission|answers))?(?: now)?|"
    r"apply(?: now| for this (?:job|role|position))?|final submit|send cv|bewerbung (?:ab)?senden|"
    r"envoyer (?:ma|la) candidature|enviar (?:mi |la )?(?:candidatura|solicitud)|"
    r"sollicitatie (?:versturen|verzenden)|invia candidatura|wyślij aplikację|skicka ansökan|"
    r"postuler|solliciteren|jetzt bewerben|aplicar|candidati|aplikuj|ansök)$",
    re.I,
)
_AUTH = re.compile(
    r"^(?:sign ?in(?: with email)?|log ?in|register(?: now)?|create (?:an |your |a |a new )?(?:account|profile)|"
    r"new user|first time user|sign ?up|verify(?: email| code| identity)?|confirm code|submit code|send (?:a )?(?:verification )?code|request code|continue with email)$",
    re.I,
)
_COOKIE = re.compile(
    r"^(?:(?:reject|decline|deny) all(?: cookies| optional cookies)?|reject non-essential(?: cookies)?|"
    r"(?:(?:use|allow|accept) )?(?:strictly )?(?:required|necessary|essential)(?: cookies)? only|"
    r"only (?:strictly )?(?:required|necessary|essential)(?: cookies)?|use (?:necessary|essential) cookies only)$",
    re.I,
)
_TERMINAL = re.compile(r"\b(?:submit(?:ting)?|finish|complete|finalise|finalize|send|confirm|apply)\b", re.I)


def clean_label(label):
    return " ".join((label or "").replace("_", " ").split()).strip(" \t\n[]›»→➔➜✓➤><.!:").strip()


def classify(label: str, *, in_form: bool, tag="", role="", submit=False, auth=False):
    label = clean_label(label)
    if not label or _DANGER.search(label):
        return ""
    if _COOKIE.fullmatch(label):
        return "cookie"
    if _AUTH.fullmatch(label):
        return "auth"
    if not in_form and _ENTRY.fullmatch(label):
        return "entry"
    if re.fullmatch(
        r"(?:add (?:education|experience) entry|add (?:a |another |an )?(?:language|education|degree|school|qualification|project|work experience|experience)|save (?:language|education|experience|entry|record)|edit (?:personal details|education|experience|profile))",
        label,
        re.I,
    ):
        return "edit"
    if _NEXT.fullmatch(label):
        return "next"
    if in_form and _FINAL.fullmatch(label):
        if auth and label.lower() in ("submit", "confirm", "send"):
            return "auth"
        return "final"
    return ""


def has_application(qs: list[Question]) -> bool:
    """A search field, chat attachment or mailing-list signup isn't an application."""
    relevant = [
        q
        for q in qs
        if not re.search(
            r"\b(?:search jobs?|newsletter|subscribe|alerts?|ask me something|filter|chatbot)\b",
            q.label,
            re.I,
        )
    ]
    if any(
        q.kind == "file"
        and re.search(
            r"\bcv\b|resume|résumé|cover letter|transcript", f"{q.label} {q.name} {q.context}", re.I
        )
        and not re.search("autofill|easy apply", q.label, re.I)
        for q in relevant
    ):
        return True
    return any(
        re.search(
            r"\b(?:first name|full name|given name|surname|last name|phone number|mobile|address line|"
            r"authori[sz]ed to work|right to work|sponsorship|education|qualification|experience|cover letter|"
            r"graduat(?:e|ion)|linkedin|motivation|why (?:are|do|would) you)\b",
            q.label,
            re.I,
        )
        for q in relevant
    ) or (len(relevant) >= 2 and any(q.kind == "email" for q in relevant))


@dataclass
class Control:
    label: str
    kind: str
    locator: object
    disabled: bool
    href: str
    frame: object
    in_dialog: bool
    in_form: bool
    tag: str
    native_submit: bool
    owner: str = ""
    card: bool = False
    action: str = ""
    card_text: str = ""


_CONTROLS = r"""() => {
 const roots=[document]
 for (const root of roots) for (const el of root.querySelectorAll('*')) if(el.shadowRoot)roots.push(el.shadowRoot)
 const out=[]
 for (const root of roots) for (const e of root.querySelectorAll('a[href],a[data-sr-track=apply],spl-button,button,input[type=submit],input[type=button],[role=link],[role=tab],[role=button]')) {
    e.removeAttribute('data-radar-nav')
    if(e.hasAttribute('data-bot-qid') || e.form?.hasAttribute('data-radar-excluded') || e.closest('[data-radar-excluded]') || e.matches('[aria-selected=true]') || e.closest('[hidden],[inert],[aria-hidden=true],[class*=oda-chat], [class*=chat-widget], [role=listbox]')) continue
    if(!e.getBoundingClientRect().height || getComputedStyle(e).visibility==='hidden') continue
    if(e.getRootNode()?.host?.localName==='spl-button')continue
    const label=((e.localName==='spl-button' && e.getAttribute('aria-label')) || e.innerText || e.value || e.getAttribute('aria-label') || e.title || e.querySelector('img[alt]')?.alt || '').replace(/\s+/g,' ').trim()
    if(!label || label.length>145) continue
    // Consent managers often have generated class names. Require a nearby, bounded banner.
    const cookieContext=()=>{
      if(e.href || e.form || e.closest('a[href],form,[role=link]'))return false
      for(let n=e.parentElement,i=0;n && i<5 && !n.matches('body,html,main');n=n.parentElement,i++){
        if(n.querySelector('input[type=email],input[type=file],textarea,[data-bot-qid]'))break
        if(n.matches('[id*=cookie i],[class*=cookie i],[id*=consent-banner i],[class*=consent-banner i]'))return true
        const s=n.innerText||''
        if(s.length>2500)break
        if(/\bcookies?\b/i.test(s) && /\b(privacy|essential|necessary|optional|accept|reject|preferences|management|consent|tracking)\b/i.test(s))return true
      }
      return false
    }
    const uid=String(out.length)
    e.setAttribute('data-radar-nav',uid)
    out.push({uid,label,role:e.getAttribute('role'),tag:e.tagName,disabled:!!(e.disabled||e.hasAttribute("disabled")||e.shadowRoot?.querySelector("button:disabled")||e.getAttribute('aria-disabled')==='true'),
      href:e.href||'', form:!!(e.form||e.closest('form')), submit:!!(e.form && e.type==='submit'),
      owner:(e.form||e.closest('form'))?.getAttribute('data-radar-owner')||'',
      action:e.form && e.type==='submit' ? (e.hasAttribute('formaction')?e.formAction:e.form.action) : '',
      card:!!e.closest('article,[class*=job-card i],[class*=listing-item i],[class*=vacancy-card i],[data-job-id],tr'),
      cardText:(e.closest('article,[class*=job-card i],[class*=listing-item i],[class*=vacancy-card i],[data-job-id],tr')?.innerText||'').replace(/\s+/g,' ').slice(0,350),
      dialog:!!e.closest('dialog,[role=dialog],[aria-modal=true],.modal'), cookie:/reject|decline|deny|only/i.test(label) && cookieContext()})
 }
 return out
}"""


def controls(page, *, in_form: bool, auth: bool = False) -> list[Control]:
    result = []
    for _, frame in visible_frames(page):
        for row in frame.evaluate(_CONTROLS):
            kind = classify(
                row["label"],
                in_form=in_form,
                role=row["role"],
                tag=row["tag"],
                submit=row["submit"],
                auth=auth,
            )
            if not kind:
                continue
            if kind == "cookie" and (not row["cookie"] or row["href"] or row["submit"] or row["form"]):
                continue
            if row["href"] and urlsplit(row["href"]).scheme not in ("http", "https", "file", ""):
                continue
            if (
                kind == "entry"
                and row["submit"]
                and row["form"]
                and row["label"].lower() in ("apply", "apply now")
            ):
                # e.g. a submit on a pre-loaded or currently invisible application.
                if frame.locator("form input[type=email],form input[type=file],form textarea").count():
                    continue
            locator = frame.locator(f'[data-radar-nav="{row["uid"]}"]')
            result.append(
                Control(
                    row["label"],
                    kind,
                    locator,
                    row["disabled"],
                    row["href"],
                    frame,
                    row["dialog"],
                    row["form"],
                    row["tag"],
                    row["submit"],
                    row["owner"],
                    row["card"],
                    row["action"],
                    row["cardText"],
                )
            )
    return result


def choose(items, kind, *, frame=None):
    options = [c for c in items if c.kind == kind and (frame is None or c.frame == frame)]
    if not options:
        return None
    options.sort(key=lambda c: (not c.in_dialog, not c.in_form, c.disabled))
    top = options[0]
    same = [
        o
        for o in options
        if (o.in_dialog, o.in_form, o.disabled) == (top.in_dialog, top.in_form, top.disabled)
    ]
    # Do not apply from a list of unrelated vacancy cards.
    if len({(o.frame, o.owner, o.href, o.action) for o in same}) > 1:
        return None
    if len(same) > 1 and (kind in ("next", "final") or any(o.card for o in same)):
        return None
    return top


def follow(page, target, *, timeout_ms=3500):
    """Follow a popup created by this page only. Click timeouts are errors, never successes."""
    popups = []
    page.on("popup", popups.append)
    try:
        target.click(timeout=timeout_ms)
        if not page.is_closed():
            page.wait_for_timeout(350)
        if popups:
            new = popups[-1]
            new.wait_for_load_state("domcontentloaded", timeout=18000)
            return new
        if page.is_closed():
            raise RuntimeError("tab closed before navigation could be verified")
        return page
    finally:
        page.remove_listener("popup", popups.append)


def press(page, control: Control):
    if control.disabled:
        raise ValueError("navigation control is disabled")
    fresh = control.locator.evaluate(
        """e=>({
        label:((e.localName==='spl-button' && e.getAttribute('aria-label'))||e.innerText||e.value||e.getAttribute('aria-label')||e.title||e.querySelector('img[alt]')?.alt||'').trim(),
        href:e.href||'',submit:!!(e.form && e.type==='submit'),
        action:e.form && e.type==='submit' ? (e.hasAttribute('formaction')?e.formAction:e.form.action) : '',
        disabled:!!e.disabled || e.hasAttribute('disabled') || !!e.shadowRoot?.querySelector('button:disabled') || e.getAttribute('aria-disabled')==='true'
    })""",
        timeout=900,
    )
    if (
        clean_label(fresh["label"]) != clean_label(control.label)
        or _DANGER.search(fresh["label"])
        or fresh["disabled"]
        or fresh["action"] != control.action
        or fresh["href"] != control.href
        or fresh["submit"] != control.native_submit
    ):
        raise ValueError("navigation control changed")
    return follow(page, control.locator)


def fingerprint(page, questions):
    headings = page.locator(
        "h1:visible,h2:visible,h3:visible,[aria-current=step]:visible,[role=dialog]:visible [role=heading]"
    ).all_inner_texts()
    return (
        page.url,
        tuple(" ".join(h.split())[:95] for h in headings[:12]),
        tuple((q.label, q.kind, q.name, q.required) for q in questions),
    )


def settle(page, old=None, *, timeout=7.5):
    """Wait for a stable DOM, including SPAs that replace a step without changing URL."""
    end = time.monotonic() + timeout
    last = None
    since = time.monotonic()
    while True:
        try:
            qs = read_form(page, probe=False)
            stamp = fingerprint(page, qs)
            ready = bool(
                qs
                or controls(page, in_form=False)
                or controls(page, in_form=True)
                or page.locator(
                    'button[type=submit]:visible, [role=alert]:visible, [aria-current=step]:visible, a[href^="mailto:"]:visible'
                ).count()
            )
            if stamp != last:
                last = stamp
                since = time.monotonic()
            if ready and (old is None or stamp != old) and time.monotonic() - since >= 0.34:
                return qs
            if time.monotonic() >= end:
                return qs
        except Exception:
            if page.is_closed() or time.monotonic() >= end:
                raise
        page.wait_for_timeout(180)


_CONFIRM = re.compile(
    r"\b(?:thank(?:s| you) for (?:applying|(?:submitting |sending )?your application)|"
    r"(?:your |the )?application (?:has been |was |is )?(?:successfully )?(?:submitted|received|sent|completed)(?: successfully)?|"
    r"we(?:['’]ve| have)? (?:successfully )?(?:received|got) your application|"
    r"you(?:['’]ve| have) (?:successfully |already |previously )?applied (?:to|for)|successfully submitted your application)\b",
    re.I,
)
_CONFIRM_PATH = re.compile(
    r"/(?:job_app/confirmation|applications?/(?:confirmation|success|submitted)|thank[-_]?you(?:-for-applying)?|application[-_]submitted|submission[-_]confirmation)/?$",
    re.I,
)
_INVALID = re.compile(
    r"\b(?:failed to submit|unable to submit|could not submit|not submitted|not been submitted|already applied|application already exists|correct (?:the|these) errors|invalid code|something went wrong|try again later)\b",
    re.I,
)


def confirmation(page, *, baseline=None) -> tuple[str, ...]:
    """Use newly appeared application-specific evidence. A footer saying 'Thank you' never counts."""
    evidence = []
    for _, frame in visible_frames(page):
        try:
            body = " ".join(frame.inner_text("body", timeout=1300).split())
        except Exception:
            continue
        if (
            _INVALID.search(body)
            or frame.locator("[aria-invalid=true]:visible, [role=alert]:visible:not(:empty)").count()
            and frame.locator(
                "[aria-invalid=true]:visible, input:invalid:visible, textarea:invalid:visible, select:invalid:visible"
            ).count()
        ):
            continue
        for match in _CONFIRM.finditer(body):
            # "If you've applied to several roles" and "the role you've applied for" are
            # common field instructions and privacy notices on live, untouched forms.
            left = body[max(0, match.start() - 110) : match.start()]
            if re.search(
                r"\b(?:if|whether|when|once|after|before|until|where|that|role|position|job|vacancy|roles|what|which|why|how|have|did)\s*$",
                left,
                re.I,
            ):
                continue
            if re.search(r"\b(?:if|whether|when|once|after|before|until)\b[^.!?]{0,55}$", left, re.I):
                continue
            evidence.append(match[0].casefold())
            break
        path = urlsplit(frame.url).path
        if (
            _CONFIRM_PATH.search(path)
            and not frame.locator("input[type=email]:visible,textarea:visible,input[type=file]").count()
        ):
            evidence.append(path)
    return tuple(x for x in evidence if x not in (baseline or ()))


def has_challenge(page):
    """Only visible interactive challenges. An invisible badge by itself needs no intervention."""
    if re.search(
        r"(?:captcha page|human verification|security check|access denied|are you a (?:robot|human))",
        page.title(),
        re.I,
    ):
        return True
    if (urlsplit(page.url).hostname or "").endswith((".captcha-delivery.com", ".perfdrive.com")):
        return True
    for f in page.frames:
        if f == page.main_frame or not re.search(
            r"recaptcha|hcaptcha|captcha-delivery|challenges.cloudflare.com", f.url, re.I
        ):
            continue
        try:
            host = f.frame_element()
            box = host.bounding_box()
            if not box or box["height"] < 60 or box["width"] < 100 or not host.is_visible():
                continue
            if f.locator("[aria-checked=true]").count() or host.evaluate(
                "e=>e.getBoundingClientRect().right<=0"
            ):
                continue
            if "captcha-delivery.com" in f.url and box["height"] > 100:
                return True
            if f.locator("[role=checkbox]:visible,[id*=challenge]:visible,canvas:visible").count():
                return True
        except Exception:
            continue
    return bool(
        re.search(
            r"(?:verify (?:that )?you(?: are|['’]re) (?:a )?human|complete (?:the|this) (?:captcha|puzzle)|i['’]?m not a robot|press (?:and|&) hold to (?:verify|confirm))",
            page.inner_text("body", timeout=1500),
            re.I,
        )
    )


def errors(page):
    found = []
    for _, frame in visible_frames(page):
        for line in frame.locator(
            "[role=alert]:visible, .error-message:visible, [data-error-message]:visible, .validation-summary-errors:visible, [class*=field-error]:visible"
        ).all_inner_texts():
            line = " ".join(line.split())
            if line and re.search(
                r"\brequired\b|\binvalid\b|\bcannot\b|\bmust\b|\bfailed\b|please (?:enter|choose|provide|complete|select|correct)|not valid|is missing|there (?:is|are) \d+ (?:issue|error)",
                line,
                re.I,
            ):
                found.append(line[:190])
    return list(dict.fromkeys(found))[:8]


_CONTACT = re.compile(r"/(?:get-in-touch|contact(?:[-_]?us)?|enquir(?:y|ies))/?(?:\.html?)?$", re.I)
_NON_JOB = re.compile(
    r"\b(?:book a demo|request (?:a )?(?:demo|quote)|newsletter|join (?:our|the) mailing list|subscribe|book (?:a )?consultation|register for (?:a |this )?course|sales enquiry)\b",
    re.I,
)


def is_contact(url):
    return bool(_CONTACT.search(urlsplit(url).path))


def compatible_target(origin: str, target: str) -> bool:
    """Permit the employer and recognised recruitment portals, never arbitrary destinations."""
    from backend.scrapers.vacancy_identity import PLATFORMS, host_matches, public_url

    if not target:
        return True
    first, other = urlsplit(origin), urlsplit(target)
    if first.scheme in ("file", "about") or first.hostname in ("localhost", "127.0.0.1"):
        return first.scheme == other.scheme and first.hostname == other.hostname and first.port == other.port
    if not public_url(target) or other.scheme != "https":
        return False
    a, b = (first.hostname or "").removeprefix("www."), (other.hostname or "").removeprefix("www.")
    if a == b or (a and b.endswith("." + a)):
        return True
    domains = tuple(h for group in PLATFORMS.values() for h in group) + (
        "hibob.com",
        "applytojob.com",
        "dayforcehcm.com",
        "icims.com",
        "taleo.net",
        "jobvite.com",
        "njoyn.com",
        "avature.net",
        "oracle.com",
        "dover.com",
        "jobs.gem.com",
        "join.com",
        "comeet.com",
        "jobtrain.co.uk",
        "tal.net",
    )
    return host_matches(b, domains) and not conflicting_vacancy(origin, target)


def title_evidence(page, job_title: str) -> bool:
    """Require a vacancy title on non-ATS landing pages before using an application/contact route."""
    from backend.scrapers.vacancy_identity import titles_match

    def simple(s):
        return re.sub(r"[^a-z0-9]+", " ", s.casefold()).strip()

    def clean(s):
        return simple(
            re.split(
                r"[\u00b7|]|\b(?:view details|view role|remote|full[- ]time|part[- ]time)\b", s, flags=re.I
            )[0]
        )

    wanted = clean(job_title)
    if len(wanted) < 4:
        return False
    headings = page.locator(
        "h1:visible,h2:visible,[role=heading]:visible,[class*=job-title i]:visible"
    ).all_inner_texts()
    values = [*headings[:14], page.title()]
    for raw in values:
        one = clean(raw)
        if len(one) < 4 or len(one) > 170:
            continue
        if titles_match(one, wanted) or one == wanted:
            return True
        if (
            len(one.split()) >= 2
            and len(wanted.split()) >= 2
            and (wanted.startswith(one + " ") or (" " + wanted + " ") in (" " + one + " "))
            and not re.search(r"\b(senior|lead|staff|manager|director|principal)\b", one.replace(wanted, ""))
        ):
            return True
    return False


def application_evidence(page, qs, job, *, entered=False):
    """Reject sales, contact and mailing list forms even on the employer's own careers pages."""
    if is_contact(page.url):
        return False
    has_cv = any(
        q.kind == "file" and re.search(r"\bcv\b|resume|résumé|cover letter", q.label, re.I) for q in qs
    )
    has_role = any(
        q.kind in ("radio", "combobox", "select")
        and re.search(r"\b(?:position|vacancy|role applied|job title)\b", q.label, re.I)
        and any(clean_label(s).casefold() == clean_label(job["title"]).casefold() for s in q.options)
        for q in qs
    )
    if has_role and has_cv:
        return True
    heads = " ".join(page.locator("h1:visible,h2:visible,form:visible legend:visible").all_inner_texts()[:8])
    if _NON_JOB.search(heads) and not has_cv:
        return False
    if not compatible_target(job["apply_url"], page.url):
        return False
    for q in qs:
        if (
            q.root
            and q.root.url not in ("about:blank", "about:srcdoc", "")
            and not compatible_target(page.url, q.root.url)
        ):
            return False
    if entered or vacancy_id(page.url) or (has_cv and title_evidence(page, job["title"])):
        return True
    explicit = any(
        r.kind == "final" and re.search("application|candidacy|apply", r.label, re.I)
        for r in controls(page, in_form=True)
    )
    return explicit and (title_evidence(page, job["title"]) or urlsplit(page.url).scheme in ("file", "about"))


def wait_enabled(page, kind, select, *, timeout=3):
    """Uploads and asynchronous validation can keep navigation disabled briefly."""
    until = time.monotonic() + timeout
    while True:
        item = select(controls(page, in_form=True), kind)
        if not item or not item.disabled or time.monotonic() >= until:
            return item
        page.wait_for_timeout(200)
