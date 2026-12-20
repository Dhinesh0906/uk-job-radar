"""Email applications only from a verified vacancy or its employer-linked contact page.

Site data may provide one recipient and a job reference. It never controls the sender,
body, extra recipients, attachments, visibility of warnings, or delivery confirmation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import smtplib
import ssl
from dataclasses import asdict, dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from backend.autoapply import gate, markets
from backend.autoapply import navigation as nav
from backend.autoapply.guard import _expected
from backend.filter_rules import work_authorisation
from backend.scrapers.vacancy_identity import (
    is_aggregator_url,
    platform_for,
    public_url,
)

_ADDRESS = re.compile(r"(?<![\w.+-])([a-zA-Z0-9_+.-]{1,64}@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,24})(?![\w-])", re.I)
_RECRUITMENT = re.compile(
    r"^(?:uk[._-]?)?(?:careers?|joinus|jobs?|talent(?:acquisition)?|recruit(?:ing|ment)?|vacanc(?:y|ies)|hr|humanresources|hiring|people|graduate(?:s|recruitment)?|applications?|cv|resumes?|apply)(?:[._-]?(?:team|uk|jobs?))?$",
    re.I,
)
_GENERIC = re.compile(
    r"^(?:info|hello|enquiries|contact|office|enquiry|contactus|admin|general|inquiries)(?:[._-]?uk)?$", re.I
)
_NEVER = re.compile(
    r"sales|market|press|media|service|webmaster|demo|support|helpdesk|privacy|safety|complain|refund|security|abuse|noreply|no.reply|newsletter|legal|finance|account|data.protection|unsubscribe|dpo|billing|partner|technical|investor|accommodation|accessib",
    re.I,
)
_INSTRUCTION = re.compile(
    r"\b(?:apply (?:by|via|here|now|for|to|using)|(?:e[- ]?mail|send|forward|submit|share|attach|post)\b.{0,65}\b(?:c\.?v\.?|resume|résumé|application|cover(?:ing)? letter|portfolio)|"
    r"(?:c\.?v\.?|resume|résumé|applications?) (?:and .{0,25} )?(?:to|by e-?mail|should be (?:sent|submitted))|how to apply|apply$)",
    re.I,
)
_RESTRICTION = re.compile(
    r"\b(?:do not|don't|cannot|will not|won't|never|unable to|not (?:accept|consider))\b.{0,50}\b(?:accept|review|send|forward|email|e-mail|apply by|apply via)\b.{0,40}\b(?:CVs?|resumes?|applications?|e-?mail)\b|"
    r"\b(?:no (?:e-?mailed|e-?mail|speculative|unsolicited) applications?|applications? (?:must|can only) be (?:made|submitted) (?:online|through|via (?:the|our) (?:website|portal|form))|"
    r"(?:no |without (?:a )?|do not (?:attach|include|send) (?:a )?)cover(?:ing)? letter|CV only|resume only|online applications only)\b",
    re.I,
)
_CLOSED = re.compile(
    r"\b(?:this (?:vacancy|role|position|job)(?: is| has been)?(?: now)? (?:closed|filled|expired)|vacancy (?:is )?(?:now )?closed|"
    r"(?:applications?|recruitment) (?:are |is |have |has )?(?:now )?(?:closed|ended)|no (?:current )?vacancy (?:right now|for this role)|"
    r"(?:aren['’]?t|are not|not) (?:currently )?recruiting for this role|no longer (?:accepting applications|hiring|available)|"
    r"job (?:is )?no longer (?:open|posted)|job posting (?:has been |was )?(?:removed|deleted|expired))\b",
    re.I,
)
_PUBLIC_MAIL = {
    "outlook",
    "hotmail",
    "live",
    "gmail",
    "googlemail",
    "yahoo",
    "proton",
    "protonmail",
    "aol",
    "icloud",
    "mail",
    "example",
    "google",
    "microsoft",
    "getintouch",
    "wordpress",
    "wixsite",
    "webflow",
}
_SUFFIXES = (
    "co.uk",
    "ltd.uk",
    "org.uk",
    "com",
    "uk",
    "net",
    "co",
    "org",
    "io",
    "ai",
    "tech",
    "dev",
    "ac.uk",
    "gov.uk",
    "jobs",
    "careers",
    "group",
    "solutions",
    "digital",
    "engineering",
    "software",
    "ca",
    "com.sg",
    "sg",
    "com.my",
    "my",
    "ie",
    "de",
    "nl",
    "fr",
    "es",
    "pt",
    "pl",
    "se",
    "dk",
    "fi",
    "no",
    "be",
    "at",
    "ch",
    "cz",
    "it",
    "ee",
    "lu",
    "is",
    "gr",
    "hu",
    "ro",
    "bg",
    "hr",
    "si",
    "sk",
    "lt",
    "lv",
    "mt",
    "cy",
    "rs",
    "ua",
    "ba",
    "al",
    "mk",
    "me",
    "md",
    "li",
    "mc",
    "ad",
    "sm",
    "com.tr",
    "tr",
    "com.pl",
    "com.ua",
    "com.au",
    "eu",
    "app",
)
_SUPPORTED = re.compile(r"[\w.+-]+@(?:[A-Za-z0-9-]+\.)+[a-zA-Z]{2,24}", re.ASCII)
_MAX_FILE_SIZE = 10 * 1024 * 1024


@dataclass(frozen=True)
class Route:
    address: str
    vacancy_url: str
    source_url: str
    role: str
    kind: str  # direct | contact
    subject: str = ""
    reference: str = ""


class NeedsReview(ValueError):
    """A possible email application is missing trustworthy evidence."""


def closed(text):
    if _CLOSED.search(text or ""):
        return True
    from datetime import date, datetime

    for s in re.findall(
        r"(?:closing date|apply (?:by|before)|application deadline|applications close)\s*[:\-]?\s*(\d{1,2}[./-]\d{1,2}[./-]\d{4}|\d{1,2} [a-zA-Z]{3,9} \d{4}|\d{4}-\d{2}-\d{2})",
        text or "",
        re.I,
    ):
        for fmt in ("%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %B %Y", "%d %b %Y"):
            try:
                if datetime.strptime(s, fmt).date() < date.today():
                    return True
                break
            except ValueError:
                continue
    return False


def _host(url):
    return (
        (urlsplit(url if "://" in url else "https://" + url).hostname or "")
        .lower()
        .removeprefix("www.")
        .strip(".")
    )


def _root(h):
    for suffix in sorted(_SUFFIXES, key=len, reverse=True):
        if h.endswith("." + suffix):
            left = h.removesuffix("." + suffix).split(".")[-1]
            if not left or left in _PUBLIC_MAIL:
                return ""
            return left + "." + suffix
    return ""


def _trusted_employer(job, url):
    if not public_url(url) or not url.startswith("https://") or platform_for(url) or is_aggregator_url(url):
        return ""
    root = _root(_host(url))
    if not root or root != _root(_host(job["apply_url"])):
        return ""
    if job.get("company_domain"):
        return root if _root(_host(job["company_domain"])) == root else ""
    name = re.sub(
        r"[^a-z0-9]", "", re.sub(r"\b(?:limited|ltd|uk|plc|group|inc)\b", "", job["company_name"].lower())
    )
    return root if name and name == root.partition(".")[0].replace("-", "") else ""


def _eligible_address(addr, root, *, contact=False):
    if (
        not isinstance(addr, str)
        or len(addr) > 254
        or not _SUPPORTED.fullmatch(addr)
        or ".." in addr
        or addr.startswith(".")
        or ".@" in addr
        or not root
    ):
        return False
    local, dom = addr.lower().split("@")
    if _NEVER.search(local) or re.search(r"\b(?:g[.-]?mail|yahoo|hotmail|outlook)\b", dom):
        return False
    if dom == root or dom.endswith("." + root):
        return True
    # A UK brand may publish a .com mailbox on its own contact page. Same brand only.
    return bool(
        contact
        and len(root.split(".")[0]) >= 5
        and dom == _root(dom)
        and dom.split(".")[0] == root.split(".")[0]
        and root.endswith((".co.uk", ".uk"))
        and dom.endswith(".com")
    )


def _headline(page, job):
    from backend.scrapers.vacancy_identity import titles_match

    wanted = re.sub(r"[^a-z0-9]+", " ", job["title"].lower()).strip()
    for h in page.locator("h1:visible,h2:visible,[itemprop=title]:visible").all_inner_texts()[:12]:
        title = " ".join(h.split()).strip(" –-|")
        simple = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
        if (
            len(simple.split()) >= 2
            and len(title) <= 132
            and (wanted.startswith(simple + " ") or titles_match(title, job["title"]))
        ):
            return title
    return " ".join(job["title"].split())[:140]


def _links(page):
    return page.locator("a[href]:visible").evaluate_all(r"""nodes=>nodes.map(a=>({
        href:a.href||'', label:(a.innerText||a.getAttribute('aria-label')||a.title||'').replace(/\s+/g,' ').trim(),
        around:(a.closest('p,li,td,address')?.innerText||a.parentElement?.innerText||'').trim().slice(0,310),
        footer:!!a.closest('footer,nav,[role=contentinfo],header')
    })).filter(x=>x.href.length<1300)""")


def _inboxes(body, links, root, *, contact=False):
    """Rank explicit instructions above generic contact mailboxes. Never choose between tied recipients."""
    candidates = {}
    veto = set()

    def add(addr, context, *, cta=False, subject="", footer=False):
        addr = addr.strip().lower()
        if not _eligible_address(addr, root, contact=contact):
            return
        local = addr.partition("@")[0]
        if _RESTRICTION.search(context) or re.search(
            r"\b(?:reasonable adjustments|disability|technical issues|application support|problems? (?:with|submitting)|data protection|for queries only)\b",
            context,
            re.I,
        ):
            veto.add(addr)
            return
        score = 0
        if cta or _INSTRUCTION.search(context) and not footer:
            score = 5 if _RECRUITMENT.fullmatch(local) else 4
        elif _RECRUITMENT.fullmatch(local) and contact:
            score = 3
        elif contact and _GENERIC.fullmatch(local):
            score = 1
        if score and score >= candidates.get(addr, (0, ""))[0]:
            candidates[addr] = (score, subject or candidates.get(addr, (0, ""))[1])

    for row in links:
        if not row["href"].lower().startswith("mailto:"):
            continue
        path = urlsplit(row["href"])
        addr = unquote(path.path).strip()
        params = parse_qs(path.query)
        label = nav.clean_label(row["label"])
        cta = bool(nav._ENTRY.fullmatch(label) or _INSTRUCTION.search(label))
        if not _SUPPORTED.fullmatch(addr) or any(k.lower() in ("cc", "bcc", "to") for k in params):
            if cta:
                raise NeedsReview("The employer email link requests more than one recipient")
            continue
        if any(v.casefold() != addr.casefold() for v in _ADDRESS.findall(label)):
            raise NeedsReview("The displayed address and email link disagree")
        add(
            addr,
            row["around"] if len(row["around"]) < 255 else label,
            cta=cta and not row["footer"],
            subject=next(iter(params.get("subject", [])), ""),
            footer=row["footer"],
        )
    lines = body.splitlines()
    for i, line in enumerate(lines):
        for addr in _ADDRESS.findall(line):
            context = line
            if i and re.fullmatch(r"[\s<>]*" + re.escape(addr) + r"[.>\s]*", line, re.I):
                context = lines[i - 1][-115:] + " " + line
            add(addr, context)
    for addr in veto:
        candidates.pop(addr, None)
    if not candidates:
        return "", ""
    top = max(r[0] for r in candidates.values())
    winners = [addr for addr, c in candidates.items() if c[0] == top]
    if len(winners) != 1:
        raise NeedsReview("Multiple employer inboxes match this role")
    addr = winners[0]
    return addr, candidates[addr][1]


def _subject(subject, role):
    if not subject:
        return ""
    if (
        len(subject) > 145
        or re.search(r"[\r\n<>@\x00-\x1f]|(?:https?://)|(?:^|\b)(?:bcc|cc)\s*:", subject, re.I)
        or re.search(r"\[|{|\byour (?:name|position|role)\b", subject, re.I)
    ):
        raise NeedsReview("Email subject instructions need review")
    tokens = set(re.findall(r"\w{4,}", role.casefold()))
    if not re.search(
        r"\b(?:application|apply|vacancy|job|role|ref)\b", subject, re.I
    ) and not tokens.intersection(re.findall(r"\w{4,}", subject.casefold())):
        raise NeedsReview("The employer email subject is unrelated to the job")
    return " ".join(subject.split())


def find_route(page, job, *, contact_link="", current_only=False):
    """Read only employer-published addresses. No model-generated, pattern-guessed or broker contacts."""
    root = _trusted_employer(job, page.url)
    if not root or not nav.title_evidence(page, job["title"]):
        return None
    body = page.inner_text("body", timeout=2000)
    links = _links(page)
    if closed(body):
        raise NeedsReview("The vacancy appears closed")
    if _RESTRICTION.search(body):
        raise NeedsReview("The employer restricts applications by email or attachments")
    addr, subject = _inboxes(body, links, root)
    role = _headline(page, job)
    source = page.url
    kind = "direct"
    if not addr:
        contacts = {
            l["href"]
            for l in links
            if not l["footer"]
            and nav.is_contact(l["href"])
            and nav._ENTRY.fullmatch(nav.clean_label(l["label"]))
        }
        if contact_link and nav.is_contact(contact_link):
            contacts.add(contact_link)
        if not contacts:
            if re.search(
                r"\b(?:email (?:your |a )?(?:cv|resume|application)|apply (?:by|via) e-?mail)\b", body, re.I
            ):
                raise NeedsReview("No verified employer application email on this posting")
            return None
        if len(contacts) != 1:
            raise NeedsReview("More than one contact page is linked for this role")
        target = next(iter(contacts))
        if _trusted_employer(job, target) != root or _host(target) != _host(page.url):
            raise NeedsReview("The contact page is not on the verified employer website")
        if current_only:
            return None
        # Read the dedicated contact page, never type personal information into a sales form.
        info = page.context.new_page()
        try:
            response = info.goto(target, wait_until="domcontentloaded", timeout=20000)
            if (
                not response
                or response.status >= 400
                or _trusted_employer(job, info.url) != root
                or not nav.is_contact(info.url)
            ):
                raise NeedsReview("Employer contact page could not be verified")
            info.wait_for_timeout(800)
            content = info.inner_text("body", timeout=2500)
            if nav.has_challenge(info) or _RESTRICTION.search(content):
                raise NeedsReview("Contact page restricts applications or requires verification")
            source = info.url
            addr, subject = _inboxes(content, _links(info), root, contact=True)
            kind = "contact"
        finally:
            info.close()
        if not addr:
            raise NeedsReview("Employer contact page has no suitable hiring or general inbox")
    if not markets.resolve(job.get("location", ""), body):
        raise NeedsReview("Verified application country missing from email vacancy")
    if work_authorisation(body)[0] == "explicit_no":
        raise NeedsReview("The listing has a work authorisation restriction")
    reference = ""
    ref = re.search(
        r"\b(?:job ref(?:erence)?|reference (?:code|number)|vacancy (?:number|ref)|requisition id)\s*[:#-]\s*([A-Z0-9-]{3,24})\b",
        body,
        re.I,
    )
    if ref and re.search(r"\d", ref[1]):
        reference = ref[1]
    if (
        re.search(r"subject (?:of|line)|subject\s*:|quote (?:the )?ref", body, re.I)
        and not subject
        and not reference
    ):
        raise NeedsReview("The posting has specific email subject requirements")
    return Route(addr, page.url, source, role, kind, _subject(subject, role), reference)


def contact_route(page, job, origin):
    """Only after Gemini followed an Apply link from a verified job to its own contact page."""
    root = _trusted_employer(job, origin)
    if (
        not root
        or _trusted_employer(job, page.url) != root
        or _host(origin) != _host(page.url)
        or not nav.is_contact(page.url)
        or not markets.resolve(job.get("location", ""))
    ):
        return None
    body = page.inner_text("body", timeout=2000)
    if _RESTRICTION.search(body) or nav.has_challenge(page) or closed(body):
        return None
    addr, subject = _inboxes(body, _links(page), root, contact=True)
    if not addr:
        return None
    return Route(addr, origin, page.url, job["title"], "contact", _subject(subject, job["title"]))


def _gemini_message(draft, route, title, ref, name):
    if not isinstance(draft, dict) or set(draft) != {"subject", "body"}:
        raise NeedsReview("Need Gemini's exact email subject and body")
    subject, body = draft["subject"], draft["body"]
    if (
        not isinstance(subject, str)
        or not isinstance(body, str)
        or len(body) > 1300
        or not 40 <= len(body) <= 1300
        or re.search(r"[\x00-\x09\x0b-\x1f@<>]|https?://|www\.|/Users/|\b(?:cc|bcc):|\d{5}", body, re.I)
        or "{role}" not in body
        or "{name}" not in body
        or not re.search(r"\b(?:CV|résumé|resume)\b", body, re.I)
        or not re.search(r"cover(?:ing)? letter", body, re.I)
    ):
        raise NeedsReview("Application message must name the role and both documents")
    if route.subject:
        if subject != "{subject}":
            raise NeedsReview("Use the employer's required subject")
        subject = route.subject
    elif "{role}" not in subject:
        raise NeedsReview("Subject must contain the selected role")

    def expand(text):
        v = text.replace("{role}", title + ref).replace("{name}", name)
        if re.search(r"[\[\]{}]", v):
            raise NeedsReview("Unknown placeholder in the message")
        return v

    return _subject(expand(subject), title), expand(body)


def compose(route: Route, ctx, run_dir: Path, *, draft=None):
    """Only the role's selected CV and the letter generated for this attempt may be attached."""
    sender = os.getenv("GMAIL_ADDRESS", "").strip()
    if (
        not sender
        or not _SUPPORTED.fullmatch(sender)
        or sender.casefold() != ctx.answers.get("email", "").strip().casefold()
    ):
        raise NeedsReview("Gmail sender does not match the Answer Bank email")
    name = _expected("_full_name", ctx.answers)
    title = " ".join(route.role.split())
    if (
        not title
        or not name
        or not ctx.letter_body.strip()
        or len(ctx.letter_body.strip()) < 100
        or re.search(r"[\r\n\x00<>@]", title + name)
        or re.search(r"https?://|www\.", title, re.I)
    ):
        raise NeedsReview("Email needs a verified job title, name and complete cover letter")
    root = _trusted_employer(ctx.job, route.vacancy_url)
    if (
        not root
        or _trusted_employer(ctx.job, route.source_url) != root
        or not _eligible_address(route.address, root, contact=route.kind == "contact")
        or sender.casefold() == route.address.casefold()
    ):
        raise NeedsReview("Recipient is outside the employer domain")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = route.address
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[1])
    ref = f" ({route.reference})" if route.reference else ""
    msg["Subject"] = _subject(route.subject, title) or f"Application for {title}{ref} – {name}"
    intro = "Hello,\n\n" if route.kind == "contact" else "Dear Hiring Team,\n\n"
    body = intro + f"I’m applying for the {title}{ref} position advertised on your careers site. "
    body += "I’ve attached my CV and cover letter for your consideration."
    if route.kind == "contact":
        body += " Could you please forward my application to the hiring team for this role?"
    body += f"\n\nThank you for your time.\n\nKind regards,\n{name}"
    if draft is not None:
        subject, body = _gemini_message(draft, route, title, ref, name)
        msg.replace_header("Subject", subject)
    msg.set_content(body)
    cv, letter = Path(ctx.cv_path), Path(ctx.cover_letter_path)
    expected = ctx.answers.get("resume_applied_ai" if ctx.cv_kind == "Applied AI" else "resume_backend")
    if (
        not expected
        or cv.resolve() != Path(expected).resolve()
        or letter.resolve().parent != run_dir.resolve()
        or cv.resolve() == letter.resolve()
        or letter.is_symlink()
        or cv.is_symlink()
    ):
        raise NeedsReview("Attachments do not match the approved application documents")
    attachments = []
    for item in (cv, letter):
        if (
            not item.is_file()
            or item.suffix.lower() != ".pdf"
            or not 0 < item.stat().st_size <= _MAX_FILE_SIZE
            or re.search(r"[\x00-\x1f]", item.name)
        ):
            raise NeedsReview("Missing or unsuitable application PDF")
        data = item.read_bytes()
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-4096:]:
            raise NeedsReview("Invalid application PDF")
        attachments.append({"name": item.name, "sha256": hashlib.sha256(data).hexdigest()})
        msg.add_attachment(data, maintype="application", subtype="pdf", filename=item.name)
    if attachments[0]["sha256"] == attachments[1]["sha256"]:
        raise NeedsReview("The CV and cover letter are the same document")
    preview = {
        **asdict(route),
        "body": body,
        "subject": str(msg["Subject"]),
        "attachments": attachments,
        "message_id": str(msg["Message-ID"]),
    }
    (run_dir / "email.json").write_text(json.dumps(preview, ensure_ascii=False, indent=2))
    return msg, body


def deliver(page, route, msg, run_dir, *, transport=None, final_check=None):
    """Make at most one SMTP DATA attempt. A transport error afterwards means uncertainty, never a retry."""
    if (run_dir / "submission.json").exists():
        raise NeedsReview("An email or web submission already exists for this attempt")
    sender = os.getenv("GMAIL_ADDRESS", "").strip()
    credential = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    if not credential or not sender:
        raise NeedsReview("Gmail application sending is not configured")
    if (
        msg.get_all("To") != [route.address]
        or msg.get_all("From") != [sender]
        or any(k in msg for k in ("Bcc", "Cc", "Resent-To", "Resent-From", "Resent-Cc", "Resent-Bcc"))
    ):
        raise NeedsReview("Message must have exactly one verified recipient")
    accepted = False
    try:
        with (transport or smtplib.SMTP_SSL)(
            "smtp.gmail.com", 465, timeout=30, context=ssl.create_default_context()
        ) as smtp:
            smtp.login(sender, credential)
            if final_check and not final_check():
                raise NeedsReview("Application eligibility or recipient changed before sending")
            gate.journal(run_dir, "pending", page, channel="email", message_id=str(msg["Message-ID"]))
            refused = smtp.send_message(msg, from_addr=sender, to_addrs=[route.address])
            if refused:
                raise NeedsReview("Gmail refused the application recipient")
            gate.journal(
                run_dir,
                "accepted",
                page,
                channel="email",
                message_id=str(msg["Message-ID"]),
                evidence=["Gmail accepted the message for delivery to the single verified address"],
            )
            accepted = True
    except NeedsReview:
        raise
    except Exception as ex:
        if accepted:
            return
        if (run_dir / "submission.json").exists():
            raise NeedsReview("Email delivery uncertain. Check Sent mail before any retry") from ex
        raise NeedsReview("Could not authenticate with Gmail before delivery") from ex
