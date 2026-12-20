from backend.scrapers.embedded_ats import find_board


def test_finds_embedded_boards_and_ignores_script_paths():
    assert find_board('<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>') == ("greenhouse", "acme")
    assert find_board('<a href="https://apply.workable.com/thinkco/">Jobs</a>') == ("workable", "thinkco")
    assert find_board('<a href="https://thinkanalytics.bamboohr.com/careers">') == ("bamboohr", "thinkanalytics")
    assert find_board('<iframe src="https://jobs.lever.co/embed/x">') is None or find_board('<iframe src="https://jobs.lever.co/embed/x">')[1] != "embed"
    assert find_board("<p>no board here</p>") is None
