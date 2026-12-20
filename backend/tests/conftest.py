

import pytest as _pytest


@_pytest.fixture(autouse=True)
def _isolate_bot_logs(tmp_path, monkeypatch):
    """Tests must never write to the real missing-facts / Gemini usage logs (they feed the daily report)."""
    from backend.autoapply import gemini, guard
    monkeypatch.setattr(guard, "MISSING_FACTS_LOG", tmp_path / "missing_facts.jsonl")
    monkeypatch.setattr(gemini, "USAGE_LOG", tmp_path / "gemini_usage.jsonl")


@_pytest.fixture(autouse=True)
def _uk_only_by_default(monkeypatch):
    """Older tests describe the UK-only search; multi-country tests opt in explicitly."""
    monkeypatch.setenv("TARGET_COUNTRIES", "GB")
