"""Site account registry: created accounts are remembered per site and never downgraded."""

from pathlib import Path

import backend.config as cfg
import backend.db as db_mod
from backend.autoapply import accounts


def test_records_and_reads_site_accounts(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "acct.db"
    monkeypatch.setattr(cfg, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)
    url = "https://career5.successfactors.eu/career?company=X"
    assert accounts.get_account(url) is None
    accounts.record_account(url, "me@example.com", "created", "by apply bot for Reply")
    accounts.record_account("https://www.career5.successfactors.eu/other", "me@example.com", "signed_in")
    acct = accounts.get_account(url)
    assert acct["site"] == "career5.successfactors.eu" and acct["method"] == "created"


def test_generated_password_meets_rules_and_is_saved(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(accounts, "_PW_FILE", tmp_path / "secrets" / "pw.json")
    url = "https://jobs.example.com/apply"
    pw = accounts.make_valid_password(url, 10, 12, "#!", True, True, True, True)
    assert 10 <= len(pw) <= 12
    assert any(c.isupper() for c in pw) and any(c.islower() for c in pw) and any(c.isdigit() for c in pw)
    assert any(c in "#!" for c in pw) and not any(c in "@$%&*?" for c in pw)
    assert accounts.password_for(url) == pw
    assert oct((tmp_path / "secrets" / "pw.json").stat().st_mode)[-3:] == "600"
