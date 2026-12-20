"""End-to-end smoke test of the agent loop with a scripted model: catches crashes in the action loop
(e.g. the len(int) bug), wrong-number clicks, honeypots and off-screen checkboxes."""

import re
from pathlib import Path

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright

from backend.autoapply import agent

FIXTURE = Path(__file__).parent / "fixtures" / "agent_form.html"


def test_agent_fills_and_submits_with_live_corrections(monkeypatch, tmp_path):
    def fake_model(prompt, shot, smart=False):
        els = re.search(r"INTERACTIVE ELEMENTS.*?\n(\[.*?\])\n", prompt, re.S)
        import json
        items = json.loads(els.group(1)) if els else []
        assert not any("honeypot" in json.dumps(e).lower() for e in items), "honeypot exposed to the model"
        by = {(e.get("text") or e.get("label") or "").strip(): e["i"] for e in items}
        save = by.get("Save and continue later")
        return {"thinking": "fill and submit", "actions": [
            {"do": "type", "i": by["Full name"], "text": "Dhinesh Kumar B"},
            {"do": "check", "i": by["I accept the privacy policy"]},
            # wrong number on purpose: names "Submit" but points at "Save and continue later"
            {"do": "click", "i": save, "name": "Submit"},
        ]}

    monkeypatch.setattr(agent, "_vision_chat", fake_model)
    monkeypatch.setattr(agent.gemini, "text_json", lambda p: {"problems": []})
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=True)
        page = b.new_page()
        page.goto(FIXTURE.as_uri())
        ok = agent.run_agent(page, goal="Fill and submit", facts="Name: Dhinesh Kumar B", files={}, company="Test",
                             run_dir=tmp_path, log=lambda d, m: None,
                             success=re.compile(r"thank you|application has been submitted", re.I), prior_fill=False)
        b.close()
    assert ok


def _run(page_file, model, monkeypatch, tmp_path, audit=lambda p: {"problems": []}):
    monkeypatch.setattr(agent, "_vision_chat", model)
    monkeypatch.setattr(agent.gemini, "text_json", audit)
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=True)
        page = b.new_page()
        page.goto((Path(__file__).parent / "fixtures" / page_file).as_uri())
        try:
            return agent.run_agent(page, goal="Fill and submit", facts="Name: Dhinesh", files={}, company="Test",
                                   run_dir=tmp_path, log=lambda d, m: None,
                                   success=re.compile(r"thank you", re.I), prior_fill=False), page
        finally:
            b.close()


def test_required_referee_skips_the_job(monkeypatch, tmp_path):
    from backend.autoapply.guard import SkipJob
    model = lambda prompt, shot, smart=False: {"actions": [{"do": "type", "i": 0, "text": "Dr. Academic Advisor"}]}
    with pytest.raises(SkipJob):
        _run("referee_form.html", model, monkeypatch, tmp_path)


def test_wrong_equal_opportunities_answer_is_corrected(monkeypatch, tmp_path):
    import json
    def model(prompt, shot, smart=False):
        items = json.loads(re.search(r"INTERACTIVE ELEMENTS.*?\n(\[.*?\])\n", prompt, re.S).group(1))
        pnts = next(e["i"] for e in items if e.get("label") == "Prefer not to say")
        sub = next(e["i"] for e in items if e.get("text") == "Submit")
        return {"actions": [{"do": "click", "i": pnts, "name": "Prefer not to say"}, {"do": "click", "i": sub, "name": "Submit"}]}
    ok, _ = _run("eo_form.html", model, monkeypatch, tmp_path)
    assert ok
    audit = json.loads((tmp_path / "audit.json").read_text())
    assert any(v == "Male" for _, v in audit["answers"]), audit
