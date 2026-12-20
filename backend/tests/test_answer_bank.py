"""Answer bank API: defaults, saving, unknown-key rejection, custom questions, bot context."""

from pathlib import Path

from fastapi.testclient import TestClient

import backend.config as cfg
import backend.db as db_mod
from backend.answer_bank import answers_as_context
from backend.server import app


def test_answer_bank_round_trip(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "ab.db"
    monkeypatch.setattr(cfg, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    db_mod.init_db(test_db)

    with TestClient(app) as client:
        first = client.get("/api/answer-bank").json()
        values = {q["key"]: q["value"] for s in first["sections"] for q in s["questions"]}
        assert values["needs_sponsorship"] == "Yes"

        r = client.put("/api/answer-bank", json={"answers": {
            "salary_expectation": "£32,000",
            "not_a_real_key": "ignored",
            "custom:Do you have a driving licence?": "No",
        }})
        assert r.json()["saved"] == 2

        after = client.get("/api/answer-bank").json()
        values = {q["key"]: q["value"] for s in after["sections"] for q in s["questions"]}
        assert values["salary_expectation"] == "£32,000"
        assert after["custom"] == {"Do you have a driving licence?": "No"}

    ctx = answers_as_context()
    assert "Expected salary (GBP / year): £32,000" in ctx
    assert "Do you have a driving licence?: No" in ctx
