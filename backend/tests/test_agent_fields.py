"""Typing goes into the box the model named; dropdowns never pick a random option; AI-use answered truthfully."""

from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from backend.autoapply import guard
from backend.autoapply.agent import _choose_option, _resolve_field
from backend.answer_bank import load_answers

ELEMENTS = [
    {"i": 2, "type": "text", "label": "First Name"},
    {"i": 7, "type": "textarea", "label": "What is your motivation for applying to this programme?"},
    {"i": 9, "type": "textarea", "label": "What interests you most about the business areas you have selected above?"},
]


def test_type_is_redirected_to_the_named_question():
    i, why = _resolve_field(ELEMENTS, 2, "What interests you most about the business areas you selected?")
    assert i == 9 and why
    assert _resolve_field(ELEMENTS, 7, "motivation for applying to this programme")[0] == 7
    assert _resolve_field(ELEMENTS, 2, "Describe your dissertation")[0] is None


def test_dropdown_without_a_match_raises_instead_of_pressing_enter(tmp_path):
    page_html = tmp_path / "dd.html"
    page_html.write_text("""<input id="c" role="combobox" aria-controls="l">
      <ul id="l" role="listbox"><li role="option">Marketing</li><li role="option">Technology</li></ul>""")
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=True)
        pg = b.new_page()
        pg.goto(page_html.as_uri())
        with pytest.raises(ValueError, match="Technology"):
            _choose_option(pg, "#c", "Data Science")
        b.close()


def test_ai_use_question_skips_the_job():
    a = load_answers()
    v = guard.check("Please confirm if you have used an AI tool.", "No I haven't used AI in my application", a)
    assert v.action == "skip_job"
