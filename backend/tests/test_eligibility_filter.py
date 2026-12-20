"""Model eligibility reasons that break the candidate's rules are discarded."""

from backend.autoapply.eligibility import _invalid_reason

POSTING = "Graduate role in London. Experience: 0-3 Years. Python, networking."


def test_drops_forbidden_reasons():
    assert _invalid_reason("Experience: 0-3 Years (the candidate cannot start until June 2027; implies an immediate hire)", POSTING)
    assert _invalid_reason("3+ years' experience; however, would consider someone with less experience", POSTING)
    assert _invalid_reason("Start date implied to be near-term; candidate graduates May 2027", POSTING)


def test_keeps_real_reasons():
    assert not _invalid_reason("5+ years of commercial experience required — candidate has none", POSTING)
    assert not _invalid_reason("PhD required — candidate is finishing a Bachelor's", POSTING)
    assert not _invalid_reason("Must have graduated before 2026 — candidate graduates 2027",
                               "Applicants must have graduated before September 2026.")
