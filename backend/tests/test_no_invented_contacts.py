"""The bot never types emails or phone numbers that aren't in the candidate's facts (invented referees)."""

from backend.autoapply.agent import _invented_contact

FACTS = "Email: candidate@example.com. Phone: +91 9000000000. Chennai, India."


def test_blocks_made_up_referee_contacts():
    assert _invented_contact("advisor2@panimalar.edu.in", FACTS) == "advisor2@panimalar.edu.in"
    assert _invented_contact("+91 9876543210", FACTS)


def test_allows_candidates_own_contacts():
    assert _invented_contact("candidate@example.com", FACTS) == ""
    assert _invented_contact("9000000000", FACTS) == ""
    assert _invented_contact("+91 90000 00000", FACTS) == ""
    assert _invented_contact("I built 3 projects in 2025", FACTS) == ""
