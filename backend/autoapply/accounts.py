"""Which job sites already have an account for the candidate, so the bot signs in there instead of
registering again. A row is written only after the bot actually created (or signed into) an account."""

from __future__ import annotations

from urllib.parse import urlparse

from backend.db import db_session, utcnow_iso


def site_key(url: str) -> str:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return host


def _ensure(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS site_accounts (
               site TEXT PRIMARY KEY,
               email TEXT NOT NULL,
               method TEXT NOT NULL,          -- created | signed_in | google
               created_at TEXT NOT NULL,
               last_used_at TEXT NOT NULL,
               notes TEXT DEFAULT ''
           )"""
    )


def get_account(url: str) -> dict | None:
    with db_session() as conn:
        _ensure(conn)
        row = conn.execute("SELECT * FROM site_accounts WHERE site = ?", (site_key(url),)).fetchone()
    return dict(row) if row else None


def record_account(url: str, email: str, method: str, notes: str = "") -> None:
    now = utcnow_iso()
    with db_session() as conn:
        _ensure(conn)
        conn.execute(
            """INSERT INTO site_accounts (site, email, method, created_at, last_used_at, notes)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(site) DO UPDATE SET last_used_at = excluded.last_used_at,
                   method = CASE WHEN site_accounts.method = 'created' THEN 'created' ELSE excluded.method END,
                   notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE site_accounts.notes END""",
            (site_key(url), email, method, now, now, notes),
        )


# Site-specific passwords (made when the site rejected the default one) live in a private file,
# readable only by the user — never in the database and never shown to the model.
import json as _json
import os as _os
import re as _re
import secrets as _secrets
import string as _string

from backend.config import DATA_DIR

_PW_FILE = DATA_DIR / "secrets" / "site_passwords.json"


def _load_pw() -> dict:
    try:
        return _json.loads(_PW_FILE.read_text())
    except Exception:
        return {}


def password_for(url: str) -> str:
    """The password to type on this site: its own saved one, else the default portal password."""
    return _load_pw().get(site_key(url)) or _os.getenv("APPLY_ACCOUNT_PASSWORD", "")


def make_valid_password(url: str, min_len: int = 12, max_len: int = 64, specials: str = "!@#$%&*?",
                        need_upper: bool = True, need_lower: bool = True, need_digit: bool = True,
                        need_special: bool = True) -> str:
    """Build a password that meets the site's stated rules, save it for this site, and return it."""
    min_len, max_len = max(int(min_len), 8), max(int(max_len), 8)
    length = max(min(16, max_len), min_len)
    allowed_specials = "".join(ch for ch in (specials or "") if ch in _string.punctuation) or "!"
    pools = [p for p, need in ((_string.ascii_uppercase, need_upper), (_string.ascii_lowercase, need_lower),
                               (_string.digits, need_digit), (allowed_specials, need_special)) if need]
    every = _string.ascii_letters + _string.digits + (allowed_specials if need_special else "")
    chars = [_secrets.choice(p) for p in pools]
    chars += [_secrets.choice(every) for _ in range(length - len(chars))]
    _secrets.SystemRandom().shuffle(chars)
    pw = "".join(chars)
    store = _load_pw()
    store[site_key(url)] = pw
    _PW_FILE.parent.mkdir(parents=True, exist_ok=True)
    _PW_FILE.write_text(_json.dumps(store, indent=2))
    _os.chmod(_PW_FILE, 0o600)
    return pw
