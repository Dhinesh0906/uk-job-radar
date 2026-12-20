"""Parsers for the community new-grad lists (UK rows only, closed rows skipped, continuation rows)."""

from backend.scrapers.uk_feeds import parse_simplify_newgrad, parse_speedyapply_intl
from backend.scrapers.community_feeds import parse_github_table

SIMPLIFY = """
<tr>
<td><strong><a href="https://simplify.jobs/c/Kaluza">Kaluza</a></strong></td>
<td>Graduate Software Engineer</td>
<td>Bristol, UK</td>
<td><div><a href="https://jobs.ashbyhq.com/kaluza/123/application?embed=true&utm_source=Simplify&ref=Simplify"><img alt="Apply"></a> <a href="https://simplify.jobs/p/x"><img></a></div></td>
<td>6d</td>
</tr>
<tr>
<td>↳</td>
<td>Graduate Data Engineer</td>
<td>London, UK</td>
<td><a href="https://jobs.ashbyhq.com/kaluza/456"><img alt="Apply"></a></td>
<td>2d</td>
</tr>
<tr>
<td><strong>Acme</strong></td>
<td>New Grad SWE</td>
<td>New York, NY</td>
<td><a href="https://jobs.lever.co/acme/1"><img alt="Apply"></a></td>
<td>1d</td>
</tr>
<tr>
<td><strong>Closed Co</strong></td>
<td>Graduate Engineer</td>
<td>London, UK</td>
<td>🔒</td>
<td>1d</td>
</tr>
"""

SPEEDY = """| Company | Position | Location | Posting | Age |
|---|---|---|---|---|
| <a href="https://www.google.com"><strong>Google</strong></a> | Software Engineer, Early Career | London, United Kingdom | <a href="https://careers.google.com/jobs/1?utm_source=x"><img alt="Apply"/></a> | 2d |
| <a href="https://x.com"><strong>X</strong></a> | New Grad | Toronto, Canada | <a href="https://x.com/jobs/1"><img/></a> | 1d |
"""


def test_simplify_parser_keeps_uk_rows_and_continuations():
    jobs = parse_simplify_newgrad(SIMPLIFY)
    assert [(j["company_name"], j["title"]) for j in jobs] == [
        ("Kaluza", "Graduate Software Engineer"), ("Kaluza", "Graduate Data Engineer")]
    assert jobs[0]["apply_url"] == "https://jobs.ashbyhq.com/kaluza/123/application"


def test_speedyapply_parser_keeps_uk_rows():
    jobs = parse_speedyapply_intl(SPEEDY)
    assert len(jobs) == 1 and jobs[0]["company_name"] == "Google"
    assert jobs[0]["apply_url"] == "https://careers.google.com/jobs/1"


def test_public_github_table_uses_vacancy_link_and_skips_closed_rows():
    jobs = parse_github_table("""
| Company | Role | Location | Posted | Apply | Status |
|---|---|---|---|---|---|
| [Example](https://example.com) | Graduate Software Engineer | London, UK | | [Apply](<https://job-boards.greenhouse.io/example/jobs/1?gh_jid=1&utm_source=list>) | Open |
| ↳ | Graduate AI Engineer | New York | | [Apply](https://example.com/jobs/2) | Open |
| ↳ | Junior Developer | London, UK | | [Apply](https://example.com/jobs/3) | Closed |
""")
    assert [(job["company_name"], job["apply_url"]) for job in jobs] == [
        ("Example", "https://job-boards.greenhouse.io/example/jobs/1?gh_jid=1"),
    ]
