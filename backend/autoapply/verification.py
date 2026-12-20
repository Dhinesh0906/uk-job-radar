"""Email verification codes: some forms (Greenhouse) email a security code after Submit and only
accept the application once it's typed in. The code is read from the user's Gmail over IMAP."""

from __future__ import annotations

import email
import imaplib
import os
import re
import time
from datetime import datetime, timezone
from email.header import decode_header
from email.utils import parseaddr, parsedate_to_datetime
from urllib.parse import urlsplit

_CODE_PATTERNS = (
    re.compile(
        r"(?:code into the security code field[^:]*|security code[^:]{0,40}|verification code[^:]{0,40}|your code(?: is)?)[:\s]+([A-Za-z0-9]{4,10})\b",
        re.I,
    ),
    # Oracle: "confirm your identity using the one-time pass code : 792704"; also passcode / OTP / PIN wording.
    re.compile(
        r"(?:one[- ]time (?:pass ?code|password|code|pin)|pass ?code|otp|verification pin|access code|confirmation code|login code)\b[^0-9A-Za-z]{0,30}(?:is\s*)?[:\s]*([0-9]{4,8}|[A-Z0-9]{5,8})\b",
        re.I,
    ),
    re.compile(r"\bcode\b[^.\n]{0,40}?[:\s]\s*([0-9]{4,8})\b", re.I),
)


def _decode(s: str | None) -> str:
    return "".join(
        p.decode(e or "utf-8", "replace") if isinstance(p, bytes) else p for p, e in decode_header(s or "")
    )


def _body_text(msg: email.message.Message) -> str:
    plain, html = "", ""
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        if ctype == "text/plain" and not plain:
            plain = text
        elif ctype == "text/html" and not html:
            html = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", plain or html)


def extract_code(text: str) -> str:
    for pat in _CODE_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(1)
    return ""


def related_domain(first: str, second: str) -> bool:
    a, b = first.lower().strip("."), second.lower().strip(".")
    if not a or not b:
        return False

    def site(h):
        n = 3 if h.endswith((".co.uk", ".org.uk", ".ac.uk", ".com.au")) else 2
        return ".".join(h.split(".")[-n:])

    return site(a) == site(b) and "." in site(a)


def matches_verification(sender: str, subject: str, host: str, company: str) -> bool:
    """Avoid using a concurrent login or reset email from a different service."""
    addr = parseaddr(sender)[1].lower()
    domain = addr.partition("@")[2]
    if not domain or not re.search(
        r"code|passcode|verify|confirm|verification|activate|reset|identity|register|one.time|otp|application",
        subject,
        re.I,
    ):
        return False
    if related_domain(domain, host):
        return True
    if host.endswith(".oraclecloud.com") and (
        related_domain(domain, "oracle.com") or related_domain(domain, "oraclecloud.com")
    ):
        return True
    terms = {
        t
        for t in re.findall(r"[a-z0-9]+", company.lower())
        if len(t) >= 4
        and t not in {"limited", "company", "group", "technologies", "services", "solutions", "technology"}
    }
    return any(t in domain.split(".") for t in terms)


def wait_for_code(
    sent_after: datetime, *, company: str = "", host: str = "", timeout_sec: int = 150, poll_sec: int = 6
) -> str:
    """Poll Gmail for a security/verification code email received after `sent_after`."""
    addr = os.getenv("GMAIL_ADDRESS", "").strip()
    pw = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    if not addr or not pw:
        return ""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            mail = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=12)
            mail.login(addr, pw)
            mail.select("INBOX", readonly=True)
            typ, data = mail.search(
                None,
                "X-GM-RAW",
                '"newer_than:1h (code OR passcode OR OTP OR verify OR verification OR identity)"',
            )
            ids = data[0].split() if typ == "OK" and data and data[0] else []
            for mid in reversed(ids[-10:]):
                _, md = mail.fetch(mid, "(BODY.PEEK[])")
                msg = email.message_from_bytes(md[0][1])
                try:
                    received = parsedate_to_datetime(msg.get("Date")).astimezone(timezone.utc)
                except Exception:
                    continue
                if received < sent_after:
                    continue
                subject = _decode(msg.get("Subject"))
                if not matches_verification(_decode(msg.get("From")), subject, host, company):
                    continue
                code = extract_code(_body_text(msg))
                if code:
                    mail.logout()
                    return code
            mail.logout()
        except Exception:
            pass
        time.sleep(poll_sec)
    return ""


_LINK_PAT = re.compile(
    r"https?://[^\s\"'<>]+(?:verif|confirm|activate|validate|token|signup|register)[^\s\"'<>]*", re.I
)


def wait_for_link(
    sent_after: datetime, *, host: str = "", company: str = "", timeout_sec: int = 150, poll_sec: int = 6
) -> str:
    """Newest account-verification/confirmation link emailed after `sent_after`."""
    addr = os.getenv("GMAIL_ADDRESS", "").strip()
    pw = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    if not addr or not pw:
        return ""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            mail = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=12)
            mail.login(addr, pw)
            mail.select("INBOX", readonly=True)
            typ, data = mail.search(
                None, "X-GM-RAW", '"newer_than:1h (verify OR confirm OR activate OR account)"'
            )
            ids = data[0].split() if typ == "OK" and data and data[0] else []
            for mid in reversed(ids[-10:]):
                _, md = mail.fetch(mid, "(BODY.PEEK[])")
                msg = email.message_from_bytes(md[0][1])
                try:
                    if parsedate_to_datetime(msg.get("Date")).astimezone(timezone.utc) < sent_after:
                        continue
                except Exception:
                    continue
                if not matches_verification(
                    _decode(msg.get("From")), _decode(msg.get("Subject")), host, company
                ):
                    continue
                raw = ""
                for part in msg.walk():
                    if part.get_content_type() in ("text/html", "text/plain"):
                        payload = part.get_payload(decode=True)
                        if payload:
                            raw += payload.decode(part.get_content_charset() or "utf-8", "replace")
                m = _LINK_PAT.search(raw.replace("&amp;", "&"))
                if (
                    m
                    and urlsplit(m[0]).scheme == "https"
                    and related_domain(urlsplit(m[0]).hostname or "", host)
                ):
                    mail.logout()
                    return m.group(0)
            mail.logout()
        except Exception:
            pass
        time.sleep(poll_sec)
    return ""
